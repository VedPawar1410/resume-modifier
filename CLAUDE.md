# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

### Backend
```bash
# Activate virtualenv (required before all backend commands)
source backend/venv/bin/activate

# Run dev server
cd backend && uvicorn main:app --reload --host 0.0.0.0 --port 8000

# Install dependencies
pip install -r backend/requirements.txt
```

### Frontend
```bash
cd frontend && npm run dev        # Dev server at http://localhost:5173
cd frontend && npm run build      # TypeScript check + Vite build
cd frontend && npm run lint       # ESLint
```

### Prerequisites
- **TeX Live** must be installed for PDF generation: `brew install --cask mactex-no-gui`
- `/Library/TeX/texbin` must be in PATH for `pdflatex` to be found
- `.env` at repo root with `ANTHROPIC_API_KEY` (primary), optionally `GROQ_API_KEY` / `OPENROUTER_API_KEY` (fallbacks)
- The knowledge base: private repo `VedPawar1410/resume-knowledge-base` cloned next to this one
  (`../resume-knowledge-base/kb.md`), or `KB_PATH` set in `.env`. **Never copy KB data into this repo — it is public.**

## Architecture

Two-process app: a **FastAPI backend** (`backend/`) and a **React/Vite frontend** (`frontend/`). There is no shared code between them.

Resumes are generated from a **knowledge base** (`kb.md`, a structured Markdown file of all the
candidate's work, kept in a separate private repo with its format contract `TEMPLATE.md` and the
`kb-ingest` Claude Code skill). There are no saved base resumes.

### Backend data flow

```
POST /api/generate-from-kb {job_description}
  → routers/kb.py                         — orchestrates the pipeline, saves the result to history
  → services/kb_service.py::load_kb()     — reads kb.md, strips template guidance comments
  → services/ai_service.py::generate_from_kb()  — KB + JD + LaTeX template → full LaTeX document
  → services/latex_service.py::compile_latex()  — pdflatex × 2 passes
      on compile error → ai_service.fix_document_error()   (one pass)
      on > 1 page      → ai_service.shorten_to_one_page()   (one pass)
      a repair is rejected if kb_service.lost_content() says it dropped core sections/bullets
  → returns KBGenerateResponse (modified_latex, pdf_base64, kb_ids, page_count, model, retry_count)
```

**Prompts** (`backend/prompts/`): `kb_generate_system.txt` holds the selection, no-fabrication and
one-page rules; `kb_resume_template.tex` is the exact preamble/macros plus a placeholder body layout
(placeholders, not real content, so the model can't copy facts that aren't in the KB).

**BA résumé mode** (optional): `role_mode: "ba"` on the generate request makes the router call
`generate_ba_from_kb()`, which sends `kb_generate_system.txt` + `kb_generate_ba_addendum.txt` (analyst framing,
same facts). Omitted / `"default"` = the unchanged `generate_from_kb()` call; `tests/test_ba_mode.py` pins a hash
of the default prompt so it can't drift by accident. The frontend sends `role_mode` only when it is `"ba"`.

**Traceability**: the model writes `% kb-ids: exp-x, proj-y` as line 1 of the LaTeX — the KB entries
it used. `extract_kb_ids()` parses it; history keeps it because it lives inside the stored LaTeX.

**AI service** (`ai_service.py`): every provider is called through the `openai` SDK (all expose
OpenAI-compatible endpoints). Order: Claude (`KB_MODEL`, default `claude-haiku-5-5`, via
`https://api.anthropic.com/v1/`) → Groq (`openai/gpt-oss-120b`) → OpenRouter (free deepseek).
`call_ai(order=...)` picks which providers to try; outreach passes `("Groq", "Gemini")` (Gemini via
Google's OpenAI-compatible endpoint, `GEMINI_MODEL`), so it never falls through to paid Claude.
Gotchas: Claude rejects `temperature` and spends hidden thinking tokens that count as output, so it
gets a 32k output cap; Groq's free tier counts prompt + `max_tokens` against an 8k tokens/min limit,
so a full KB prompt usually exceeds it. A `finish_reason == "length"` response is treated as a failure.

**Page count** (`kb_service.count_pdf_pages`): pdfTeX compresses the page tree into object streams,
so it decompresses streams with zlib to read `/Count`.

**Routers**:
- `GET /api/health` — checks pdflatex availability
- `GET /api/kb` — KB status (found, entry counts by section, last_updated)
- `POST /api/generate-from-kb` — the main pipeline above
- `POST /api/compile` — recompile raw LaTeX to PDF with no AI (used by live-edit in frontend)
- `/api/history…` — list / get LaTeX or PDF / rename / delete saved resumes (`mode="kb"`);
  `PUT /api/history/{id}/latex` saves edited LaTeX and recompiles (editor autosave)
- `/api/history/{id}/outreach` — `GET` who-to-contact guide (search links built from the
  `% title:` line, no AI) + saved drafts; `POST` writes one message (`services/outreach_service.py`,
  prompt `prompts/outreach_system.txt`, JD + résumé + KB Profile/Targeting only); `PATCH`/`DELETE`
  one draft. Drafts live as a JSON list in the `outreach` column.
  `POST /api/history/{id}/outreach/parse-profile` reads a pasted LinkedIn profile into the recipient
  fields (code trims the page chrome, `profile_parse()` on its own smaller models, code checks school
  and company). Nothing stored. Prompt edits need a backend restart (`--reload` watches only `.py`).
- `/api/history/{id}/qa` — Application Q&A (`services/qa_service.py`, prompt `prompts/qa_system.txt`):
  code types the question, picks + trims the KB entries it's about, one free call (Gemini first when
  the prompt won't fit Groq's 8K/min); answers in the `qa` column; `POST …/qa/similar` = word overlap
  across all résumés, no AI.

