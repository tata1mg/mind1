"""Indexing orchestration — build a repo's call graph and load it into a store.

Shared by `mind1 index` (one repo) and `mind1 index-all` (a directory of service repos → one DB).
Deterministic, no LLM. Multi-repo is resilient: one repo failing never aborts the sweep.
"""
from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from .adapters import registry as iface_registry
from .adapters.deps import declared_dependencies
from .adapters.hosts import config_hosts, service_identity
from .adapters.languages import observed_languages
from .adapters.outbound import discover_outbound as _py_outbound
from .adapters.ruby_outbound import discover_outbound as _rb_outbound
from .adapters.ts_outbound import discover_outbound as _ts_outbound
from .callgraph import cli as cg_cli
from .codebase import CODEBASE
from .loaders import callgraph as cg_loader
from .loaders import interfaces as iface_loader
from .manifest import (
    ServiceSpec,
    find_manifest,
    guidance_roots,
    resolve_services,
)
from .store.models import KnowledgeObject
from .store.sqlite import SqliteStore

# Immediate subdirs never treated as a service repo.
_SKIP = {".git", ".venv", "venv", "node_modules", "__pycache__", ".context", ".idea", ".vscode"}


def detect_language(repo: Path) -> str:
    """Best-effort primary language, used to pick the SCIP indexer."""
    repo = Path(repo)
    if (repo / "Gemfile").exists() or (repo / "config" / "routes.rb").exists():
        return "ruby"
    if (repo / "tsconfig.json").exists():
        return "typescript"
    if (repo / "package.json").exists() and _has(repo, "*.ts"):
        return "typescript"
    return "python"


@contextmanager
def _noop_step(_label: str):
    yield


def _has(repo: Path, pattern: str) -> bool:
    for p in repo.rglob(pattern):
        if "node_modules" not in p.parts and ".venv" not in p.parts:
            return True
    return False


def _git_head(repo: Path) -> Optional[str]:
    """The commit a checkout is at, or None. Never raises: a directory that is not a git
    repository, a missing git binary or a hung command must not fail an index run, they
    only mean the build cannot say which commit it came from."""
    try:
        res = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    sha = res.stdout.strip()
    return sha if res.returncode == 0 and sha else None


def index_repo(repo: Path, store: SqliteStore, *, slug: Optional[str] = None,
               language: str = "auto", llm=None, progress=None, stats=None) -> list[dict]:
    """Index every service a repo declares (via mind1.yaml), or the repo itself as one
    service by default. Returns one summary per service.

    With `llm`, sites the parsers could not resolve are filled right after each service is
    indexed (see enrich.gaps) — so a re-index never silently drops them.
    Raises on toolchain/usage failure (caller decides whether to continue).

    `progress`, if given, is called as progress(event, detail) while work happens. Indexing
    a fleet takes minutes and gap filling can take hours, so a caller that cannot say what
    is happening looks indistinguishable from one that has hung.
    """
    repo = Path(repo).resolve()
    out = [index_service(repo, spec, store, default_language=language, llm=llm,
                         progress=progress, stats=stats)
           for spec in resolve_services(repo, default_name=slug)]
    # A repo may declare rules as well as, or instead of, code. Withdrawal is scoped to the
    # rulebooks this call read, so indexing one repo never retires another's rules.
    roots = guidance_roots(repo)
    if roots:
        from .guidance import ingest_roots
        out.append({"slug": repo.name, "guidance": ingest_roots(store, roots)})
    else:
        # Guidance is joined to services by what each service declares, so re-indexing a
        # service changes the join even though no rule changed. Linking only when rules are
        # ingested left an ordering trap: index a service after the rulebook and its edges
        # never appear. Milliseconds, so there is no reason to make the caller remember.
        _relink(store)
    # Keyed by directory name, not service slug: one repository can declare several services.
    store.stamp_build({repo.name: _git_head(repo)})
    store.commit()
    return out


