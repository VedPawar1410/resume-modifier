"""
AI service: Claude (primary) with Groq → OpenRouter as fallbacks.

All three providers expose OpenAI-compatible endpoints, so the openai SDK talks to every
one of them — only the base_url, key and model name change.
"""

import asyncio
import logging
import re
from pathlib import Path
from typing import NamedTuple

from openai import APIStatusError, AsyncOpenAI

from utils.config import get_settings

logger = logging.getLogger(__name__)

# ── Prompt file paths ───────────────────────────────────────────────────────
PROMPTS_DIR = Path(__file__).parent.parent / "prompts"

def _load_prompt(filename: str) -> str:
    return (PROMPTS_DIR / filename).read_text(encoding="utf-8").strip()

# Load once at module import — these are static files
KB_GENERATE_SYSTEM = _load_prompt("kb_generate_system.txt")
KB_RESUME_TEMPLATE = _load_prompt("kb_resume_template.tex")
MATCH_REPORT_SYSTEM = _load_prompt("match_report_system.txt")
OUTREACH_SYSTEM = _load_prompt("outreach_system.txt")
PROFILE_PARSE_SYSTEM = _load_prompt("profile_parse_system.txt")
FIT_CHECK_SYSTEM = _load_prompt("fit_check_system.txt")
QA_SYSTEM = _load_prompt("qa_system.txt")
# Optional analyst framing, appended to KB_GENERATE_SYSTEM only when a request asks for it.
KB_GENERATE_BA_ADDENDUM = _load_prompt("kb_generate_ba_addendum.txt")

GROQ_MODEL       = "openai/gpt-oss-120b"
OPENROUTER_MODEL = "deepseek/deepseek-r1-0528-qwen3-8b:free"


class AIServiceError(Exception):
    pass


class Provider(NamedTuple):
    name: str
    api_key: str
    base_url: str
    model: str
    max_tokens: int  # output cap
    accepts_temperature: bool
    headers: dict[str, str] = {}
    accepts_reasoning_effort: bool = False  # OpenAI-style "low" | "medium" | "high"


# Who gets tried when a caller doesn't say. Gemini is only used where a caller names it
# (outreach), so résumé generation keeps its tested chain.
DEFAULT_ORDER = ("Claude", "Groq", "OpenRouter")


def _providers() -> list[Provider]:
    """
    Providers in the order they are tried.
    - Claude thinks before answering and the thinking counts as output, so it needs a large
      output cap (it's billed per token used, not per cap). It also rejects `temperature`.
    - Groq's free tier counts prompt + max_tokens against an 8k tokens-per-minute limit,
      so the fallbacks get a smaller cap.
    """
    s = get_settings()
    return [
        # 32k: with the full KB, Haiku used up to ~14k output tokens (thinking included); a
        # cut-off answer is a failed résumé, and you only pay for tokens actually used.
        Provider("Claude", s.anthropic_api_key, "https://api.anthropic.com/v1/", s.kb_model, 32000, False),
        Provider("Groq", s.groq_api_key, "https://api.groq.com/openai/v1", GROQ_MODEL, 4096, True,
                 accepts_reasoning_effort=True),
        # Google's OpenAI-compatible endpoint, so the same SDK works with no new dependency.
        Provider("Gemini", s.gemini_api_key, "https://generativelanguage.googleapis.com/v1beta/openai/",
                 s.gemini_model, 8192, True, accepts_reasoning_effort=True),
        # A last free resort for Q&A: a smaller Gemini model with its own rate bucket and, in
        # practice, its own capacity — a 503 "overloaded" on flash rarely hits lite at once.
        # Reuses the profile-parse model setting (same lite model) rather than adding an env var.
        Provider("GeminiLite", s.gemini_api_key, "https://generativelanguage.googleapis.com/v1beta/openai/",
                 s.profile_gemini_model, 8192, True, accepts_reasoning_effort=True),
        Provider("OpenRouter", s.openrouter_api_key, "https://openrouter.ai/api/v1", OPENROUTER_MODEL, 4096, True, {
            "HTTP-Referer": "https://github.com/VedPawar1410/resume-modifier",
            "X-Title": "Resume Modifier",
        }),
    ]


