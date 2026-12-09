"""Local-only record of what the server was asked to do, off unless an operator asks.

An operator with an HTTP deployment has no way to tell whether anyone uses the index.
uvicorn's access log cannot answer it: streamable-HTTP puts the JSON-RPC method in the
request body, so `initialize`, `tools/list` and every `tools/call` are the same
`POST /mcp` line, and a client that connects, lists tools and asks nothing costs three or
four of them. Over stdio there is no log at all.

The question is not only operational. mind1 registers fourteen tools and spends context
budget in every agent session that loads it, so "which tools does my agent actually call,
and which have never been called once" is worth answering for one person on one laptop too.

Three properties make this safe to ship in a tool people run against their own code:

  It is off by default, read once at startup. When off, nothing here is wired in at all:
  the tool wrapper is never applied, the middleware is never added, no file is created.
  Not a disabled branch paid for on every call.

  It never transmits anything. There is no endpoint it reports to and there will not be
  one. The data is a SQLite file next to the index, and that is the whole of it.

  It records names, not content. Tool names, argument KEYS, durations, outcomes. Argument
  values carry service and repository names, so they are not written.

A failure here must never affect serving. Every entry point swallows its errors, logs
once, and leaves the recorder inert: an index that stops answering because its usage log
filled a disk would be a bad trade for a number nobody is paged on.
"""
from __future__ import annotations

import atexit
import contextvars
import functools
import inspect
import logging
import os
import queue
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path

log = logging.getLogger(__name__)

#: The env var that turns this on. Off unless set to one of these.
FLAG = "MIND1_USAGE"
_TRUE = frozenset(("1", "true", "yes", "on"))
_FALSE = frozenset(("", "0", "false", "no", "off"))

#: Days of history kept. Swept hourly by the writer thread.
DEFAULT_RETAIN_DAYS = 90

#: How many rows may wait to be written before new ones are dropped.
#:
#: Bounded on purpose. The alternative to dropping a row under load is making the request
#: path wait on the writer, and a usage log is never worth a slower answer. Drops are
#: counted and reported, so a deployment that hits this can see that it did.
QUEUE_MAX = 10_000

#: How often expired rows are swept, and how long the writer waits for more work before
#: committing what it has.
_SWEEP_INTERVAL_SECONDS = 3600
_BATCH_SECONDS = 0.5
_BATCH_ROWS = 256

#: The MCP session the current work belongs to: a one-key dict, or None outside a request.
#:
#: A context variable for the same reason `routing.current_alias` is one: the alternative
#: is threading a parameter through every tool signature, and `anyio.to_thread.run_sync`
#: copies the context into the worker thread a tool body runs on.
#:
#: It holds a MUTABLE box rather than the id itself, which is the part worth understanding.
#: The streamable-HTTP transport starts one task per session, and it starts it while
#: handling that session's `initialize` request. A task inherits a COPY of the context as
#: it stands when it is spawned, and every later tool call on that session runs in it. So
#: the value a tool reads is whatever was set during `initialize` and nothing later can
#: replace it.
#:
#: At that moment the session has no id yet: the transport assigns one and returns it on
#: the response. Storing a string therefore pinned every call to the empty value the
#: initialize request started with. A box is shared by reference instead, so filling it in
#: when the response goes out is visible to the session task that already holds it.
current_session: contextvars.ContextVar = contextvars.ContextVar("mind1_session",
                                                                 default=None)


def session_id() -> str:
    """The current session id, or empty outside one."""
    box = current_session.get()
    return (box or {}).get("id", "") if isinstance(box, dict) else ""


def new_session(session: str = "") -> dict:
    """A box for `current_session`, to be filled in later if the id is not known yet."""
    return {"id": session}

_SCHEMA = """
create table if not exists events (
    ts       integer not null,   -- unix seconds, UTC
    kind     text    not null,   -- 'session' | 'call'
    session  text,               -- MCP session id, or one synthesised for stdio
    tool     text,               -- kind='call'
    ok       integer,            -- kind='call': 1 unless the body raised
    ms       integer,            -- kind='call': wall clock, including the thread offload
    arg_keys text,               -- kind='call': argument NAMES, defaults included, no values
    client   text,               -- kind='session': User-Agent, as given
    label    text                -- always null today; see the note below
);
create index if not exists events_ts on events (ts);
create index if not exists events_kind_ts on events (kind, ts);
"""
# `label` is written by nothing. It is here because the server authenticates with one
# shared token and so has no idea who is calling, and behind a load balancer or a VPN the
# client address is not a user either. Whenever identity does arrive, it is a write-path
# change rather than a migration against months of rows.


