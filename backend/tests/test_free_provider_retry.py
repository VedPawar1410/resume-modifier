"""Free-provider resilience: the bounded quick retry, the GeminiLite fallback, cancel, and Q&A
keeping a usable answer when the "shorten it" rewrite call fails.
The openai client is faked (scripted per model), so this makes no network calls and spends nothing.
Run: cd backend && source venv/bin/activate && pytest tests
"""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from openai import APIStatusError

import services.ai_service as ai
import services.qa_service as qa

SETTINGS = SimpleNamespace(
    anthropic_api_key="", kb_model="claude-x", groq_api_key="g", gemini_api_key="k",
    gemini_model="flash", profile_gemini_model="flash-lite", openrouter_api_key="",
)


def status_error(code: int, retry_after: str | None = None) -> APIStatusError:
    headers = {"retry-after": retry_after} if retry_after else {}
    response = httpx.Response(code, headers=headers, request=httpx.Request("POST", "https://fake"))
    return APIStatusError(f"Error code: {code}", response=response, body=None)


class FakeStream:
    def __init__(self, text: str):
        self.chunks = [SimpleNamespace(usage=None, choices=[SimpleNamespace(
            delta=SimpleNamespace(content=text), finish_reason="stop")])]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for c in self.chunks:
            yield c


@pytest.fixture()
def fake(monkeypatch):
    """script[model] = list of outcomes (an exception to raise, or response text). calls = models tried."""
    script: dict[str, list] = {}
    calls: list[str] = []
    sleeps: list[float] = []

    class FakeClient:
        def __init__(self, **_kw):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, model, **_kw):
            calls.append(model)
            outcome = script[model].pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return FakeStream(outcome)

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(ai, "AsyncOpenAI", FakeClient)
    monkeypatch.setattr(ai, "get_settings", lambda: SETTINGS)
    monkeypatch.setattr(ai.asyncio, "sleep", fake_sleep)
    return SimpleNamespace(script=script, calls=calls, sleeps=sleeps)


def run(coro):
    return asyncio.run(coro)


def test_503_gets_one_quick_retry(fake):
    fake.script["flash"] = [status_error(503), "ok"]
    text, model = run(ai.call_ai("s", "u", order=("Gemini",), quick_retry=True))
    assert (text, model) == ("ok", "flash")
    assert fake.sleeps == [ai.QUICK_RETRY_DEFAULT_WAIT]


def test_short_retry_after_is_honoured(fake):
    fake.script[ai.GROQ_MODEL] = [status_error(429, "1"), "ok"]
    assert run(ai.call_ai("s", "u", order=("Groq",), quick_retry=True))[0] == "ok"
    assert fake.sleeps == [1.0]


def test_long_retry_after_moves_on(fake):
    fake.script[ai.GROQ_MODEL] = [status_error(429, "30")]
    fake.script["flash"] = ["from gemini"]
    text, model = run(ai.call_ai("s", "u", order=("Groq", "Gemini"), quick_retry=True))
    assert model == "flash" and fake.sleeps == []


def test_retry_is_bounded_to_one(fake):
    fake.script["flash"] = [status_error(503), status_error(503)]
    with pytest.raises(ai.AIServiceError):
        run(ai.call_ai("s", "u", order=("Gemini",), quick_retry=True))
    assert fake.calls == ["flash", "flash"]


def test_no_quick_retry_by_default(fake):
    """Résumé generation and outreach don't opt in — their behaviour is unchanged."""
    fake.script["flash"] = [status_error(503)]
    with pytest.raises(ai.AIServiceError):
        run(ai.call_ai("s", "u", order=("Gemini",)))
    assert fake.calls == ["flash"] and fake.sleeps == []


def test_qa_falls_back_to_gemini_lite(fake):
    """The live failure: Gemini overloaded, Groq out of budget → the lite model answers."""
    fake.script["flash"] = [status_error(503), status_error(503)]
    fake.script[ai.GROQ_MODEL] = [status_error(429, "40")]
    fake.script["flash-lite"] = ['{"answer": "hi"}']
    text, model = run(ai.qa_answer("x" * 40_000))  # too big for Groq → Gemini first
    assert model == "flash-lite"
    assert fake.calls == ["flash", "flash", ai.GROQ_MODEL, "flash-lite"]


def test_cancel_during_retry_wait_stops_everything(fake, monkeypatch):
    """A cancel (client disconnect) mid-wait must not fall through to the next provider."""
    async def cancelled_sleep(_s):
        raise asyncio.CancelledError
    monkeypatch.setattr(ai.asyncio, "sleep", cancelled_sleep)
    fake.script["flash"] = [status_error(503)]
    fake.script[ai.GROQ_MODEL] = ["should not be reached"]
    with pytest.raises(asyncio.CancelledError):
        run(ai.call_ai("s", "u", order=("Gemini", "Groq"), quick_retry=True))
    assert fake.calls == ["flash"]


def test_friendly_error():
    err = ai.AIServiceError("All AI providers failed.\nGemini: overloaded (503)\nGroq: rate limit hit (retry-after: 1s)")
    msg = ai.friendly_free_error(err)
    assert msg.startswith("Gemini is overloaded and Groq's per-minute limit is used up — try again in a minute.")
    assert "Gemini: overloaded (503)" in msg


KB = """## Projects
### [proj-demo] Demo — An LLM app
- summary: built an llm app
#### Context
A demo project.
#### What I did
Built it.
"""
LATEX = "% kb-ids: proj-demo\n\\begin{document}Demo\\end{document}"


def test_qa_keeps_first_answer_when_rewrite_fails(monkeypatch):
    long_answer = " ".join(["word"] * 30)
    outcomes = [json.dumps({"answer": long_answer, "used_ids": ["proj-demo"]}), ai.AIServiceError("busy")]

    async def fake_qa_answer(_message):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome, "flash"

    monkeypatch.setattr(qa, "qa_answer", fake_qa_answer)
    req = qa.QARequest(question="Describe a project where you used LLMs", limit=20)
    answer = run(qa.answer_question(req, KB, "JD", LATEX))
    assert answer.answer == long_answer
    assert "over your 20 limit" in answer.warning


def test_qa_still_raises_when_first_call_fails(monkeypatch):
    async def failing(_message):
        raise ai.AIServiceError("busy")
    monkeypatch.setattr(qa, "qa_answer", failing)
    with pytest.raises(ai.AIServiceError):
        run(qa.answer_question(qa.QARequest(question="Describe a project you built"), KB, "JD", LATEX))