def _extract_service(repo: Path, spec: ServiceSpec, *, default_language: str = "auto",
                     progress=None, stats=None) -> dict:
    """Everything that can be worked out from source, touching no store.

    Split out so a fleet sweep can run this for several repositories at once. It is where
    effectively all the time goes, and it is subprocess- and file-bound rather than holding
    the GIL. Loading the result into the store stays on one thread, because the store is a
    single SQLite connection and making it concurrent would buy nothing: loading is
    milliseconds against tens of seconds of extraction.
    """
    repo = Path(repo).resolve()
    root = (repo / spec.path).resolve()
    if not root.is_dir():
        raise RuntimeError(f"service '{spec.name}': path not found: {spec.path}")
    slug = spec.name
    language = spec.language if spec.language != "auto" else default_language
    if language == "auto":
        language = detect_language(root)
    _say = progress or (lambda *a: None)
    tick = stats.step if stats is not None else _noop_step

    # The SCIP indexer is an external process and, on a Python service, two thirds of the
    # wall clock. Nothing our own adapters do depends on it: interfaces, outbound calls and
    # config hosts are read straight from source. So start it first and parse alongside it
    # rather than after it. Being a subprocess, it holds no GIL, so a thread is enough.
    _say("phase", {"slug": slug, "phase": "call graph (in background) + interfaces"})
    with ThreadPoolExecutor(max_workers=1) as pool:
        with tick("call graph (external indexer, overlapped)"):
            cg_future = pool.submit(
                cg_cli.main, [str(root), "--slug", slug, "--language", language, "--quiet"])

            with tick("interfaces (adapters)"):
                if not spec.library:
                    iface_registry.build_interfaces(root, slug)

            # A service node carrying its outbound HTTP calls — the consumer side the fleet
            # resolver later joins against every service's interfaces.
            _say("phase", {"slug": slug, "phase": "outbound calls"})
            seen, calls, skipped_out = set(), [], []
            with tick("outbound calls"):
                for c in (_py_outbound(root, skipped_out) + _ts_outbound(root, skipped_out)
                          + _rb_outbound(root, skipped_out)):  # language-agnostic merge
                    if (c.verb, c.path) not in seen:
                        seen.add((c.verb, c.path))
                        calls.append(c)
            outbound = [{"verb": c.verb, "path": c.path, "host": c.host, "evidence": c.evidence}
                        for c in calls]
            # Service addresses this repo declares in config. Generic twelve-factor
            # convention; which service each address denotes is decided by the resolvers.
            # Declared dependencies, for matching a service against authored guidance. Read
            # from the manifest rather than from import sites: a manifest names packages in a
            # global namespace, and some ecosystems barely import their dependencies by name.
            with tick("declared dependencies"):
                dependencies = declared_dependencies(root)
                # What the service is written in, counted from its own files. The declared
                # language picks an indexer and is one value; this answers a different
                # question and a monorepo answers it with more than one.
                languages = observed_languages(root)

            with tick("config hosts + identity"):
                host_bindings = [{"key": b.key, "host": b.host, "port": b.port,
                                  "value": b.value, "file": b.file} for b in config_hosts(root)]
                identity = service_identity(root)   # the port/name peers address this by

            with tick("waiting on the external indexer"):
                call_graph_ok = cg_future.result() == 0

    # Sites the adapters saw but could not resolve — the only input the LLM gap-filler
    # (`mind1 enrich --kinds gaps`) works from. Kept with the repo root so it can ground answers.
    sk_file = root / ".context" / "skipped.json"
    skipped = (json.loads(sk_file.read_text()).get("sites", []) if sk_file.exists() else []) \
        + [asdict(sk) for sk in skipped_out]
    return {"slug": slug, "root": root, "spec": spec, "outbound": outbound,
            "host_bindings": host_bindings, "identity": identity, "skipped": skipped,
            "dependencies": dependencies, "languages": languages,
            "language": language, "call_graph_ok": call_graph_ok}


