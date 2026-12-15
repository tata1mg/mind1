"""SQLite store — the zero-infra default (a single file, or ':memory:').

Implements all three abstractions over one connection. No vector column: the deterministic
core doesn't need embeddings, so the default store stays dependency-free (stdlib sqlite3).
Semantic search is a separate, opt-in backend added later.
"""
from __future__ import annotations

import json
import math
import sqlite3
import struct
import threading
from typing import Optional

from .base import ContextStore, KnowledgeStore, RelationshipStore, SemanticStore
from .models import STUB_SOURCE, KnowledgeObject, Relationship, make_stub_object

# numpy is optional and only the semantic tier benefits. It is resolved on first use, not at
# import, because this module is imported by every `mind1` command and numpy is slow to load;
# `mind1 pin` in particular must work on an install that has none of the extras. None means
# "known absent" and is also what the fallback test sets.
_UNRESOLVED = object()
_np = _UNRESOLVED


def _numpy():
    global _np
    if _np is _UNRESOLVED:
        try:
            import numpy
            _np = numpy
        except ImportError:             # pragma: no cover - exercised by the fallback test
            _np = None
    return _np


_SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge_objects (
    id                  TEXT PRIMARY KEY,
    object_type         TEXT NOT NULL,
    name                TEXT NOT NULL,
    summary             TEXT,
    version             TEXT NOT NULL DEFAULT 'unknown',
    source              TEXT NOT NULL,
    generation_strategy TEXT NOT NULL,
    semantic_indexed    INTEGER NOT NULL DEFAULT 0,
    last_generated_at   TEXT,
    payload             TEXT NOT NULL DEFAULT '{}',
    updated_at          TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ko_type ON knowledge_objects(object_type);
-- Symbol lookup by name. Without it, finding a symbol meant reading all of them: half a
-- million rows on a real fleet, and the same work again to prove a name does not exist.
CREATE INDEX IF NOT EXISTS idx_ko_type_name ON knowledge_objects(object_type, name);

CREATE TABLE IF NOT EXISTS relationships (
    from_id      TEXT NOT NULL REFERENCES knowledge_objects(id) ON DELETE CASCADE,
    relationship TEXT NOT NULL,
    to_id        TEXT NOT NULL REFERENCES knowledge_objects(id) ON DELETE CASCADE,
    source       TEXT NOT NULL,
    metadata     TEXT NOT NULL DEFAULT '{}',
    updated_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (from_id, relationship, to_id, source)
);
CREATE INDEX IF NOT EXISTS idx_rel_from ON relationships(from_id, relationship);
CREATE INDEX IF NOT EXISTS idx_rel_to   ON relationships(to_id, relationship);

-- Optional enrichment layer (LLM summary + embedding). No FK to knowledge_objects on
-- purpose, so it survives a full-snapshot re-index; gating is by content_hash.
CREATE TABLE IF NOT EXISTS enrichments (
    object_id    TEXT NOT NULL,
    object_type  TEXT NOT NULL,
    model        TEXT NOT NULL,
    dim          INTEGER NOT NULL,
    summary      TEXT,
    content_hash TEXT NOT NULL,
    embed_hash   TEXT NOT NULL DEFAULT '',
    vector       BLOB NOT NULL,
    updated_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (object_id, model)
);
CREATE INDEX IF NOT EXISTS idx_enrich_type ON enrichments(object_type, model);

-- Facts about the index as a whole: which build it is and what it was built from. A plain
-- key/value table so a later release can add a fact without a schema change. IF NOT EXISTS
-- means a writable open upgrades an index built before this table existed.
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

#: Layout version of the tables above, recorded in meta so a future server can tell whether
#: it understands a file it is handed. Bump it when a change would break an older reader.
SCHEMA_VERSION = 1


def _pack(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack(blob: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return dot / (na * nb)

_COLS = ("id, object_type, name, summary, version, source, generation_strategy, "
         "semantic_indexed, last_generated_at, payload")


def _row_to_object(row) -> KnowledgeObject:
    (id_, otype, name, summary, version, source, strategy, sem, ts, payload) = row
    object_id = id_.split(":", 1)[1] if ":" in id_ else id_
    return KnowledgeObject(
        object_type=otype, object_id=object_id, name=name, summary=summary, version=version,
        source=source, generation_strategy=strategy, last_generated_at=ts,
        embed_text=None, payload=json.loads(payload) if payload else {},
    )


class SqliteStore(ContextStore, KnowledgeStore, RelationshipStore, SemanticStore):
    """One store, all roles. Use path=':memory:' for tests, a file for real use."""

    def __init__(self, path: str = ":memory:", read_only: bool = False):
        """`read_only` opens the file through a SQLite URI with mode=ro, so the connection
        cannot write and never creates the file. A shared server should use it: the index
        is built elsewhere and swapped in, and a served store that cannot be written is one
        less thing to reason about when a tool misbehaves."""
        if path != ":memory:":
            # sqlite3 creates the file but not its parent dir; expand ~ and mkdir so
            # `--db ~/mind1/fleet.db` just works.
            from pathlib import Path
            p = Path(path).expanduser()
            if read_only and not p.exists():
                raise FileNotFoundError(f"no index at {p}")
            if not read_only:
                p.parent.mkdir(parents=True, exist_ok=True)
            path = str(p)
        elif read_only:
            raise ValueError("read_only is meaningless for an in-memory store")

        self._path = None if path == ":memory:" else path
        self._sig = None
        self._vec_cache: dict = {}
        self._vec_locks: dict = {}
        self._vec_locks_guard = threading.Lock()
        self._info: Optional[dict] = None
        self._local = threading.local()
        self._generation = 0
        self._write_conn = None
        if read_only:
            import os
            st = os.stat(path)
            self._sig = (st.st_ino, st.st_size, st.st_mtime_ns)
            self.read_only = True
            self._conn.execute("SELECT 1 FROM knowledge_objects LIMIT 1").fetchone()
            return
        self.read_only = False
        self._write_conn = sqlite3.connect(path)
        self._write_conn.execute("PRAGMA foreign_keys = ON;")
        self._write_conn.executescript(_SCHEMA)
        # `CREATE TABLE IF NOT EXISTS` leaves an index built by an earlier version alone,
        # so a column added to the schema never reaches one. Adding it here keeps an
        # existing index readable instead of requiring a rebuild; the default is empty,
        # which reads as "embedded by an unknown configuration" and re-embeds once.
        cols = {r[1] for r in self._write_conn.execute("PRAGMA table_info(enrichments);")}
        if "embed_hash" not in cols:
            self._write_conn.execute(
                "ALTER TABLE enrichments ADD COLUMN embed_hash TEXT NOT NULL DEFAULT '';")
        self._write_conn.commit()

    @property
    def _conn(self) -> sqlite3.Connection:
        """The connection for this thread.

        A sqlite3 connection belongs to the thread that made it, so a server answering
        requests on a worker pool needs one per thread. They are only handed out for a
        read-only store, where SQLite allows any number of concurrent readers and there is
        no write to order; a writable store keeps its single connection, because a
        transaction spanning threads is not something this store promises.

        `_generation` is bumped when the index file is swapped, which retires every
        thread's connection without having to reach into other threads.
        """
        if not self.read_only:
            return self._write_conn
        local = self._local
        if getattr(local, "generation", None) != self._generation:
            local.conn = sqlite3.connect(f"file:{self._path}?mode=ro", uri=True,
                                         check_same_thread=False)
            local.generation = self._generation
        return local.conn

    def reload_if_changed(self) -> bool:
        """Reopen the connection if the file on disk is no longer the one we opened.

        A served index is refreshed by building a new file and renaming it into place. The
        rename leaves this connection holding a descriptor to the now-unlinked old inode,
        so without this the server would keep answering from the previous index forever
        and nothing would look wrong. Comparing the inode catches exactly that, and a size
        or mtime change catches a file rewritten in place.

        Returns True if it reopened. A failed reopen keeps the current connection: a
        momentarily unreadable file should not take the server down.
        """
        if self._path is None:  # in-memory
            return False
        import os
        try:
            st = os.stat(self._path)
        except OSError:
            return False
        sig = (st.st_ino, st.st_size, st.st_mtime_ns)
        if sig == self._sig:
            return False
        try:
            probe = sqlite3.connect(f"file:{self._path}?mode=ro", uri=True)
            probe.execute("SELECT 1 FROM knowledge_objects LIMIT 1").fetchone()
            probe.close()
        except sqlite3.Error:
            return False
        self._sig = sig
        self._generation += 1         # every thread reopens on its next read
        self._info = None             # counts belong to the file that is gone
        self._vec_cache.clear()       # a swapped-in index has different vectors
        return True

    def index_info(self) -> dict:
        """When this index was last written and how much is in it.

        A shared server answers questions about code that has moved on since indexing, so
        the age of the index is part of every answer's trustworthiness. Cheap enough to
        expose on an unauthenticated health check.
        """
        if self._info is not None:
            return dict(self._info)
        cur = self._conn.execute(
            "SELECT object_type, COUNT(*) FROM knowledge_objects GROUP BY object_type")
        counts = {t: n for t, n in cur.fetchall()}
        built = self._conn.execute(
            "SELECT MAX(updated_at) FROM knowledge_objects").fetchone()[0]
        edges = self._conn.execute("SELECT COUNT(*) FROM relationships").fetchone()[0]
        meta = self.meta()
        info = {"indexed_at": built, "services": counts.get("service", 0),
                "libraries": counts.get("library", 0),
                "interfaces": counts.get("interface", 0),
                # "code_symbol", the name the call-graph loader writes. Looking up
                # "symbol" quietly reported 0 on an index holding half a million of them,
                # on the one tool whose job is telling you whether to trust the rest.
                "symbols": counts.get("code_symbol", 0), "relationships": edges,
                # None on an index built before the meta table, which a read-only server
                # must still be able to open and describe.
                "build_id": meta.get("build_id"), "built_at": meta.get("built_at"),
                "schema_version": (int(meta["schema_version"])
                                   if meta.get("schema_version", "").isdigit() else None),
                "mind1_version": meta.get("mind1_version")}
        # Three full scans over half a million rows, for the tool clients are told to call
        # first to decide whether to trust the others. On a served index the answer cannot
        # change until the file is swapped, and `reload_if_changed` clears this when it is.
        if self.read_only:
            self._info = info
        return dict(info)

    # --- build metadata ------------------------------------------------------
    def get_meta(self, key: str) -> Optional[str]:
        return self.meta().get(key)

    def set_meta(self, key: str, value: str) -> None:
        """Writable stores only. The caller commits, like every other write here."""
        self._conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def meta(self) -> dict:
        """Every meta row. Empty when the table is missing: a read-only store may be opened
        on an index built before meta existed, and that must degrade to "unknown build"
        rather than an error."""
        try:
            return dict(self._conn.execute("SELECT key, value FROM meta").fetchall())
        except sqlite3.OperationalError:
            return {}

    def repo_shas(self) -> dict:
        """Repository directory name -> git commit the index was built from."""
        try:
            return json.loads(self.meta().get("repo_shas") or "{}")
        except ValueError:
            return {}

    def stamp_build(self, repo_shas: dict) -> None:
        """Record which build this index is and merge in the commits it was built from.

        The id is second-granular, a deliberate step past the minute-level example in the
        issue: two builds inside one minute (a scripted re-index, a test) must stay
        distinguishable, or a pin could name the wrong one.

        SHAs are merged into the stored map rather than replacing it, because `mind1 index
        <one repo>` knows about one repository and must not erase the others. A repo that
        now has no SHA (no longer a git checkout) loses its own entry, and only its own.
        """
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        try:
            from importlib.metadata import version
            fl_version = version("mind1")
        except Exception:  # noqa: BLE001 - running from a source tree without metadata
            fl_version = "unknown"
        shas = self.repo_shas()
        for name, sha in repo_shas.items():
            if sha:
                shas[name] = sha
            else:
                shas.pop(name, None)
        self.set_meta("build_id", now.strftime("%Y%m%dT%H%M%SZ"))
        self.set_meta("built_at", now.isoformat(timespec="seconds"))
        self.set_meta("schema_version", str(SCHEMA_VERSION))
        self.set_meta("mind1_version", fl_version)
        self.set_meta("repo_shas", json.dumps(shas, sort_keys=True))

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # --- ContextStore ------------------------------------------------------
    def upsert_object(self, obj: KnowledgeObject) -> None:
        self._conn.execute(
            f"INSERT INTO knowledge_objects ({_COLS}, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?, datetime('now')) "
            "ON CONFLICT(id) DO UPDATE SET object_type=excluded.object_type, "
            "name=excluded.name, summary=excluded.summary, version=excluded.version, "
            "source=excluded.source, generation_strategy=excluded.generation_strategy, "
            "semantic_indexed=excluded.semantic_indexed, "
            "last_generated_at=excluded.last_generated_at, payload=excluded.payload, "
            "updated_at=datetime('now');",
            (obj.id, obj.object_type, obj.name, obj.summary, obj.version, obj.source,
             obj.generation_strategy, int(obj.semantic_indexed), obj.last_generated_at,
             json.dumps(obj.payload)),
        )

    def service_summaries(self) -> list:
        """(id, name, interface_count, symbol_count, codebase) for every service.

        The counts live in each row's JSON payload. Reading them through `list_objects`
        meant building an object and parsing a payload per service in Python; letting
        SQLite pull the fields it needs does the same work in C and returns columns
        instead of a document.
        """
        return self._conn.execute(
            "SELECT id, name, "
            "       COALESCE(json_extract(payload, '$.interface_count'), 0), "
            "       COALESCE(json_extract(payload, '$.symbol_count'), 0), "
            "       json_extract(payload, '$.codebase') "
            "FROM knowledge_objects WHERE object_type = 'service' ORDER BY id;"
        ).fetchall()

    def delete_objects_by_id_prefix(self, prefix: str) -> int:
        # substr() comparison avoids LIKE/GLOB wildcard semantics (ids contain '_', ':').
        cur = self._conn.execute(
            "DELETE FROM knowledge_objects WHERE substr(id, 1, ?) = ?;",
            (len(prefix), prefix),
        )
        return cur.rowcount

    def delete_scope(self, exact: list[str], prefixes: list[str]) -> dict:
        """Delete objects by exact id and by id prefix, with their enrichments.

        Not on ContextStore: producers clear one scope before re-inserting it, which
        `delete_objects_by_id_prefix` already covers. This is the maintenance operation
        behind `mind1 forget`, and it has to reach the enrichment table, which has no foreign
        key and so cascades nothing. Edges do cascade, from both ends.

        Exact ids are not expressible as prefixes. `service:cart` as a prefix would also
        match `service:cart-worker`, which is a different service.
        """
        objects = enrichments = 0
        for object_id in exact:
            enrichments += self._conn.execute(
                "DELETE FROM enrichments WHERE object_id = ?;", (object_id,)).rowcount
            objects += self._conn.execute(
                "DELETE FROM knowledge_objects WHERE id = ?;", (object_id,)).rowcount
        for prefix in prefixes:
            n = len(prefix)
            enrichments += self._conn.execute(
                "DELETE FROM enrichments WHERE substr(object_id, 1, ?) = ?;",
                (n, prefix)).rowcount
            objects += self.delete_objects_by_id_prefix(prefix)
        return {"objects": objects, "enrichments": enrichments}

    # --- KnowledgeStore ----------------------------------------------------
    def get(self, object_id: str) -> Optional[KnowledgeObject]:
        row = self._conn.execute(
            f"SELECT {_COLS} FROM knowledge_objects WHERE id = ?;", (object_id,)
        ).fetchone()
        return _row_to_object(row) if row else None

    def get_many(self, object_ids: list[str]) -> list[KnowledgeObject]:
        if not object_ids:
            return []
        marks = ",".join("?" * len(object_ids))
        rows = self._conn.execute(
            f"SELECT {_COLS} FROM knowledge_objects WHERE id IN ({marks});", object_ids
        ).fetchall()
        found = {r[0]: _row_to_object(r) for r in rows}
        return [found[i] for i in object_ids if i in found]

    def find_ids(self, substring: str, object_type: str, limit: int = 20) -> list[str]:
        """Symbols matching `substring`, best match first.

        Three steps, narrowest first, stopping as soon as there are enough. Exact and prefix
        matches use the name index and are effectively free; the substring scan is the
        fallback and only runs when the first two did not fill the limit.

        The previous single query read every symbol, applied `lower()` to each id, and then
        sorted every match before taking twenty. On half a million symbols that was 336ms,
        of which 335 was the sort: `ORDER BY` before `LIMIT` denies SQLite the early exit
        that makes a scan tolerable.
        """
        if not substring:
            return []
        q = substring.strip()
        if not q:
            return []
        limit = int(limit)
        out: list[str] = []
        seen: set = set()

        def take(sql: str, args: tuple) -> None:
            if len(out) >= limit:
                return
            for (oid,) in self._conn.execute(sql, args).fetchall():
                if oid not in seen:
                    seen.add(oid)
                    out.append(oid)

        take("SELECT id FROM knowledge_objects WHERE object_type = ? AND name = ? "
             "ORDER BY id LIMIT ?;", (object_type, q, limit))
        take("SELECT id FROM knowledge_objects WHERE object_type = ? AND name >= ? "
             "AND name < ? ORDER BY name, id LIMIT ?;",
             (object_type, q, q + "\uffff", limit))
        # No ORDER BY: the sort is what made this unusable, and the rows are ordered below.
        remaining = limit - len(out)
        if remaining > 0:
            rows = self._conn.execute(
                "SELECT id FROM knowledge_objects WHERE object_type = ? "
                "AND instr(lower(id), lower(?)) > 0 LIMIT ?;",
                (object_type, q, remaining + len(seen))).fetchall()
            for oid in sorted(r[0] for r in rows):
                if oid not in seen and len(out) < limit:
                    seen.add(oid)
                    out.append(oid)
        return out[:limit]

    def list_objects_under(self, prefix: str, include_stubs: bool = False) -> list:
        """Objects whose id starts with `prefix`, as a range scan on the primary key.

        Ids are `<type>:<slug>:<rest>`, so one service's interfaces are a contiguous run.
        Filtering a full `list_objects` in Python instead meant loading and JSON-parsing
        every interface in the fleet to find one service's: 111ms to return a single row,
        and once per service in the enrichment loop.
        """
        sql = f"SELECT {_COLS} FROM knowledge_objects WHERE id >= ? AND id < ?"
        params: list = [prefix, prefix + "\uffff"]
        if not include_stubs:
            sql += " AND source <> ?"
            params.append(STUB_SOURCE)
        return [_row_to_object(r) for r in
                self._conn.execute(sql + " ORDER BY id", params).fetchall()]

    def list_objects(self, object_type: str, include_stubs: bool = False,
                     limit: Optional[int] = None, offset: int = 0) -> list[KnowledgeObject]:
        sql = f"SELECT {_COLS} FROM knowledge_objects WHERE object_type = ?"
        params: list = [object_type]
        if not include_stubs:
            sql += " AND source <> ?"
            params.append(STUB_SOURCE)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params += [int(limit), int(offset)]
        return [_row_to_object(r) for r in self._conn.execute(sql, params).fetchall()]

    # --- RelationshipStore -------------------------------------------------
    def edges_of(self, object_id: str, direction: str = "both") -> list[Relationship]:
        if direction == "out":
            where, params = "from_id = ?", (object_id,)
        elif direction == "in":
            where, params = "to_id = ?", (object_id,)
        else:
            where, params = "from_id = ? OR to_id = ?", (object_id, object_id)
        return self._edges(where, params)

    def edges_batch(self, ids: list[str], relationship: Optional[str] = None,
                    direction: str = "out") -> list[Relationship]:
        if not ids:
            return []
        col = "to_id" if direction == "in" else "from_id"
        marks = ",".join("?" * len(ids))
        where = f"{col} IN ({marks})"
        params = list(ids)
        if relationship is not None:
            where += " AND relationship = ?"
            params.append(relationship)
        return self._edges(where, params)

    def _edges(self, where: str, params) -> list[Relationship]:
        rows = self._conn.execute(
            f"SELECT from_id, relationship, to_id, source, metadata "
            f"FROM relationships WHERE {where};", params
        ).fetchall()
        return [Relationship(f, rel, t, src, json.loads(m) if m else {})
                for f, rel, t, src, m in rows]

    def known_ids(self, ids: list[str]) -> set[str]:
        if not ids:
            return set()
        marks = ",".join("?" * len(ids))
        rows = self._conn.execute(
            f"SELECT id FROM knowledge_objects WHERE id IN ({marks});", ids
        ).fetchall()
        return {r[0] for r in rows}

    def ensure_stubs(self, ids: list[str]) -> set[str]:
        for gid in ids:
            obj = make_stub_object(gid)
            self._conn.execute(
                f"INSERT OR IGNORE INTO knowledge_objects ({_COLS}, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?, datetime('now'));",
                (obj.id, obj.object_type, obj.name, obj.summary, obj.version, obj.source,
                 obj.generation_strategy, 0, obj.last_generated_at, json.dumps(obj.payload)),
            )
        return set(ids)

    # --- SemanticStore -----------------------------------------------------
    def upsert_enrichment(self, object_id, object_type, model, dim, summary,
                          content_hash, vector, embed_hash: str = "") -> None:
        self._conn.execute(
            "INSERT INTO enrichments (object_id, object_type, model, dim, summary, "
            "content_hash, embed_hash, vector, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?, datetime('now')) "
            "ON CONFLICT(object_id, model) DO UPDATE SET object_type=excluded.object_type, "
            "dim=excluded.dim, summary=excluded.summary, content_hash=excluded.content_hash, "
            "embed_hash=excluded.embed_hash, "
            "vector=excluded.vector, updated_at=datetime('now');",
            (object_id, object_type, model, int(dim), summary, content_hash, embed_hash,
             _pack(vector)),
        )
        self._vec_cache.pop((object_type, model), None)

    def enrichment_hashes(self, object_type: str, model: str) -> dict[str, str]:
        rows = self._conn.execute(
            "SELECT object_id, content_hash FROM enrichments WHERE object_type=? AND model=?;",
            (object_type, model)).fetchall()
        return {r[0]: r[1] for r in rows}

    def enrichment_embed_hashes(self, object_type: str, model: str) -> dict[str, str]:
        rows = self._conn.execute(
            "SELECT object_id, embed_hash FROM enrichments WHERE object_type=? AND model=?;",
            (object_type, model)).fetchall()
        return {r[0]: r[1] for r in rows}

    def enrichment_count(self, object_type: str, model: str) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM enrichments WHERE object_type=? AND model=?;",
            (object_type, model)).fetchone()[0]

    def _vector_block(self, object_type: str, model: str):
        """Every stored vector for this type and model, held in memory.

        Read once rather than per query. Reading them back out of SQLite and unpacking each
        into a Python list allocated roughly fourteen million float objects on a real fleet,
        every single search, which cost more than the arithmetic did.
        """
        key = (object_type, model)
        hit = self._vec_cache.get(key)
        if hit is not None:
            return hit
        # One build per key at a time. A block is the whole fleet's vectors, so a cold cache
        # hit by many tool threads at once would otherwise build it that many times over,
        # each copy resident together, and the pool is wide enough for that to matter.
        with self._vec_locks_guard:
            lock = self._vec_locks.setdefault(key, threading.Lock())
        with lock:
            hit = self._vec_cache.get(key)
            if hit is not None:
                return hit
            gen = self._generation
            block = self._build_vector_block(object_type, model)
            # A reload while this was reading clears the cache for a reason: these vectors
            # came from the file that was swapped out. Hand them to this caller, not the next.
            if self._generation == gen:
                self._vec_cache[key] = block
            return block

    def _build_vector_block(self, object_type: str, model: str):
        rows = self._conn.execute(
            "SELECT object_id, vector FROM enrichments WHERE object_type=? AND model=? "
            "ORDER BY object_id;", (object_type, model)).fetchall()
        ids = [r[0] for r in rows]
        np = _numpy()
        if np is not None and rows:
            dim = len(rows[0][1]) // 4
            mat = np.frombuffer(b"".join(r[1] for r in rows),
                                 dtype="<f4").reshape(len(rows), dim)
            # Unit rows, so a query only needs its own norm and the comparison is one
            # matrix-vector product.
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            return (ids, mat / np.where(norms == 0, 1.0, norms))
        return (ids, [_unpack(r[1]) for r in rows])

    def search(self, vector, object_type, model, limit=5) -> list[tuple[str, float]]:
        ids, mat = self._vector_block(object_type, model)
        if not ids:
            return []
        limit = max(1, min(int(limit), len(ids)))
        np = _numpy()
        if np is None:
            scored = [(oid, _cosine(vector, v)) for oid, v in zip(ids, mat)]
            scored.sort(key=lambda t: (-t[1], t[0]))
            return scored[:limit]
        q = np.asarray(vector, dtype="<f4")
        qn = float(np.linalg.norm(q)) or 1.0
        scores = (mat @ q) / qn
        # Only the top `limit` need ordering; partition avoids sorting the whole fleet.
        top = np.argpartition(-scores, limit - 1)[:limit]
        top = top[np.argsort(-scores[top], kind="stable")]
        return [(ids[i], float(scores[i])) for i in top]

    def summary_of(self, object_id: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT summary FROM enrichments WHERE object_id=? LIMIT 1;", (object_id,)).fetchone()
        return row[0] if row else None

    # --- RelationshipStore -------------------------------------------------
    def replace_edges(self, source: str, from_scope: list[str],
                      edges: list[Relationship]) -> None:
        if from_scope:
            marks = ",".join("?" * len(from_scope))
            self._conn.execute(
                f"DELETE FROM relationships WHERE source = ? AND from_id IN ({marks});",
                [source, *from_scope],
            )
        for e in edges:
            self._conn.execute(
                "INSERT INTO relationships (from_id, relationship, to_id, source, metadata, "
                "updated_at) VALUES (?,?,?,?,?, datetime('now')) "
                "ON CONFLICT(from_id, relationship, to_id, source) "
                "DO UPDATE SET metadata=excluded.metadata, updated_at=datetime('now');",
                (e.from_id, e.relationship, e.to_id, e.source, json.dumps(e.metadata)),
            )