### Frontend state flow

Two-step flow: `ComposeView` (KB status + JD input + staged loader) → `ResultView` (title, chips,
toolbar, PDF "sheet", optional split LaTeX editor). `Sidebar` lists history grouped by day with
rename/delete. `useResume` (hook) owns the phase (`compose | generating | opening | result`), the open
résumé and saving. `App.tsx` keys `ResultView` by record id so editor state resets per résumé.

Editor edits are debounced and sent to `PUT /api/history/{id}/latex`, which saves the LaTeX **and**
recompiles in one call (autosave + live preview). The stored PDF is only replaced when the edit
compiles. The PDF embed uses `#view=Fit` so reloads never lose scroll position.

The model's line-2 `% title: Company — Role` comment becomes the history label.

Plans, ideas and the user's to-dos live in `ROADMAP.md`; feature ideas in depth in `docs/ideas/`.

PDF is returned as base64 from the API; the frontend converts it to a blob URL via `URL.createObjectURL` and revokes the previous one on each new result.

### Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | Yes | Primary AI provider (Claude) |
| `KB_MODEL` | No | Claude model id (default `claude-haiku-5-5`) |
| `KB_PATH` | No | Path to kb.md (default `../resume-knowledge-base/kb.md`) |
| `GROQ_API_KEY` | No | Fallback AI provider |
| `OPENROUTER_API_KEY` | No | Second fallback AI provider |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | For outreach | Free Gemini (after Groq) for outreach messages; model default `gemini-3.5-flash` (override when Google retires it — a 404) |
| `PROFILE_GROQ_MODEL`, `PROFILE_GEMINI_MODEL` | No | Models for reading a pasted profile (default `openai/gpt-oss-20b`, `gemini-3.5-flash-lite`) — their own rate-limit buckets |
| `KB_GITHUB_REPO`, `GITHUB_TOKEN` | Deployed | Read kb.md from the private repo via the GitHub API (60 s cache) instead of `KB_PATH` |
| `DATABASE_URL` | Deployed | Neon Postgres (converted for asyncpg in `database.py`); unset = local SQLite |
| `APP_PASSWORD`, `AUTH_SECRET` | Deployed | Password gate (`routers/auth.py`); unset = no gate |
| `CORS_ORIGINS` | Deployed | Extra allowed origins (the Vercel URL), comma-separated |

`get_settings()` in `utils/config.py` is `@lru_cache`d — call it fresh in tests by clearing the cache.

### Deployment (see `docs/DEPLOYMENT.md`)

Vercel (frontend, `VITE_API_BASE_URL`) → Azure Container Apps (`backend/Dockerfile`, scale to zero) →
Neon Postgres; CI/CD in `.github/workflows/`. Gotchas:
- **Password gate is a plain ASGI middleware** (`PasswordGate` in `main.py`). Don't convert it to
  `@app.middleware("http")`: BaseHTTPMiddleware hides client disconnects, which silently broke Cancel
  (a cancelled generation ran to the end and was billed).
- **LaTeX sandbox** (`latex_service.py`): TeX Live 2026's `openin_any=p` does *not* block absolute-path
  reads, so pdflatex runs with a minimal env and, in the container (root), as `nobody` via `setpriv`
  — it then can't read `/proc/1/environ`. The container must run as root for this.
- New DB columns go in `ADDED_COLUMNS` in `database.py` (create_all never alters existing tables).
- `backend/.dockerignore` keeps `*.db`, `backups/` and `.env` out of the public image.