def _load_deployments(slug, root, spec, common: dict, store: SqliteStore) -> None:
    """Write one codebase object and one service node per declared deployment.

    The code was indexed once, under `slug`, so the symbols and interfaces already in the
    store belong to the codebase rather than to any one deployment. The codebase gets an
    object of its own because `get_source` resolves a symbol's slug to a root, and with
    deployments that slug names no service.

    Every deployment carries the same payload for now. Narrowing which routes and queues
    each one owns is the harder half of #12 and needs a path selector; until then a
    deployment over-reports its interfaces, which is what one node owning everything
    already did.
    """
    store.upsert_object(KnowledgeObject(
        object_type="codebase", object_id=slug, name=slug, summary=None, version="unknown",
        source="static", generation_strategy="index", last_generated_at=None,
        embed_text=None,
        payload={"root": str(root), "symbol_count": common.get("symbol_count", 0),
                 "interface_count": common.get("interface_count", 0),
                 "deployments": [d.name for d in spec.deployments]}))
    # A repository that gains deployments after being indexed once leaves a node behind:
    # indexing upserts and never deletes, so `service:<slug>` from the earlier run stays in
    # the store beside the deployments, keeps its edges, and answers as a live service that
    # nothing deploys. It survives only where the repository name is not itself a
    # deployment name, which is why it is easy to miss. This is the same removal
    # `mind1 forget` performs, scoped to the one id.
    if slug not in {d.name for d in spec.deployments}:
        store.delete_scope([f"service:{slug}"], [])

    for d in spec.deployments:
        store.upsert_object(KnowledgeObject(
            object_type="service", object_id=d.name, name=d.name, summary=None,
            version="unknown", source="static", generation_strategy="index",
            last_generated_at=None, embed_text=None,
            payload={**common, CODEBASE: slug, "aliases": list(d.aliases),
                     "default_deployment": bool(d.default)}))


def _load_service(x: dict, store: SqliteStore, *, llm=None, progress=None, stats=None) -> dict:
    """Write one extracted service into the store. Serial by design; milliseconds."""
    tick = stats.step if stats is not None else _noop_step
    slug, root, spec = x["slug"], x["root"], x["spec"]
    # Interfaces load before the call graph so their nodes exist when the call-graph loader
    # attaches handled_by edges (interface -> handler = the endpoint trace).
    with tick("interfaces (load to store)"):
        iface_summary = ({"interfaces": 0} if spec.library
                         else iface_loader.load(root / ".context", slug, store))
    with tick("call graph (load to store)"):
        summary = cg_loader.load(root / ".context", slug, store, store)

    if spec.library:
        # Its code is in the index and `find_symbol` reaches it, but it is not a node in the
        # mesh: nothing calls a shared package over the network, and listing it as a service
        # would inflate the service count and make it read as an endpoint-less service.
        # It still gets an object of its own type, so enrichment has something to describe
        # and semantic search can find it; nothing that reads services ever lists it.
        store.upsert_object(KnowledgeObject(
            object_type="library", object_id=slug, name=slug, summary=None,
            version="unknown", source="static", generation_strategy="index",
            last_generated_at=None, embed_text=None,
            payload={"symbol_count": summary["nodes"], "root": str(root),
                     CODEBASE: slug}))
        store.commit()
        summary.update(slug=slug, library=True, interfaces=0, outbound=0,
                       host_bindings=0, skipped=0,
                       call_graph="ok" if x["call_graph_ok"] else "unavailable")
        return summary

    common = {"symbol_count": summary["nodes"],
              "interface_count": iface_summary.get("interfaces", 0),
              # Which indexed code this node is made of. The same string for a
              # repository deployed once; see mind1.codebase.
              CODEBASE: slug,
              "outbound": x["outbound"], "host_bindings": x["host_bindings"],
              "declared_hosts": dict(spec.hosts or {}), "identity": x["identity"],
              "root": str(root), "skipped": x["skipped"],
              "dependencies": x.get("dependencies", []),
              # Declared: the one value that picked the SCIP indexer. Observed: what
              # the files say, which is what a rule scoped to a language matches on.
              "language": x.get("language", "auto"),
              "languages": x.get("languages", [])}
    if spec.deployments:
        _load_deployments(slug, root, spec, common, store)
    else:
        store.upsert_object(KnowledgeObject(
            object_type="service", object_id=slug, name=slug, summary=None,
            version="unknown", source="static", generation_strategy="index",
            last_generated_at=None, embed_text=None, payload=common))
    store.commit()

    summary["slug"] = slug
    summary["call_graph"] = "ok" if x["call_graph_ok"] else "unavailable"
    summary["interfaces"] = iface_summary.get("interfaces", 0)
    summary["outbound"] = len(x["outbound"])
    summary["host_bindings"] = len(x["host_bindings"])
    # Files nobody could parse are counted apart from unresolved sites. An unresolved site
    # is a route we saw and could not finish reading; an unreadable file is a route we may
    # never have seen at all, which bounds every other number in the summary.
    unreadable = [s for s in x["skipped"] if s.get("reason") == "unparseable-file"]
    summary["unreadable"] = len(unreadable)
    summary["skipped"] = len(x["skipped"]) - len(unreadable)
    if llm is not None and x["skipped"]:
        from .enrich.gaps import fill_gaps
        if progress:
            progress("phase", {"slug": slug, "phase": "filling gaps"})
        g = fill_gaps(store, llm, only_slug=slug, progress=progress)
        summary["gaps"] = g
        summary["interfaces"] += g["interfaces"]
        summary["handled_by"] += g["handled_by"]
    return summary