# A quick second try: only for errors that a few seconds fix (overloaded / tiny rate-limit wait).
QUICK_RETRY_STATUSES = {500, 502, 503, 504}
QUICK_RETRY_MAX_WAIT = 3.0  # seconds; a longer retry-after means "this minute is gone" → next provider
QUICK_RETRY_DEFAULT_WAIT = 1.5


def _quick_retry_wait(e: Exception) -> float | None:
    """Seconds to wait before one more try at the same provider, or None to move on."""
    if not isinstance(e, APIStatusError):
        return None
    if e.status_code in QUICK_RETRY_STATUSES:
        return QUICK_RETRY_DEFAULT_WAIT
    if e.status_code == 429:
        try:
            wait = float(e.response.headers.get("retry-after", ""))
        except ValueError:
            return None
        return wait if wait <= QUICK_RETRY_MAX_WAIT else None
    return None


def _describe_error(e: Exception) -> str:
    if isinstance(e, APIStatusError):
        if e.status_code == 429:
            return f"rate limit hit (retry-after: {e.response.headers.get('retry-after', 'unknown')}s)"
        if e.status_code == 503:
            return "overloaded (503)"  # Google's wording for "too busy right now"; the SDK's adds nothing
        return f"API error {e.status_code}: {e.message}"
    return str(e)


async def call_ai(
    system_prompt: str,
    user_message: str,
    temperature: float = 0.3,
    order: tuple[str, ...] = DEFAULT_ORDER,
    max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    models: dict[str, str] | None = None,
    max_retries: int | None = None,
    caps: dict[str, int] | None = None,
    quick_retry: bool = False,
) -> tuple[str, str]:
    """
    Try each configured provider named in `order` (default Claude → Groq → OpenRouter).
    Providers not in `order` are never tried — outreach passes ("Groq", "Gemini") so it can't
    fall through to the paid model. `max_tokens` lowers the output cap; `reasoning_effort` goes
    only to providers that accept it. `models` swaps a provider's model ({"Groq": "..."}), same key.
    `caps` sets an output cap per provider ({"Gemini": 4096}), overriding `max_tokens` for it.
    `max_retries=0` turns off the SDK's own retry, which waits out a 429 (up to ~40 s on Groq)
    instead of moving on to the next provider.
    `quick_retry=True` gives each provider one more try after a 5xx (overloaded) or a 429 whose
    retry-after is ≤ 3 s, waiting at most 3 s — bounded, and the sleep is cancellable.
    Returns (response text, model that produced it).
    Raises AIServiceError if every configured provider fails.
    """
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user",   "content": user_message},
    ]
    errors: list[str] = []
    by_name = {p.name: p for p in _providers()}
    chain = [by_name[name] for name in order if name in by_name]
    chain = [p._replace(model=models[p.name]) if models and p.name in models else p for p in chain]

    for p in chain:
        if not p.api_key:
            continue
        retries = {"max_retries": max_retries} if max_retries is not None else {}
        client = AsyncOpenAI(api_key=p.api_key, base_url=p.base_url, default_headers=p.headers, **retries)
        extra = {"temperature": temperature} if p.accepts_temperature else {}
        if reasoning_effort and p.accepts_reasoning_effort:
            extra["reasoning_effort"] = reasoning_effort
        cap = min(p.max_tokens, max_tokens) if max_tokens else p.max_tokens
        if caps and p.name in caps:
            cap = min(p.max_tokens, caps[p.name])
        for attempt in range(2):
            try:
                # Streamed so a cancel can stop generation: if the user cancels, this coroutine is
                # cancelled, the `async with` closes the connection, and the provider stops writing
                # (output tokens after that point aren't billed).
                stream = await client.chat.completions.create(
                    model=p.model,
                    messages=messages,
                    max_tokens=cap,
                    stream=True,
                    stream_options={"include_usage": True},  # final chunk carries token counts
                    **extra,
                )
                parts: list[str] = []
                finish_reason = None
                async with stream:
                    async for chunk in stream:
                        if chunk.usage:
                            _log_usage(p.model, chunk.usage)
                        if not chunk.choices:
                            continue
                        choice = chunk.choices[0]
                        if choice.delta and choice.delta.content:
                            parts.append(choice.delta.content)
                        if choice.finish_reason:
                            finish_reason = choice.finish_reason
                if finish_reason == "length":
                    # A cut-off resume is broken LaTeX — treat it as a failure, not a result.
                    raise AIServiceError(f"output cut off at max_tokens={cap}")
                return _strip_code_fences("".join(parts).strip()), p.model
            # Catches provider errors only. A cancel raises CancelledError, which is not an
            # Exception, so it skips this and doesn't fall through to the next provider.
            except Exception as e:
                wait = _quick_retry_wait(e) if quick_retry and attempt == 0 else None
                if wait is not None:
                    logger.warning(f"{p.name} failed ({_describe_error(e)}), retrying in {wait:.1f}s")
                    await asyncio.sleep(wait)  # a cancel interrupts this like any await
                    continue
                logger.warning(f"{p.name} failed: {_describe_error(e)}")
                errors.append(f"{p.name}: {_describe_error(e)}")
                break

    if not errors:
        keys = " or ".join(f"{p.name.upper()}_API_KEY" for p in chain)
        raise AIServiceError(f"No AI provider configured — set {keys} in .env")
    raise AIServiceError("All AI providers failed.\n" + "\n".join(errors))


