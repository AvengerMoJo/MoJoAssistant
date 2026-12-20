"""Owner-hub chat can list/read/ingest documents and use the web, inside the folders the owner allows."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.scheduler import chat_documents as docs
from app.scheduler.interaction_mode import InteractionMode
from app.scheduler.role_chat import RoleChatSession


@pytest.fixture
def mem(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    (tmp_path / "content").mkdir()
    (tmp_path / "content" / "card_2026.md").write_text("resolution " * 100)
    (tmp_path / "card_2025.md").write_text("last year " * 100)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "resource_pool.json").write_text("{}")
    (tmp_path / "roles" / "paul").mkdir(parents=True)
    (tmp_path / "roles" / "paul" / "notes.md").write_text("private")
    (tmp_path / "content" / "api_token.txt").write_text("x")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "a.md").write_text("not allowed folder")
    return tmp_path


def chat(scheduler=None, mode=InteractionMode.OWNER_HUB):
    return RoleChatSession(role_id="anna", session_id="hub_anna_t", mode=mode, scheduler=scheduler)


def call(c, name, **args):
    import asyncio
    return json.loads(asyncio.run(c._execute_tool(name, args)))


def test_reads_allowed_documents(mem):
    c = chat()
    assert call(c, "read_document", path="content/card_2026.md")["success"]
    assert call(c, "read_document", path="card_2025.md")["success"]  # text file in the memory root
    assert call(c, "read_document", path=str(mem / "content" / "card_2026.md"))["success"]  # absolute


@pytest.mark.parametrize("path", ["config/resource_pool.json", "roles/paul/notes.md", "content/api_token.txt",
                                  "other/a.md", "/etc/passwd", "../../etc/hostname"])
def test_refuses_with_a_reason(mem, path):
    out = call(chat(), "read_document", path=path)
    assert out["success"] is False and out["error"]


def test_symlink_out_of_allowed_folder_is_refused(mem):
    (mem / "content" / "link.md").symlink_to(mem / "config" / "resource_pool.json")
    assert call(chat(), "read_document", path="content/link.md")["success"] is False


def test_reading_pages_long_files(mem):
    out = call(chat(), "read_document", path="content/card_2026.md", max_chars=100)
    assert out["truncated"] and out["next_offset"] == 100 and len(out["content"]) == 100


def test_list_documents_filters_and_hides_unreadable(mem):
    paths = [d["path"] for d in call(chat(), "list_documents", query="card")["documents"]]
    assert sorted(paths) == ["card_2025.md", "content/card_2026.md"]
    assert not any("token" in p or "config" in p for p in call(chat(), "list_documents")["documents"] and paths)


def test_ingest_queues_a_role_scoped_dreaming_task(mem):
    sched = MagicMock(); sched.add_task.return_value = True
    out = call(chat(sched), "ingest_document", path="content/card_2026.md", title="Card 2026")
    assert out["success"]
    task = sched.add_task.call_args[0][0]
    assert task.type.value == "dreaming" and task.config["mode"] == "document"
    assert task.config["role_id"] == "anna" and task.config["source"] == "conversation"
    assert task.config["doc_id"] == "documents/anna/card_2026"


def test_ingest_needs_exactly_one_source_and_a_scheduler(mem):
    assert call(chat(MagicMock()), "ingest_document")["success"] is False
    assert call(chat(MagicMock()), "ingest_document", path="a", url="http://x")["success"] is False
    assert call(chat(None), "ingest_document", path="card_2025.md")["success"] is False


def test_duplicate_ingest_reports_instead_of_claiming_success(mem):
    sched = MagicMock(); sched.add_task.return_value = False
    assert call(chat(sched), "ingest_document", path="card_2025.md")["success"] is False


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000/", "http://localhost/", "http://192.168.2.249/",
                                 "file:///etc/passwd", "http://169.254.169.254/latest"])
def test_fetch_refuses_non_public_targets(mem, url):
    with patch.object(RoleChatSession, "_registry_call", new=AsyncMock()) as reg:
        out = call(chat(), "fetch_url", url=url)
    assert out["success"] is False
    reg.assert_not_called()


def test_fetch_public_page_goes_to_the_registry(mem):
    with patch.object(RoleChatSession, "_registry_call", new=AsyncMock(return_value={"success": True, "content": "x"})) as reg, \
         patch("app.scheduler.chat_documents.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        assert call(chat(), "fetch_url", url="https://example.com/a")["success"]
    reg.assert_awaited_once()


def test_owner_hub_gets_the_tools_other_modes_do_not(mem):
    caps = ["knowledge", "file", "web", "orchestration"]
    hub = {t["function"]["name"] for t in chat()._get_chat_tools(caps)}
    assert {"read_document", "list_documents", "ingest_document", "web_search", "fetch_url"} <= hub
    for mode in (InteractionMode.MEMBER_HUB, InteractionMode.ROLE_CHAT, InteractionMode.DASHBOARD_CHAT):
        names = {t["function"]["name"] for t in chat(mode=mode)._get_chat_tools(caps)}
        assert not names & {"read_document", "ingest_document", "web_search", "fetch_url"}


def test_knowledge_search_matches_words_in_any_order(mem):
    ku = mem / "roles" / "anna" / "knowledge_units" / "documents" / "anna" / "card"
    ku.mkdir(parents=True)
    (ku / "archive_v1.json").write_text(json.dumps({"knowledge_units": [
        {"core_meaning": "The 2025 resolution card was written last year.", "source": "card"}]}))
    assert len(chat()._search_knowledge("last year's resolution")) == 1
    assert chat()._search_knowledge("resolution zebra") == []


# ---- hub carry-over of earlier days ----

def _write_session(mem, sid, ex, stype="owner_hub", active="2026-12-16T10:00:00"):
    d = mem / "roles" / "anna" / "chat_history"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.json").write_text(json.dumps({"session_id": sid, "session_type": stype, "last_active": active,
                                               "exchanges": [{"user": u, "assistant": a} for u, a in ex]}))


def _hub(sid):
    return RoleChatSession(role_id="anna", session_id=sid, mode=InteractionMode.OWNER_HUB)


def _prompt(c, history=()):
    return c._build_messages("SYS", "", "", list(history), "hi")[0]["content"]


def test_new_day_carries_yesterdays_tail(mem):
    _write_session(mem, "hub_anna_20261215", [("resolution card?", "it is in content/")])
    p = _prompt(_hub("hub_anna_20261216"))
    assert "Earlier conversation" in p and "resolution card?" in p and "[20261215]" in p


def test_carry_over_skips_other_hubs_current_session_and_non_hub(mem):
    _write_session(mem, "hub_anna_20261215", [("member secret", "x")], stype="member_hub")
    _write_session(mem, "hub_anna_20261216", [("today's own", "y")])
    assert "Earlier conversation" not in _prompt(_hub("hub_anna_20261216"))
    _write_session(mem, "hub_anna_20261214", [("old owner chat", "z")])
    assert "old owner chat" in _prompt(_hub("hub_anna_20261216"))
    assert "member secret" not in _prompt(_hub("hub_anna_20261216"))
    c = RoleChatSession(role_id="anna", session_id="chat_anna_1", mode=InteractionMode.ROLE_CHAT)
    assert "Earlier conversation" not in _prompt(c)


def test_carry_over_fills_only_the_missing_turns_and_stays_unsaved(mem):
    _write_session(mem, "hub_anna_20261215", [(f"q{i}", f"a{i}") for i in range(20)])
    today = [{"user": f"t{i}", "assistant": f"r{i}"} for i in range(8)]
    p = _prompt(_hub("hub_anna_20261216"), today)
    assert "q19" in p and "q18" in p and "q17" not in p  # 10 - 8 = 2 carried
    assert not (mem / "roles" / "anna" / "chat_history" / "hub_anna_20261216.json").exists()
    assert "Earlier conversation" not in _prompt(_hub("hub_anna_20261216"), today * 2)  # full history today


def test_knowledge_search_reads_units_stored_under_content(tmp_path, monkeypatch):
    """Units written by the current dreaming pipeline use `content`, older ones `core_meaning`."""
    import json
    from app.scheduler import role_chat

    monkeypatch.setattr(role_chat, "get_memory_subpath", lambda *p: str(tmp_path.joinpath(*p)))
    d = tmp_path / "roles" / "anna" / "knowledge_units" / "documents" / "anna" / "card"
    d.mkdir(parents=True)
    (d / "archive_v1.json").write_text(json.dumps({"knowledge_units": [
        {"content": "We traveled to Dongbei for Chinese New Year.", "quote": "Dongbei", "source_doc_id": "documents/anna/card"},
        {"core_meaning": "Older schema unit about Harbin lottery.", "quote": "", "source": "old"},
    ]}))
    s = role_chat.RoleChatSession("anna", session_id="t_unit_schema")
    assert any("Dongbei" in r["content"] for r in s._search_knowledge("Dongbei"))
    assert any("Harbin" in r["content"] for r in s._search_knowledge("Harbin"))


def test_knowledge_search_answers_a_natural_question_and_ranks_by_matches(tmp_path, monkeypatch):
    """A question rarely repeats a unit's exact words: most words must match, the best match comes first."""
    import json
    from app.scheduler import role_chat

    monkeypatch.setattr(role_chat, "get_memory_subpath", lambda *p: str(tmp_path.joinpath(*p)))
    d = tmp_path / "roles" / "anna" / "knowledge_units" / "documents" / "anna" / "card"
    d.mkdir(parents=True)
    (d / "archive_v1.json").write_text(json.dumps({"knowledge_units": [
        {"content": "The 2025 card mentions a Harbin lottery.", "source_doc_id": "documents/anna/card"},
        {"content": "Our annual letter for Christmas 2025 opens with a greeting.", "source_doc_id": "documents/anna/card"},
        {"content": "Unrelated note about the weather.", "source_doc_id": "documents/anna/card"},
    ]}))
    s = role_chat.RoleChatSession("anna", session_id="t_ranked_search")
    found = s._search_knowledge("What do you remember about the Christmas 2025 letter?")
    assert found and "Christmas 2025" in found[0]["content"]  # 3 of 3 words beats the 1-word 2025 unit
    assert not any("weather" in r["content"] for r in found)
    assert s._search_knowledge("resolution zebra quokka") == []