def index_service(repo: Path, spec: ServiceSpec, store: SqliteStore, *,
                  default_language: str = "auto", llm=None, progress=None, stats=None) -> dict:
    """Index one declared service (scoped to spec.path within repo) into the store.

    `stats`, if given, is a Stats collector that records how long each step took."""
    x = _extract_service(repo, spec, default_language=default_language,
                         progress=progress, stats=stats)
    return _load_service(x, store, llm=llm, progress=progress, stats=stats)


def _relink(store) -> None:
    """Recompute guidance edges, if the index holds any guidance at all."""
    try:
        if not store.list_objects("guidance"):
            return
        from .guidance import link
        link(store)
    except Exception:       # noqa: BLE001 - a failed relink must not fail an index
        pass


def _looks_like_repo(d: Path) -> bool:
    if not d.is_dir() or d.name.startswith(".") or d.name in _SKIP:
        return False
    # A mind1.yaml is the strongest marker there is: the repo has been told what it is.
    # Checked first, and separately, because a rulebook holds no source at all and would
    # otherwise be passed over by every test below it.
    if find_manifest(d) is not None:
        return True
    # any source we can index, or a VCS/manifest marker. Every supported language needs a
    # marker here: Ruby support was added without one, so a Rails app with no .git
    # directory was silently passed over by a fleet sweep.
    for marker in (".git", "pyproject.toml", "setup.py", "requirements.txt", "package.json",
                   "Gemfile", "Gemfile.lock", "config/routes.rb"):
        if (d / marker).exists():
            return True
    return any(d.rglob("*.py")) or any(d.rglob("*.ts")) or any(d.rglob("*.rb"))