def friendly_free_error(e: AIServiceError) -> str:
    """
    A one-line reason for a failed free-provider call, then the raw provider lines for reference.
    "All AI providers failed. / Gemini: API error 503…" tells Ved nothing he can act on.
    """
    raw = str(e)
    reasons = []
    if "overloaded" in raw or "API error 5" in raw:
        reasons.append("Gemini is overloaded" if "Gemini" in raw else "a provider is overloaded")
    if "rate limit" in raw:
        reasons.append("Groq's per-minute limit is used up" if "Groq" in raw else "a rate limit was hit")
    head = " and ".join(reasons) if reasons else "The free AI providers failed"
    head = head[0].upper() + head[1:]
    detail = raw.removeprefix("All AI providers failed.").strip()
    return f"{head} — try again in a minute.\n{detail}".strip()


# $ per million tokens: (input, output) up to the long-prompt threshold, then (input, output) above it.
# Claude Haiku 5.5 charges 5x for prompts over 100K tokens — the KB alone is ~68K, so watch this.
PRICING = {"claude-haiku-5-5": (100_000, (0.10, 0.50), (0.50, 2.50))}


def _log_usage(model: str, usage) -> None:
    """Log tokens (and cost, when the model's price is known) for every AI call."""
    tin, tout = usage.prompt_tokens, usage.completion_tokens
    cost = ""
    if model in PRICING:
        threshold, normal, long = PRICING[model]
        rate_in, rate_out = long if tin > threshold else normal
        cost = f" cost=${(tin * rate_in + tout * rate_out) / 1_000_000:.4f}"
    logger.info(f"AI usage: model={model} input={tin} output={tout}{cost}")


def _strip_code_fences(text: str) -> str:
    """Remove markdown code fences (```latex ... ```) that models sometimes add."""
    # Remove opening fence: ```latex or ``` or ```tex
    text = re.sub(r"^```[a-z]*\n?", "", text, flags=re.MULTILINE)
    # Remove closing fence
    text = re.sub(r"^```\s*$", "", text, flags=re.MULTILINE)
    return text.strip()


# ── Resume generation from the knowledge base ────────────────────────────────

