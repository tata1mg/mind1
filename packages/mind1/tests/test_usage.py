"""Usage recording: off by default, records names not content, never breaks serving."""
from __future__ import annotations

import asyncio
import sqlite3
import time

import pytest
from mind1 import usage
from mind1.usage import (
    Recorder,
    RecordingServer,
    current_session,
    new_session,
    open_recorder,
    session_id,
)
from mind1.usage_report import NoUsageData, summary


def rows(path, kind=None):
    conn = sqlite3.connect(str(path))
    try:
        if kind:
            return conn.execute("select tool, ok, arg_keys, session, client from events "
                                "where kind = ? order by rowid", (kind,)).fetchall()
        return conn.execute("select kind from events").fetchall()
    finally:
        conn.close()


def recorder(tmp_path, **kw):
    rec = Recorder(str(tmp_path / "u.db"), **kw).start()
    return rec


# -- the flag ------------------------------------------------------------------------

def test_recording_is_off_when_nothing_asked_for_it(tmp_path, monkeypatch):
    monkeypatch.delenv(usage.FLAG, raising=False)
    assert usage.enabled() is False
    assert open_recorder(str(tmp_path / "mind1.db")) is None
    assert not (tmp_path / "mind1.usage.db").exists()


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_the_flag_accepts_the_usual_spellings(monkeypatch, value):
    monkeypatch.setenv(usage.FLAG, value)
    assert usage.enabled() is True


def test_a_flag_nobody_can_read_is_an_error_rather_than_a_silent_off(monkeypatch):
    # Silently treating MIND1_USAGE=yes-please as off would leave an operator waiting for
    # data that is never coming, with nothing anywhere saying why.
    monkeypatch.setenv(usage.FLAG, "yes-please")
    with pytest.raises(SystemExit):
        usage.enabled()


# -- where it writes -----------------------------------------------------------------

def test_the_usage_file_sits_beside_the_index_it_describes(monkeypatch):
    monkeypatch.delenv("MIND1_USAGE_DB", raising=False)
    assert usage.usage_db_path("/srv/data/mind1.db") == "/srv/data/mind1.usage.db"
    assert usage.usage_db_path("/elsewhere/other.db") == "/elsewhere/other.usage.db"


def test_an_in_memory_index_has_nowhere_to_record_to(monkeypatch):
    monkeypatch.delenv("MIND1_USAGE_DB", raising=False)
    assert usage.usage_db_path(":memory:") == ""


def test_the_path_can_be_moved_off_the_index_volume(monkeypatch, tmp_path):
    monkeypatch.setenv("MIND1_USAGE_DB", str(tmp_path / "elsewhere.db"))
    assert usage.usage_db_path("/srv/data/mind1.db") == str(tmp_path / "elsewhere.db")


# -- what it records -----------------------------------------------------------------

def test_a_call_is_recorded_with_its_tool_outcome_and_argument_names(tmp_path):
    rec = recorder(tmp_path)
    current_session.set(new_session("s1"))

    def list_services(codebase: str = "", limit: int = 10) -> dict:
        return {"ok": True}

    wrapped = usage.timed(list_services, rec)
    wrapped(codebase="payments-service", limit=5)
    rec.close()

    (tool, ok, arg_keys, session, _client), = rows(tmp_path / "u.db", "call")
    assert (tool, ok, session) == ("list_services", 1, "s1")
    # Names only. The value "payments-service" is a repository name and is not written.
    assert arg_keys == "codebase,limit"
    assert "payments" not in (arg_keys or "")


def test_a_tool_that_raises_is_recorded_as_a_failure_and_still_raises(tmp_path):
    rec = recorder(tmp_path)

    def get_callers(symbol: str = "") -> dict:
        raise RuntimeError("no such symbol")

    with pytest.raises(RuntimeError):
        usage.timed(get_callers, rec)(symbol="x")
    rec.close()
    (tool, ok, _keys, _session, _client), = rows(tmp_path / "u.db", "call")
    assert (tool, ok) == ("get_callers", 0)