def index_all(base_dir: Path, store: SqliteStore, *, language: str = "auto", llm=None,
              progress=None, jobs: int = 1) -> dict:
    """Index every service repo directly under `base_dir` into one shared store.

    Resilient: a repo that fails to index is recorded and skipped; the sweep continues.
    Returns {ok: [...summaries], failed: [(slug, error)...]}.

    With `jobs` above 1, extraction runs for several repositories at once and the results
    are loaded into the store one at a time. Extraction is almost all of the work and is
    spent waiting on external indexer processes, so this is close to free; loading is
    milliseconds and the store is one SQLite connection, so it stays on this thread.

    Results are loaded, and reported, in completion order. Load order does not affect the
    store, because interface ids are assigned during extraction and every row is keyed by
    id; see the comment on the drain loop for why draining in repository order was worse.
    """
    base_dir = Path(base_dir).resolve()
    repos = sorted(d for d in base_dir.iterdir() if _looks_like_repo(d))
    ok, failed = [], []
    built: dict = {}    # repo directory name -> sha, for repos that loaded cleanly
    # Rulebooks are collected across the whole sweep and ingested once at the end. A sweep
    # has seen every rulebook there is, so it is the only caller entitled to withdraw a rule
    # that has disappeared.
    def _roots(repo: Path) -> list:
        """Rulebooks a repo declares, or none if its manifest cannot be read.

        Reading the manifest here, outside the per-repo guard below, made a single
        unparseable manifest abort the whole sweep before any repository was indexed --
        the opposite of the resilience this function promises. A repo whose manifest is
        broken is recorded as failed by the loop, which is where that belongs. The CLI
        validates every manifest before this runs (`check.preflight`), so reaching this
        means the caller asked to sweep anyway.
        """
        try:
            return guidance_roots(repo)
        except Exception:  # noqa: BLE001
            return []

    def _indexable(repo: Path) -> bool:
        try:
            return bool(resolve_services(repo))
        except Exception:  # noqa: BLE001
            return True   # let the loop index it, fail, and report why

    books = [root for repo in repos for root in _roots(repo)]
    # A repo that declares only rules has nothing to index, so counting it among the repos
    # considered would report a rulebook as a repository the sweep failed to index.
    rulebooks_only = [d for d in repos if _roots(d) and not _indexable(d)]
    repos = [d for d in repos if d not in rulebooks_only]

    def extract(repo: Path) -> tuple:
        """(repo, extracted-services, error). Runs on a worker; touches no store."""
        try:
            specs = resolve_services(repo.resolve(), default_name=None)
            return repo, [_extract_service(repo, spec, default_language=language,
                                           progress=progress) for spec in specs], None
        except Exception as exc:  # noqa: BLE001 - one repo must not abort the fleet sweep
            return repo, [], exc

    def absorb(repo: Path, extracted: list, err) -> None:
        if err is not None:
            failed.append((repo.name, str(err)))
            if progress:
                progress("repo-failed", {"slug": repo.name, "error": str(err)})
            return
        try:
            rs = [_load_service(x, store, llm=llm, progress=progress) for x in extracted]
        except Exception as exc:  # noqa: BLE001
            failed.append((repo.name, str(exc)))
            if progress:
                progress("repo-failed", {"slug": repo.name, "error": str(exc)})
            return
        ok.extend(rs)
        built[repo.name] = _git_head(repo)
        if progress:
            for r in rs:
                progress("repo-done", r)

    def finish() -> dict:
        ok.sort(key=lambda s: s["slug"])
        failed.sort()
        out = {"ok": ok, "failed": failed, "considered": len(repos),
               "rulebooks": len(rulebooks_only)}
        if books:
            from .guidance import ingest_roots
            out["guidance"] = ingest_roots(store, books)   # ingesting relinks
        else:
            _relink(store)
        # One stamp for the whole sweep: it is one build, whatever order repos finished in.
        store.stamp_build(built)
        store.commit()
        return out

    if jobs <= 1:
        for i, repo in enumerate(repos, 1):
            if progress:
                progress("repo", {"i": i, "n": len(repos), "slug": repo.name})
            absorb(*extract(repo))
        return finish()

    done = 0
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {pool.submit(extract, r): r for r in repos}
        # Loaded as they finish, not in repository order. An earlier version drained in
        # order so the store was written deterministically, which held every result behind
        # the slowest early repository: with 200 repos the database stayed empty well past
        # the halfway mark and the pending results accumulated in memory. Load order does
        # not affect the result anyway, because interface ids are assigned during extraction
        # and every row is keyed by id, so ordering bought nothing for that cost.
        for fut in as_completed(futures):
            repo, extracted, err = fut.result()
            done += 1
            if progress:
                progress("repo", {"i": done, "n": len(repos), "slug": repo.name})
            absorb(repo, extracted, err)

    # Summaries in repository order, so the printed report reads the same either way.
    return finish()