async def generate_from_kb(kb_text: str, job_description: str) -> tuple[str, str]:
    """Write a full one-page LaTeX resume for the job, using only facts from the KB."""
    user_message = f"""LATEX TEMPLATE (copy the preamble verbatim; follow the body layout):
{KB_RESUME_TEMPLATE}

KNOWLEDGE BASE (the only source of facts about the candidate):
{kb_text}

JOB DESCRIPTION:
{job_description}

Output the complete LaTeX document, starting with the % kb-ids line."""

    return await call_ai(KB_GENERATE_SYSTEM, user_message, temperature=0.3)



async def generate_ba_from_kb(kb_text: str, job_description: str) -> tuple[str, str]:
    """
    Same as generate_from_kb, framed for an analyst role: the base prompt plus the BA addendum.
    Kept as a separate function (a small duplicate on purpose) so generate_from_kb — the
    default path — stays untouched.
    """
    user_message = f"""LATEX TEMPLATE (copy the preamble verbatim; follow the body layout):
{KB_RESUME_TEMPLATE}

KNOWLEDGE BASE (the only source of facts about the candidate):
{kb_text}

JOB DESCRIPTION:
{job_description}

Output the complete LaTeX document, starting with the % kb-ids line."""

    system = KB_GENERATE_SYSTEM + "\n\n" + KB_GENERATE_BA_ADDENDUM
    return await call_ai(system, user_message, temperature=0.3)

async def shorten_to_one_page(latex: str, page_count: int) -> tuple[str, str]:
    """Trim a resume that compiled to more than one page, without changing any facts."""
    system = (
        "You are a resume editor. Shorten the given LaTeX resume so it fits on exactly one page. "
        "It usually overflows by only a few lines, so cut the MINIMUM: first tighten wordy bullets "
        "so they take one line less, then remove single bullets from the least relevant entries. "
        "Keep all three projects and every experience entry: remove a whole entry only if bullet "
        "cuts still aren't enough. Keep the skills as one comma-separated run (you may drop the "
        "least relevant skills). The result should still fill most of the page. "
        "Never add new facts. Keep the "
        "preamble unchanged, and update the first-line '% kb-ids:' comment if you remove an "
        "entry entirely. Output ONLY the complete LaTeX document — no explanation, no code fences."
    )
    user_message = f"""This resume compiled to {page_count} pages. Shorten it to one page.

{latex}"""

    return await call_ai(system, user_message, temperature=0.2)


async def fix_document_error(broken_latex: str, error_message: str) -> tuple[str, str]:
    """
    Ask the AI to fix a full LaTeX document so it compiles with pdflatex.
    Used as a one-shot retry for generated resumes.
    """
    system = (
        "You are a LaTeX syntax expert. Fix the provided full LaTeX document so it compiles "
        "with pdflatex. Keep the first-line '% kb-ids:' comment. "
        "Output ONLY the corrected complete document — no explanation, no code fences."
    )
    user_message = f"""BROKEN LATEX DOCUMENT:
{broken_latex}

PDFLATEX ERROR:
{error_message}

Output the corrected complete document only."""

    return await call_ai(system, user_message, temperature=0.1)


# ── Match report (phase 1 of docs/ideas/skill-gap-insights.md) ───────────────

async def match_report(kb_text: str, job_description: str, resume_body: str) -> tuple[str, str]:
    """JD requirements vs KB vs the résumé → strict JSON text (parsed in match_service)."""
    user_message = f"""JOB DESCRIPTION:
{job_description}

KNOWLEDGE BASE:
{kb_text}

RÉSUMÉ (LaTeX body):
{resume_body}

Output the JSON object only."""
    return await call_ai(MATCH_REPORT_SYSTEM, user_message, temperature=0.1)


# ── Outreach messages (cold email / LinkedIn) ────────────────────────────────

async def outreach_message(user_message: str) -> tuple[str, str]:
    """
    One outreach draft → JSON text {"subject", "body"} (parsed in outreach_service).
    Free providers only (Ved's decision): the prompt is small (~5K tokens, no full KB), which
    fits Groq's 8K tokens/minute; a second message in the same minute falls to Gemini. Low
    reasoning effort and a 2K cap keep it inside Groq's limit (prompt + cap both count).
    """
    return await call_ai(
        OUTREACH_SYSTEM, user_message, temperature=0.5,
        order=("Groq", "Gemini"), max_tokens=2048, reasoning_effort="low",
    )