def test_an_async_tool_is_recorded_too(tmp_path):
    # Every tool is async by the time it is registered: `offloaded` turns it into one.
    rec = recorder(tmp_path)

    async def get_service_graph(min_confidence: str = "") -> dict:
        return {}

    asyncio.run(usage.timed(get_service_graph, rec)(min_confidence="high"))
    rec.close()
    (tool, ok, keys, _s, _c), = rows(tmp_path / "u.db", "call")
    assert (tool, ok, keys) == ("get_service_graph", 1, "min_confidence")


def test_a_session_costs_one_row_however_many_requests_it_makes(tmp_path):
    rec = recorder(tmp_path)
    for _ in range(50):
        rec.session("s1", "claude-code/1.0")
    rec.session("s2", "cursor/2.0")
    rec.close()
    assert len(rows(tmp_path / "u.db", "session")) == 2


def test_registering_through_the_recording_server_keeps_the_tool_contract(tmp_path):
    # FastMCP builds the schema from the signature and the description from the docstring,
    # so a wrapper that loses either would silently change what an agent is offered.
    rec = recorder(tmp_path)
    registered = {}

    class FakeMCP:
        def tool(self, *_a, **_kw):
            def register(fn):
                registered["fn"] = fn
                return fn
            return register

    server = RecordingServer(FakeMCP(), rec)

    @server.tool()
    def list_interfaces(service: str, kind: str = "http") -> dict:
        """Endpoints and queues for one service."""
        return {}

    import inspect
    fn = registered["fn"]
    assert fn.__name__ == "list_interfaces"
    assert fn.__doc__ == "Endpoints and queues for one service."
    assert list(inspect.signature(fn).parameters) == ["service", "kind"]
    rec.close()


# -- failure must not reach the server -------------------------------------------------

def test_a_recorder_that_cannot_open_its_file_stays_quietly_inert(tmp_path):
    # A file where a directory should be: nothing can make this path work.
    (tmp_path / "blocked").write_text("not a directory")
    rec = Recorder(str(tmp_path / "blocked" / "u.db")).start()
    rec.session("s1", "x")          # must not raise
    usage.timed(lambda: None, rec)()
    rec.close()
    assert (tmp_path / "blocked").read_text() == "not a directory"


def test_a_directory_named_but_not_created_is_made_rather_than_refused(tmp_path):
    # $MIND1_USAGE_DB pointing somewhere new is the ordinary case, and left to SQLite it
    # fails with "unable to open database file", which reads like a permission problem.
    rec = Recorder(str(tmp_path / "fresh" / "u.db")).start()
    rec.session("s1", "x")
    rec.close()
    assert len(rows(tmp_path / "fresh" / "u.db", "session")) == 1


def test_a_full_queue_drops_events_rather_than_making_a_caller_wait(tmp_path, monkeypatch):
    # A usage log is never worth a slower answer, so the queue is bounded and overflow is
    # counted rather than blocking the request path.
    rec = Recorder(str(tmp_path / "u.db"))
    rec._live = True                 # no writer thread, so nothing drains the queue
    monkeypatch.setattr(usage, "QUEUE_MAX", 2)
    rec._q.maxsize = 2
    for i in range(10):
        rec.call(f"t{i}", True, 1.0)
    assert rec._dropped == 8


def test_retention_drops_rows_older_than_the_window(tmp_path):
    rec = recorder(tmp_path, retain_days=1)
    rec.close()
    conn = sqlite3.connect(str(tmp_path / "u.db"))
    old = int(time.time()) - 5 * 86400
    conn.execute("insert into events (ts, kind, tool) values (?, 'call', 'old')", (old,))
    conn.execute("insert into events (ts, kind, tool) values (?, 'call', 'new')",
                 (int(time.time()),))
    conn.commit()
    rec._sweep(conn)
    assert [r[0] for r in conn.execute("select tool from events")] == ["new"]
    conn.close()


# -- reading it back -------------------------------------------------------------------

