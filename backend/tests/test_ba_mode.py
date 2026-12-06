"""BA résumé mode is additive: the default generation path must not change at all.
Synthetic KB and JD only; AI, KB and pdflatex are stubbed. Run: cd backend && python -m pytest tests
"""
import asyncio
import hashlib
import os

os.environ["APP_PASSWORD"] = ""
os.environ["DATABASE_URL"] = ""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import database
import main
import routers.kb as kb_router
import services.ai_service as ai
from models.schemas import KBGenerateRequest

KB = "## Profile\n- name: Test Person\n"
JD = "Analyst at Example Co. SQL, Excel."
LATEX = "% kb-ids: exp-a\n% title: Example Co — Analyst\n\\documentclass{article}\\begin{document}x\\end{document}"

# sha256 of exactly what generate_from_kb sent to call_ai for (KB, JD), captured on main before
# BA mode existed. If this changes, the default résumé prompt changed: on purpose only.
DEFAULT_PROMPT_SHA256 = "2c05d4c4ffbdea581975133df9b420269f0afa37b964ded8c973cf64b78d4535"


def _capture(monkeypatch, fn):
    seen = {}

    async def fake_call_ai(system, user, temperature=0.3, **kw):
        seen.update(system=system, user=user, temperature=temperature, kw=kw)
        return "latex", "model"

    monkeypatch.setattr(ai, "call_ai", fake_call_ai)
    asyncio.run(fn(KB, JD))
    return seen


def test_default_prompt_is_byte_identical(monkeypatch):
    seen = _capture(monkeypatch, ai.generate_from_kb)
    assert seen["system"] is ai.KB_GENERATE_SYSTEM
    blob = repr((seen["system"], seen["user"], seen["temperature"], seen["kw"])).encode()
    assert hashlib.sha256(blob).hexdigest() == DEFAULT_PROMPT_SHA256


def test_ba_prompt_is_base_plus_addendum(monkeypatch):
    default = _capture(monkeypatch, ai.generate_from_kb)
    ba = _capture(monkeypatch, ai.generate_ba_from_kb)
    assert ba["system"] == ai.KB_GENERATE_SYSTEM + "\n\n" + ai.KB_GENERATE_BA_ADDENDUM
    assert "BUSINESS ANALYST MODE" in ba["system"]
    assert ba["user"] == default["user"]  # same KB, template and JD; only the framing differs
    assert ba["temperature"] == default["temperature"]


def test_addendum_loads():
    assert ai.KB_GENERATE_BA_ADDENDUM.startswith("BUSINESS ANALYST MODE")


def test_schema_role_mode():
    assert KBGenerateRequest(job_description=JD).role_mode == "default"
    assert KBGenerateRequest(job_description=JD, role_mode="ba").role_mode == "ba"
    with pytest.raises(ValidationError):
        KBGenerateRequest(job_description=JD, role_mode="sales")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    Session = async_sessionmaker(engine, expire_on_commit=False)

    async def setup():
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
    asyncio.run(setup())

    async def get_db():
        async with Session() as session:
            yield session

    calls = []

    async def fake_default(*args, **kwargs):
        calls.append(("default", args, kwargs))
        return LATEX, "stub"

    async def fake_ba(*args, **kwargs):
        calls.append(("ba", args, kwargs))
        return LATEX, "stub"

    main.app.dependency_overrides[database.get_db] = get_db
    monkeypatch.setattr(kb_router, "load_kb", lambda: KB)
    monkeypatch.setattr(kb_router, "generate_from_kb", fake_default)
    monkeypatch.setattr(kb_router, "generate_ba_from_kb", fake_ba)
    monkeypatch.setattr(kb_router, "compile_latex", lambda latex: (b"%PDF-1.4 stub", None))
    monkeypatch.setattr(kb_router, "count_pdf_pages", lambda pdf: 1)
    yield TestClient(main.app), calls
    main.app.dependency_overrides.clear()


def test_router_default_uses_the_unchanged_call(client):
    c, calls = client
    assert c.post("/api/generate-from-kb", json={"job_description": JD}).json()["success"]
    assert calls == [("default", (KB, JD), {})]  # two positional args, as before


def test_router_ba_uses_ba_function(client):
    c, calls = client
    assert c.post("/api/generate-from-kb", json={"job_description": JD, "role_mode": "ba"}).json()["success"]
    assert calls == [("ba", (KB, JD), {})]


def test_router_rejects_unknown_mode(client):
    c, calls = client
    assert c.post("/api/generate-from-kb", json={"job_description": JD, "role_mode": "x"}).status_code == 422
    assert calls == []