def _positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise SystemExit(f"mind1: ${name} must be a positive whole number, got {raw!r}.")
    return value


def enabled() -> bool:
    """Whether usage recording is switched on. Read once at startup, never per request."""
    raw = os.environ.get(FLAG, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise SystemExit(
        f"mind1: ${FLAG} must be one of {'/'.join(sorted(_TRUE))} or "
        f"{'/'.join(sorted(x for x in _FALSE if x))}, got {raw!r}.")


def usage_db_path(db_path: str) -> str:
    """Where usage goes for a given index. Empty when there is nowhere sensible to put it.

    A sibling of the index rather than a fixed location under $MIND1_HOME, so that pointing
    `--db` somewhere else takes the usage file with it instead of orphaning it in a
    directory that command is not using.

    It is deliberately NOT inside the index. The refresh job builds a new database and
    renames it over the live one, which replaces the inode, so anything written into the
    index is destroyed on every reindex.
    """
    override = os.environ.get("MIND1_USAGE_DB", "").strip()
    if override:
        return str(Path(override).expanduser())
    if not db_path or db_path == ":memory:":
        return ""
    p = Path(db_path).expanduser()
    return str(p.with_name(f"{p.stem}.usage.db"))


class Recorder:
    """Collects events on the request path and writes them from one background thread.

    Writing inline would put a synchronous SQLite commit inside an async handler, which
    blocks the event loop for every other client. That is invisible at low volume and
    painful at the volume that would make you want this data in the first place.
    """

    def __init__(self, path: str, retain_days: int = 0):
        self.path = path
        self.retain_days = retain_days or _positive_int_env(
            "MIND1_USAGE_RETAIN_DAYS", DEFAULT_RETAIN_DAYS)
        self._q: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        self._thread: threading.Thread | None = None
        self._live = False
        self._dropped = 0
        self._warned = False
        # Session ids already written, so a session costs one row rather than one per
        # request. Bounded: a long-lived server would otherwise hold every id it ever saw.
        self._seen: OrderedDict = OrderedDict()

    # -- lifecycle ------------------------------------------------------------------

    def start(self) -> Recorder:
        """Open the database and start the writer. Never raises: a recorder that cannot
        open its file stays inert and the server does not notice."""
        if not self.path:
            return self
        try:
            # A directory the caller named but has not created is the ordinary case for
            # $MIND1_USAGE_DB, and left to SQLite it surfaces as "unable to open database
            # file", which reads like a permission problem. Failure here is not fatal: a
            # sandboxed deployment cannot create it either, and the warning below says so.
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        try:
            conn = sqlite3.connect(self.path)
            conn.executescript(_SCHEMA)
            conn.close()
        except (sqlite3.Error, OSError) as exc:
            # Name the directory, not just the file. The usual cause is that the process
            # cannot write there at all, and SQLite needs the directory rather than the
            # file: it creates -wal and -shm alongside.
            log.warning("usage recording disabled: cannot open %s (%s). Check that the "
                        "server can write to %s.", self.path, exc, Path(self.path).parent)
            return self
        self._live = True
        self._thread = threading.Thread(target=self._run, name="usage-writer", daemon=True)
        self._thread.start()
        atexit.register(self.close)
        log.info("recording usage to %s (retaining %d days)", self.path, self.retain_days)
        return self

    def close(self, timeout: float = 2.0) -> None:
        """Flush what is queued and stop. Safe to call twice; runs at exit."""
        if not self._live:
            return
        self._live = False
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None:
            self._thread.join(timeout)
        if self._dropped:
            log.warning("usage: dropped %d events because the write queue was full",
                        self._dropped)

    # -- recording ------------------------------------------------------------------

    def session(self, session_id: str, client: str = "") -> None:
        """Note a session, the first time this process sees its id."""
        if not self._live or not session_id:
            return
        if session_id in self._seen:
            return
        self._seen[session_id] = True
        while len(self._seen) > QUEUE_MAX:
            self._seen.popitem(last=False)
        self._put((int(time.time()), "session", session_id, None, None, None, None,
                   client[:200] or None, None))

    def call(self, tool: str, ok: bool, ms: float, arg_keys: str = "") -> None:
        """Note one tool call: which tool, whether it returned, and how long it took."""
        if not self._live:
            return
        self._put((int(time.time()), "call", session_id() or None, tool,
                   1 if ok else 0, int(ms), arg_keys or None, None, None))

    def _put(self, row: tuple) -> None:
        try:
            self._q.put_nowait(row)
        except queue.Full:
            self._dropped += 1

    # -- the writer -----------------------------------------------------------------

    def _run(self) -> None:
        conn = None
        next_sweep = time.monotonic() + _SWEEP_INTERVAL_SECONDS
        try:
            conn = sqlite3.connect(self.path)
            conn.execute("pragma journal_mode=wal")
            while True:
                batch, stop = self._drain()
                if batch:
                    self._write(conn, batch)
                if time.monotonic() >= next_sweep:
                    self._sweep(conn)
                    next_sweep = time.monotonic() + _SWEEP_INTERVAL_SECONDS
                if stop:
                    return
        except BaseException:  # noqa: BLE001 - the writer dying must not take the server
            log.exception("usage writer stopped; recording is off for this process")
            self._live = False
        finally:
            if conn is not None:
                conn.close()

    def _drain(self) -> tuple[list, bool]:
        """Up to a batch of rows, and whether a stop sentinel arrived."""
        batch: list = []
        try:
            first = self._q.get(timeout=_BATCH_SECONDS)
        except queue.Empty:
            return batch, False
        if first is None:
            return batch, True
        batch.append(first)
        while len(batch) < _BATCH_ROWS:
            try:
                row = self._q.get_nowait()
            except queue.Empty:
                break
            if row is None:
                return batch, True
            batch.append(row)
        return batch, False

    def _write(self, conn, batch: list) -> None:
        try:
            conn.executemany(
                "insert into events (ts, kind, session, tool, ok, ms, arg_keys, client, "
                "label) values (?,?,?,?,?,?,?,?,?)", batch)
            conn.commit()
        except sqlite3.Error:
            if not self._warned:
                self._warned = True
                log.exception("usage: a write failed; serving is unaffected")

    def _sweep(self, conn) -> None:
        cutoff = int(time.time()) - self.retain_days * 86400
        try:
            conn.execute("delete from events where ts < ?", (cutoff,))
            conn.commit()
        except sqlite3.Error:
            log.exception("usage: retention sweep failed")


def open_recorder(db_path: str) -> Recorder | None:
    """A started recorder when the flag is on and there is somewhere to write, else None.

    Returning None rather than an inert object is the point: callers wire in the tool
    wrapper and the middleware only when this is not None, so a server with recording off
    carries none of it.
    """
    if not enabled():
        return None
    path = usage_db_path(db_path)
    if not path:
        log.warning("%s is set but the index is in memory; nothing to record to", FLAG)
        return None
    recorder = Recorder(path).start()
    return recorder if recorder._live else None


# -- instrumenting the tools --------------------------------------------------------

def timed(fn, recorder: Recorder):
    """`fn` with its name, duration and outcome recorded.

    Applied at registration, before FastMCP sees the function, so it covers every tool
    without any tool module knowing about it. `functools.wraps` carries the signature,
    annotations and docstring across, which is what FastMCP reads to build the tool's
    schema, and `inspect.signature` follows `__wrapped__` to the real parameters.

    The alternative was a middleware that parses the JSON-RPC body for the method name.
    That means consuming the request's receive channel and replaying it for a streaming
    transport, which is the one place in this server where a subtle mistake hangs a
    request rather than failing it. Wrapping the function instead measures the thing we
    actually care about and touches no transport.
    """
    name = getattr(fn, "__name__", "?")

    def done(started: float, ok: bool, kwargs: dict) -> None:
        # Keys, never values: an argument here is a service or repository name. These
        # are the names the body was called with, so a default the caller never sent
        # is present too; the question they answer is which parameters a tool uses at
        # all, not which of them a client bothered to type.
        recorder.call(name, ok, (time.perf_counter() - started) * 1000,
                      ",".join(sorted(kwargs)))

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def run_async(*args, **kwargs):
            started, ok = time.perf_counter(), True
            try:
                return await fn(*args, **kwargs)
            except BaseException:
                ok = False
                raise
            finally:
                done(started, ok, kwargs)
        return run_async

    @functools.wraps(fn)
    def run(*args, **kwargs):
        started, ok = time.perf_counter(), True
        try:
            return fn(*args, **kwargs)
        except BaseException:
            ok = False
            raise
        finally:
            done(started, ok, kwargs)
    return run


class RecordingServer:
    """A stand-in for the FastMCP server that times every tool registered through it.

    One place instead of a decorator in each tool module: a tool that forgets to opt in
    would be a tool that silently reports zero use, which is worse than no data at all.
    Everything other than `tool()` passes straight through.
    """

    def __init__(self, mcp, recorder: Recorder):
        self._mcp = mcp
        self._recorder = recorder

    def __getattr__(self, name):
        return getattr(self._mcp, name)

    def tool(self, *args, **kwargs):
        register = self._mcp.tool(*args, **kwargs)
        return lambda fn: register(timed(fn, self._recorder))