def test_the_report_counts_sessions_calls_and_per_tool_latency(tmp_path):
    rec = recorder(tmp_path)
    rec.session("s1", "claude-code/1.0")
    rec.session("s2", "claude-code/1.0")
    current_session.set(new_session("s1"))
    for ms in (10, 20, 30, 40, 400):
        rec._put((int(time.time()), "call", "s1", "get_service_graph", 1, ms, "", None, None))
    rec._put((int(time.time()), "call", "s2", "get_callers", 0, 5, "symbol", None, None))
    rec.close()

    data = summary(str(tmp_path / "u.db"))
    assert data["totals"] == {"sessions": 2, "calls": 6, "errors": 1,
                              "calls_per_session": 3.0}
    graph, callers = data["tools"][0], data["tools"][1]
    assert (graph["tool"], graph["calls"], graph["p50_ms"], graph["p95_ms"]) == \
           ("get_service_graph", 5, 30, 400)
    assert (callers["tool"], callers["errors"]) == ("get_callers", 1)
    assert data["clients"] == [{"client": "claude-code/1.0", "sessions": 2}]


def test_the_report_covers_whole_local_days_so_two_runs_agree(tmp_path):
    rec = recorder(tmp_path)
    rec._put((int(time.time()) - 3 * 86400, "call", "s", "old_tool", 1, 1, "", None, None))
    rec._put((int(time.time()) - 30 * 86400, "call", "s", "ancient", 1, 1, "", None, None))
    rec.close()
    data = summary(str(tmp_path / "u.db"), days=7)
    assert [t["tool"] for t in data["tools"]] == ["old_tool"]
    assert data["window_days"] == 7


def test_reporting_on_a_server_that_never_recorded_says_so(tmp_path):
    with pytest.raises(NoUsageData):
        summary(str(tmp_path / "missing.usage.db"))


# -- the session middleware -------------------------------------------------------------

def _asgi(middleware, headers: dict, response_headers: dict = None, seen: dict = None):
    """Drive one request through a pure-ASGI middleware, no server involved."""
    scope = {"type": "http", "method": "POST", "path": "/mcp",
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}

    async def app(_scope, _receive, send):
        if seen is not None:
            seen["session"] = session_id()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(k.lower().encode(), v.encode())
                                for k, v in (response_headers or {}).items()]})
        await send({"type": "http.response.body", "body": b"{}"})

    async def receive():  # pragma: no cover - the body is never read here
        return {"type": "http.request", "body": b"", "more_body": False}

    sent = []

    async def send(message):
        sent.append(message)

    asyncio.run(middleware(app)(scope, receive, send))
    return sent


def test_a_session_is_caught_on_the_request_that_created_it(tmp_path):
    # The transport assigns the id and returns it on the initialize RESPONSE, so a
    # middleware that only reads request headers never sees a session's first request.
    from mind1.server.http import build_usage_middleware

    rec = recorder(tmp_path)
    _asgi(build_usage_middleware(rec), {"user-agent": "claude-code/1.0"},
          {"mcp-session-id": "new-session"})
    rec.close()
    (_t, _ok, _k, session, client), = rows(tmp_path / "u.db", "session")
    assert (session, client) == ("new-session", "claude-code/1.0")


def test_the_session_reaches_the_tool_that_runs_under_it(tmp_path):
    from mind1.server.http import build_usage_middleware

    rec = recorder(tmp_path)
    seen: dict = {}
    before = current_session.get()
    _asgi(build_usage_middleware(rec), {"mcp-session-id": "s9"}, {}, seen)
    rec.close()
    assert seen["session"] == "s9"
    # and the next request on this worker does not inherit it
    assert current_session.get() is before


def test_a_task_that_started_before_the_id_existed_still_sees_it(tmp_path):
    """The transport starts a session's task during its initialize request, and that task
    keeps the context it inherited. The id does not exist yet at that moment, so it is
    written into a box the task already holds rather than set after the fact."""
    import contextvars

    from mind1.server.http import build_usage_middleware

    rec = recorder(tmp_path)
    captured: dict = {}

    async def app(_scope, _receive, send):
        # Stands in for the per-session task: a copy of the context taken now.
        captured["ctx"] = contextvars.copy_context()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"mcp-session-id", b"assigned-later")]})
        await send({"type": "http.response.body", "body": b"{}"})

    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": []}

    async def receive():  # pragma: no cover
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        return None

    asyncio.run(build_usage_middleware(rec)(app)(scope, receive, send))
    rec.close()
    assert captured["ctx"].run(session_id) == "assigned-later"