async def profile_parse(user_message: str) -> tuple[str, str]:
    """
    A pasted LinkedIn profile → JSON text {"recipient_name", ...} (parsed in outreach_service).
    Free providers only, on smaller models than outreach drafts: rate limits are per model, so a
    paste and a draft in the same minute don't eat each other's budget. The trimmed paste is
    ~1-2K tokens; a 1K cap leaves room for the 20B model's short reasoning.
    """
    s = get_settings()
    return await call_ai(
        PROFILE_PARSE_SYSTEM, user_message, temperature=0.1,
        order=("Groq", "Gemini"), max_tokens=1024, reasoning_effort="low",
        models={"Groq": s.profile_groq_model, "Gemini": s.profile_gemini_model},
    )


# ── Job-fit check (before generating) ────────────────────────────────────────

async def fit_check(digest: str, job_description: str) -> tuple[str, str]:
    """
    JD vs the compact KB digest → JSON text (parsed and scored in fit_service).
    Free providers only, like outreach: the digest is ~3-4K tokens (the full KB never goes), so
    prompt + a 1.5K cap stays under Groq's 8K tokens/minute; a second check inside a minute falls
    to Gemini.
    """
    user_message = f"""CANDIDATE DIGEST:
{digest}

JOB DESCRIPTION:
{job_description}

Output the JSON object only."""
    return await call_ai(
        FIT_CHECK_SYSTEM, user_message, temperature=0.1,
        order=("Groq", "Gemini"), max_tokens=1536, reasoning_effort="low",
        max_retries=0,  # Ved is waiting on the screen: a Groq 429 goes straight to Gemini
        quick_retry=True,  # …unless it says "retry in ≤3 s"; a Gemini 503 gets one more try
    )


# ── Application Q&A (screening / supplemental questions) ─────────────────────

QA_MAX_TOKENS = 1536  # answers use ~150-400 tokens; the rest is room for reasoning
GROQ_TPM = 8000  # Groq free tier: prompt + max_tokens per minute, per model


def estimate_tokens(text: str) -> int:
    """Rough: ~3.8 characters per token (measured on real Q&A prompts: 3.87). Errs slightly high."""
    return int(len(text) / 3.8)


async def qa_answer(user_message: str) -> tuple[str, str]:
    """
    One answer → JSON text {"answer", "used_ids", "not_in_kb"} (parsed in qa_service).
    Free providers only, like outreach. Code already trimmed the prompt (one or two KB entries, not
    the KB); when it still won't fit Groq's 8K tokens/minute — usually a story with a long entry —
    Gemini goes first, so we don't spend a request (and Ved's time) on a guaranteed 429.
    """
    prompt_tokens = estimate_tokens(QA_SYSTEM) + estimate_tokens(user_message)
    fits_groq = prompt_tokens + QA_MAX_TOKENS <= GROQ_TPM - 300  # headroom for the estimate
    logger.info(f"Q&A prompt ≈ {prompt_tokens} tokens → {'Groq' if fits_groq else 'Gemini'} first")
    return await call_ai(
        QA_SYSTEM, user_message, temperature=0.4,
        # GeminiLite is the last resort: its own rate bucket, so a flash overload rarely hits it too.
        order=("Groq", "Gemini", "GeminiLite") if fits_groq else ("Gemini", "Groq", "GeminiLite"),
        max_tokens=QA_MAX_TOKENS, reasoning_effort="low",
        # Gemini's hidden thinking counts as output and it has no 8K/min squeeze, so it gets room.
        caps={"Gemini": 4096, "GeminiLite": 4096},
        # The SDK's own retry waits out a long 429 (~40 s); ours retries once, only for short waits.
        max_retries=0,
        quick_retry=True,
    )
