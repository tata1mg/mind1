"""`mind1`, the one command for mind1.

    mind1 doctor     [repo]                                      # check the setup
    mind1 index      <repo>  [--db DB] [--slug NAME] [-l LANG]   # one repo
    mind1 index-all  <dir>   [--db DB] [-l LANG]                 # a folder of service repos
    mind1 check      <repo> | <dir> --all                        # validate manifests, index nothing
    mind1 serve              [--db DB] [--http]                  # run the MCP server (stdio, or HTTP for a team)
    mind1 pin create --as ALIAS [--reason R]                     # freeze the served index as a named snapshot
    mind1 pin list | extend ALIAS --days N | delete ALIAS        # manage snapshots (also: mind1 unpin ALIAS)
    mind1 stats              [--db DB] [--days N] [--json]       # what the server was asked to do

Deterministic core: no LLM, no API key. The DB is a single SQLite file (default
./mind1.db) shared across all indexed repos. That shared DB is what makes the graph
cross-repo.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .check import check_repo, check_tree, preflight
from .export import render as render_graph
from .indexing import index_all, index_repo
from .resolve import resolve
from .stats import Stats
from .store.sqlite import SqliteStore
from .usage_report import DEFAULT_DAYS as USAGE_DAYS


def _default_db() -> str:
    """Where the index lives when `--db` is not given.

    A laptop wants the file in the working directory. A deployment wants one directory it
    owns, so $MIND1_HOME puts the index (and anything else mind1 keeps) under it
    without every command line having to repeat the path. Repositories are addressed
    separately and can live anywhere: the only thing mind1 writes into them is the
    per-repo .context/ directory.
    """
    home = os.environ.get("MIND1_HOME", "").strip()
    return str(Path(home).expanduser() / "data" / "mind1.db") if home else "mind1.db"


_DEFAULT_DB = _default_db()


def _llm_args(p, *, with_embed: bool) -> None:
    p.add_argument("--provider", default="ollama", help="LLM provider: ollama | openai")
    p.add_argument("--model", default="qwen2.5-coder:7b", help="LLM model")
    if with_embed:
        p.add_argument("--embed-provider", default="ollama", dest="embed_provider")
        p.add_argument("--embed-model", default="bge-m3", dest="embed_model")
    p.add_argument("--base-url", default="", dest="base_url",
                   help="override endpoint (Ollama or OpenAI-compatible)")
    p.add_argument("--api-key-env", default="OPENAI_API_KEY", dest="api_key_env",
                   help="env var holding the API key for remote providers")
    p.add_argument("--pull", action="store_true", help="auto `ollama pull` any missing model")


def _build_llm(args, cmd: str, *, need_embed: bool, need_llm: bool = True):
    """Preflight (fail fast + loud, before touching the store) and build the LLM — and the
    embedder when `need_embed`. Returns (llm, embedder) or None after printing the error.

    `need_llm` is false for work that only embeds. Embedding authored guidance calls no
    model that generates anything, so demanding a generation model be installed first turns
    a run that would have succeeded into "pull 4.7GB of qwen you will never invoke"."""
    from .enrich import build_embeddings, build_llm
    from .enrich.providers import (
        ProviderError,
        ollama_has_model,
        ollama_installed_models,
    )

    api_key = os.environ.get(args.api_key_env, "") if args.api_key_env else ""
    embed_provider = getattr(args, "embed_provider", "ollama")
    embed_model = getattr(args, "embed_model", "")
    if (need_llm and args.provider == "ollama") or (need_embed and embed_provider == "ollama"):
        try:
            installed = ollama_installed_models(args.base_url or "http://localhost:11434")
        except ProviderError as exc:
            print(f"{cmd}: Ollama not reachable — {exc}\n"
                  "  start it (`ollama serve`) or use --provider openai.", file=sys.stderr)
            return None
        need = ([args.model] if need_llm and args.provider == "ollama" else []) + \
               ([embed_model] if embed_provider == "ollama" and need_embed else [])
        missing = [m for m in need if not ollama_has_model(m, installed)]
        if missing and args.pull:
            import subprocess
            for m in missing:
                print(f"  pulling {m} …")
                subprocess.run(["ollama", "pull", m], check=False)
        elif missing:
            print(f"{cmd}: missing Ollama model(s). Run:", file=sys.stderr)
            for m in missing:
                print(f"  ollama pull {m}", file=sys.stderr)
            near = [i for i in installed if i.split(":")[0] in {m.split(":")[0] for m in missing}]
            if near:
                print(f"  or pick one you have: --model {'  |  --model '.join(near)}", file=sys.stderr)
            return None
    elif not api_key and (need_llm or need_embed):
        print(f"{cmd}: no API key — set ${args.api_key_env} (or --api-key-env).", file=sys.stderr)
        return None

    llm = build_llm(args.provider, args.model, args.base_url, api_key)
    embedder = build_embeddings(embed_provider, embed_model, args.base_url, api_key) if need_embed else None
    return llm, embedder


def _gap_line(g: dict) -> str:
    return (f"{g['resolved']} resolved (+{g['interfaces']} interfaces, +{g['outbound']} outbound), "
            f"{g['unresolved']} unresolvable, {g['rejected']} rejected by grounding")


def _count_sources(repo: Path) -> int:
    """Roughly how much source the run had to read, for a files/second figure."""
    from .adapters._walk import iter_files
    return sum(1 for _ in iter_files(Path(repo), (".py", ".ts", ".tsx", ".rb", ".js")))


def _enrich_printer():
    """Progress for the enrichment tier, which is the longest-running thing mind1 does.

    One LLM call per object and tens of thousands of objects on a real fleet, so a run that
    prints only at the end is indistinguishable from a hang for most of a day. On a terminal
    this rewrites one line; in a log it prints a line every batch, which is frequent enough
    to see movement and rare enough not to fill a disk.
    """
    tty = sys.stderr.isatty()
    width = 0
    last = {"i": -1, "at": 0.0}
    started = time.time()

    def render(_event: str, d: dict) -> None:
        nonlocal width
        i, n = d["i"], d["n"]
        rate = i / max(1e-9, time.time() - started)
        left = (n - i) / rate if rate else 0
        # "committed" and "summarised" are different numbers, and showing only the first
        # reads as nothing happening for the whole of the first batch: 64 completed LLM
        # calls reported as "0 enriched".
        pend = d.get("pending", 0)
        waiting = f" (+{pend} awaiting commit)" if pend else ""
        line = (f"  {d['kind']}: {i}/{n}  {d['done']} committed{waiting}"
                f"  {d['skipped']} unchanged  ~{left / 60:.0f} min left")
        if not tty:
            # Print the first one immediately, then on a timer rather than a count. A
            # count-based interval means the first line of a slow run is minutes away, and
            # a job that has printed nothing is indistinguishable from one that has hung.
            now = time.time()
            if last["i"] < 0 or now - last["at"] >= 30 or i == n:
                last.update(i=i, at=now)
                print(line, file=sys.stderr, flush=True)
            return
        pad = max(0, width - len(line))
        print("\r" + line + " " * pad, end="", file=sys.stderr, flush=True)
        width = len(line)

    def done() -> None:
        nonlocal width
        if tty and width:
            print("\r" + " " * width + "\r", end="", file=sys.stderr, flush=True)
            width = 0

    render.done = done
    return render


def _tag(i: int, n: int) -> str:
    """`[12/208] `, padded so the columns after it line up for the whole sweep."""
    return f"[{i:>{len(str(n))}}/{n}] " if n else ""


def _repo_row(s: dict, i: int = 0, n: int = 0) -> str:
    """One durable line for a repository that finished."""
    g = s.get("gaps")
    tail = (f"  {g['resolved']}/{s['skipped']} gaps filled" if g
            else f"  {s.get('skipped', 0):2} unresolved")
    if s.get("unreadable"):
        tail += f"  {s['unreadable']} unreadable"
    # A repo indexed without a call graph still carries interfaces and edges, so it is a
    # success, but silently reporting "0 symbols" would read as a parser failure.
    mark = "ok  " if s.get("call_graph") != "unavailable" else "part"
    if s.get("library"):
        # Marked apart so a sweep does not read as a service with no endpoints.
        mark, tail = "lib ", "  code only, not a mesh service"
    elif mark == "part":
        tail += "  (no call graph)"
    return (f"{_tag(i, n)}{mark}  {s['slug']:30} {s['nodes']:4} symbols  "
            f"{s['edges']:4} calls  {s['interfaces']:3} interfaces{tail}")


def _progress_printer():
    """Render indexing progress.

    Every repository that finishes prints its own line and keeps it, on a terminal and in a
    log file alike. An earlier version accumulated the results and printed the table after
    the sweep returned, which over a 200-repo fleet meant half an hour of one rewritten line
    with nothing to scroll back through, and nothing at all if the run was killed.

    Transient updates -- which repo is in flight, which phase it is in -- are a terminal
    affordance: they rewrite a single line on a tty and are dropped otherwise, so a log
    holds one line per repository and no control characters.
    """
    tty = sys.stderr.isatty()
    width = 0
    at = {"i": 0, "n": 0}

    def wipe() -> None:
        """Clear the transient line so a durable one can be printed over it."""
        nonlocal width
        if tty and width:
            print("\r" + " " * width + "\r", end="", file=sys.stderr, flush=True)
            width = 0

    def render(event: str, d: dict) -> None:
        nonlocal width
        if event == "repo":
            at.update(i=d["i"], n=d["n"])
            line = f"{_tag(d['i'], d['n'])}{d['slug']}"
        elif event == "phase":
            line = f"  {d['slug']}: {d['phase']}"
        elif event == "gap":
            line = f"  {d['slug']}: gap {d['i']}/{d['n']} ({d['resolved']} resolved)"
        elif event == "repo-done":
            wipe()
            # Results on stdout, as the end-of-run table was, so `mind1 index-all > repos.txt`
            # still collects them and the progress chatter still goes to the terminal.
            print(_repo_row(d, at["i"], at["n"]), flush=True)
            return
        elif event == "repo-failed":
            wipe()
            print(f"{_tag(at['i'], at['n'])}fail  {d['slug']:30} {d['error']}",
                  file=sys.stderr, flush=True)
            return
        else:
            return

        if not tty:
            return
        pad = max(0, width - len(line))
        print("\r" + line + " " * pad, end="", file=sys.stderr, flush=True)
        width = len(line)

    render.done = wipe
    return render


def _cmd_index(args) -> int:
    repo = Path(args.repo)
    if not repo.is_dir():
        print(f"mind1 index: not a directory: {repo}", file=sys.stderr)
        return 2
    if not args.skip_manifest_check and not preflight([repo], sys.stderr):
        return 1
    llm = None
    if args.fill_gaps:
        built = _build_llm(args, "mind1 index", need_embed=False)
        if built is None:
            return 2
        llm = built[0]
    store = SqliteStore(args.db)
    try:
        prog = _progress_printer()
        stats = Stats() if getattr(args, "stats", False) else None
        if stats is not None:
            with stats.overall():
                results = index_repo(repo, store, slug=args.slug, language=args.language,
                                     llm=llm, progress=prog, stats=stats)
        else:
            results = index_repo(repo, store, slug=args.slug, language=args.language,
                                 llm=llm, progress=prog)
        prog.done()
    except RuntimeError as exc:  # ProviderError is a RuntimeError too
        print(f"mind1 index: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()
    for s in results:
        if s.get("guidance"):
            g = s["guidance"]
            print(f"mind1 index: {s['slug']} -> {args.db}  ({g['loaded']} guidance rules"
                  + (f", {g['removed']} withdrawn" if g.get("removed") else "")
                  + "; declared in mind1.yaml, so no service node and no symbols)")
            for problem in g["problems"]:
                print(f"  {problem}", file=sys.stderr)
            continue
        if s.get("library"):
            print(f"mind1 index: {s['slug']} -> {args.db}  "
                  f"({s['nodes']} symbols, {s['edges']} calls; library, so no service "
                  f"node and no interfaces)")
            continue
        print(f"mind1 index: {s['slug']} -> {args.db}  "
              f"({s['nodes']} symbols, {s['edges']} calls, "
              f"{s['interfaces']} interfaces, {s['handled_by']} handled_by"
              + (f", {s['skipped']} unresolved sites" if s.get("skipped") else "")
              + (f", {s['unreadable']} UNREADABLE file(s)" if s.get("unreadable") else "")
              + (", NO call graph" if s.get("call_graph") == "unavailable" else "") + ")")
        if s.get("call_graph") == "unavailable":
            print(f"mind1 index: {s['slug']} indexed without a call graph; interfaces and "
                  f"cross-repo edges are present, callers/callees are not. "
                  f"`mind1 doctor {args.repo}` reports why.", file=sys.stderr)
        if s.get("gaps"):
            print(f"mind1 index: {s['slug']} gaps — {_gap_line(s['gaps'])}")
    if len(results) > 1:
        print(f"mind1 index: {len(results)} services from one repo (via manifest)")
    if stats is not None:
        print("\nmind1 index: where the time went\n")
        print(stats.render(files=_count_sources(repo)))
    return 0


def _cmd_index_all(args) -> int:
    base = Path(args.dir)
    if not base.is_dir():
        print(f"mind1 index-all: not a directory: {base}", file=sys.stderr)
        return 2
    if not args.skip_manifest_check:
        # Checked against the same set the sweep will walk, so a repository it would skip
        # cannot stop it, and one it would index cannot slip through unchecked.
        from .indexing import _looks_like_repo
        repos = sorted(d for d in base.iterdir() if _looks_like_repo(d))
        if not preflight(repos, sys.stderr):
            return 1
    llm = None
    if args.fill_gaps:
        built = _build_llm(args, "mind1 index-all", need_embed=False)
        if built is None:
            return 2
        llm = built[0]
    store = SqliteStore(args.db)
    try:
        prog = _progress_printer()
        res = index_all(base, store, language=args.language, llm=llm, progress=prog,
                        jobs=args.jobs)
        prog.done()
    finally:
        store.close()
    # Each repo printed its own line as it finished, so there is no table to print here.
    # cross-repo resolve needs the whole fleet's interfaces, so run it once at the end
    store = SqliteStore(args.db)
    try:
        r = resolve(store, store, store)
    finally:
        store.close()
    partial = sum(1 for s in res["ok"] if s.get("call_graph") == "unavailable")
    note = f", {partial} without a call graph" if partial else ""
    print(f"mind1 index-all: {len(res['ok'])}/{res['considered']} indexed into {args.db} "
          f"({len(res['failed'])} skipped{note}) | {r['edges']} cross-repo edges "
          f"({r['async_edges']} async)")
    _guidance_report(res.get("guidance"), "mind1 index-all")
    if partial:
        print(f"  {partial} repo(s) indexed without a call graph, so get_callers/get_callees "
              f"will be empty for them. Run `mind1 doctor <repo>` to see why.", file=sys.stderr)
    return 0


def _guidance_report(g: dict, cmd: str) -> None:
    """One line for the rules a sweep picked up, and every problem on stderr."""
    if not g:
        return
    print(f"{cmd}: {g['loaded']} guidance rules from {len(g.get('roots') or [])} "
          f"rulebook(s)" + (f", {g['removed']} withdrawn" if g.get("removed") else "")
          + (f" — {g['edges']} edges to {g['services']} services" if g.get("edges") else ""))
    for problem in g.get("problems", []):
        print(f"  {problem}", file=sys.stderr)


def _cmd_check(args) -> int:
    """Report manifest problems and index nothing.

    Exit 1 for a broken manifest, so a service repository can gate its own CI on it.
    """
    target = Path(args.path)
    if not target.is_dir():
        print(f"mind1 check: not a directory: {target}", file=sys.stderr)
        return 2
    if args.all:
        looked_at, problems = check_tree(target)
        subject = f"{looked_at} repositor" + ("y" if looked_at == 1 else "ies")
    else:
        problems = check_repo(target)
        subject = target.name
    for p in problems:
        print(p.render(), file=sys.stderr)
    errors = [p for p in problems if p.level == "error"]
    if errors:
        print(f"mind1 check: {len(errors)} error(s) in {subject}", file=sys.stderr)
        return 1
    print(f"mind1 check: {subject} ok"
          + (f" ({len(problems)} warning(s))" if problems else ""))
    return 0


def _cmd_resolve(args) -> int:
    store = SqliteStore(args.db)
    try:
        r = resolve(store, store, store)
    finally:
        store.close()
    print(f"mind1 resolve: {r['edges']} service->service edges, {r['async_edges']} of them async "
          f"({r['services']} services, {r['unresolved_calls']} outbound calls unresolved)")
    return 0


def _cmd_forget(args) -> int:
    from .forget import forget, plan

    store = SqliteStore(args.db)
    try:
        p = plan(store, args.name)
        if p.unknown:
            print("mind1 forget: not in this index: " + ", ".join(sorted(p.unknown)),
                  file=sys.stderr)
            print("              names are service or library slugs (`mind1 serve` exposes "
                  "list_services), or a repository as get_index_info reports it",
                  file=sys.stderr)
            return 2
        if not p:
            print("mind1 forget: nothing to remove")
            return 0
        for t in sorted(p.targets, key=lambda t: t.slug):
            where = t.root or "root unrecorded"
            print(f"  {t.kind} {t.slug}: {t.symbols} symbols, {t.interfaces} interfaces "
                  f"({where})")
        for key in p.repos:
            print(f"  repository {key}: its commit leaves the index")
        print("  edges into these services go with them, and so do their enrichments")
        if not args.yes:
            if not sys.stdin.isatty():
                print("mind1 forget: refusing to remove without confirmation; pass --yes",
                      file=sys.stderr)
                return 1
            if input("remove from the index? [y/N] ").strip().lower() not in ("y", "yes"):
                print("mind1 forget: cancelled")
                return 1
        r = forget(store, p)
    finally:
        store.close()
    removed = ", ".join(r["slugs"]) or "nothing"
    print(f"mind1 forget: removed {removed} ({r['objects']} objects, {r['guidance']} guidance, "
          f"{r['enrichments']} enrichments)")
    if r["repos"]:
        print(f"mind1 forget: {', '.join(r['repos'])} no longer listed as indexed")
    return 0


def _cmd_export_graph(args) -> int:
    store = SqliteStore(args.db)
    try:
        html = render_graph(store, store)
    finally:
        store.close()
    Path(args.output).write_text(html, encoding="utf-8")
    print(f"mind1 export-graph: wrote {args.output}")
    return 0


def _cmd_enrich(args) -> int:
    from .enrich import enrich, fill_gaps
    from .enrich.enrich import KINDS
    from .enrich.providers import ProviderError

    kinds = tuple(k.strip() for k in args.kinds.split(",") if k.strip())
    unknown = [k for k in kinds if k not in (*KINDS, "gaps", "guidance")]
    if unknown:
        # An unknown kind lists no objects, so the run would succeed having done nothing.
        print(f"mind1 enrich: unknown kind(s) {', '.join(unknown)}; choose from "
              f"{', '.join(KINDS)}, guidance, gaps", file=sys.stderr)
        return 2
    summary_kinds = tuple(k for k in kinds if k not in ("gaps", "guidance"))
    # Guidance is embedded as authored and never summarised, so a run that only does
    # guidance needs an embedder and no generation model at all.
    built = _build_llm(args, "mind1 enrich",
                       need_embed=bool(summary_kinds) or "guidance" in kinds,
                       need_llm=bool(summary_kinds) or "gaps" in kinds)
    if built is None:
        return 2
    llm, embedder = built

    store = SqliteStore(args.db)
    try:
        if "gaps" in kinds:
            prog = _progress_printer()
            g = fill_gaps(store, llm, only_slug=args.service or None, progress=prog)
            prog.done()
            print(f"mind1 enrich: gaps — {g['sites']} skipped sites: {_gap_line(g)}, "
                  f"{g['skipped']} already done")
            if g["outbound"] or g["interfaces"]:
                r = resolve(store, store, store)
                print(f"mind1 enrich: re-resolved fleet — {r['edges']} service->service edges "
                      f"({r['async_edges']} async)")
        if "guidance" in kinds:
            # No LLM call: a rule arrives already written by the person who meant it, so it
            # is embedded as authored rather than paraphrased.
            from .guidance import embed_guidance
            g = embed_guidance(store, embedder)
            print(f"mind1 enrich: guidance — {g['embedded']} embedded, "
                  f"{g['skipped']} unchanged ({g['model']})")
        if summary_kinds:
            eprog = _enrich_printer()
            try:
                r = enrich(store, llm, embedder, kinds=summary_kinds,
                           only_slug=args.service or "", progress=eprog,
                           jobs=max(1, args.jobs))
            except ProviderError as exc:
                # Hours of work may already be committed. A traceback buries both what was
                # achieved and what to do about it.
                eprog.done()
                print(f"\nmind1 enrich: stopped — {exc}", file=sys.stderr)
                print("  Work already committed is kept; re-running resumes from there.",
                      file=sys.stderr)
                return 2
            eprog.done()
            cut = r.get("truncated") or 0
            print(f"mind1 enrich: {r['generated']} enriched, {r['skipped']} unchanged "
                  + (f", {cut} hit the token cap" if cut else "")
                  + f" (model={r['model']}, kinds={','.join(summary_kinds)})")
            if cut:
                # Trimmed back to a whole sentence, so nothing reads as broken. It is still
                # a short answer to a question that needed a longer one, and the fix is a
                # bigger budget rather than a tidier truncation.
                print(f"  {cut} summary(ies) were cut off by the output budget and "
                      f"trimmed to the last complete sentence; raise "
                      f"MIND1_SUMMARY_TOKENS_SERVICE if this is most of them.",
                      file=sys.stderr)
    finally:
        store.close()
    return 0


def _cmd_doctor(args) -> int:
    from .doctor import render, run
    rep = run(Path(args.repo) if args.repo else None, args.base_url or "http://localhost:11434")
    print(render(rep))
    return 1 if rep.failed else 0


def _guidance_instructions(ctx) -> str:
    """The line about engineering guidance, or nothing when none is ingested.

    Said here rather than left to the tool's own description, because an agent that does not
    know fleet-wide standards exist will not go looking for them: it will read the
    repositories and infer conventions, which during a migration means inferring the one
    being migrated away from.
    """
    try:
        rules = ctx.store.list_objects("guidance")
    except Exception:       # noqa: BLE001 - instructions must never fail a server start
        return ""
    if not rules:
        return ""
    return ("\n\nThis fleet also carries human-authored engineering standards: which "
            f"libraries, frameworks and patterns to use when writing code here ({len(rules)} "
            "rules). Call `get_engineering_guidance` BEFORE writing or reviewing code in "
            "these repositories. Conventions inferred by reading the fleet are the EXISTING "
            "conventions, which are not always the intended ones.")


def _cmd_serve(args) -> int:
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        # Three different failures land here and they need three different fixes. Guessing
        # between them is worse than saying nothing: a message naming the wrong package
        # sends someone to reinstall something that was never the problem. ImportError
        # carries the module that actually failed, so use it rather than assume.
        import importlib.util
        failed = (exc.name or "").split(".")[0]
        if importlib.util.find_spec("mcp") is None:
            print("mind1 serve: MCP is not installed.\n"
                  "  pip install 'mind1[server]'", file=sys.stderr)
        elif failed and failed != "mcp":
            # mcp is here, but something it depends on is missing or too old. The classic
            # is pydantic v1 in the environment, where `TypeAdapter` does not exist.
            print(f"mind1 serve: MCP is installed, but importing it failed on '{failed}'.\n"
                  f"  {exc}\n"
                  f"  That is a dependency problem, not an MCP version problem. Try:\n"
                  f"    pip install -U '{failed}'      and then      pip check",
                  file=sys.stderr)
        else:
            print(f"mind1 serve: the installed MCP is not compatible.\n"
                  f"  {exc}\n"
                  "  mind1 needs mcp>=1.2.0,<2.0; 2.0 removed mcp.server.fastmcp.\n"
                  "  pip install 'mcp>=1.2.0,<2.0'", file=sys.stderr)
        return 2
    from .server.app import build_context
    from .server.tools import register_all

    embedder = None
    if args.embed_model:  # semantic discovery is opt-in; needs the same model used to enrich
        from .enrich import build_embeddings
        key = os.environ.get(args.api_key_env, "") if args.api_key_env else ""
        embedder = build_embeddings(args.embed_provider, args.embed_model, args.base_url, key)

    # Refuse an index that is not there, rather than creating it. Only --http opens the
    # store read-only, so without this check stdio would take a mistyped or
    # wrongly-resolved --db as an instruction to create an empty database and then answer
    # every question with zero services. An MCP client starts `mind1 serve` in a working
    # directory of its own choosing, so a relative --db that was right in the shell is
    # routinely wrong here, and a silent empty index reads as "mind1 found nothing"
    # rather than as a setup mistake.
    db_path = Path(args.db).expanduser()
    if args.db != ":memory:" and not db_path.exists():
        print(f"mind1 serve: no index at {db_path}\n"
              f"  build one first:  mind1 index-all <dir> --db {db_path}\n"
              f"  or point --db at an existing index (an absolute path is safest here,\n"
              f"  because an MCP client chooses the working directory, not you).",
              file=sys.stderr)
        return 2

    live = build_context(args.db, embedder=embedder, read_only=args.http)
    registry = ctx = None
    if args.http:
        # Only the HTTP server can route by URL, so stdio keeps the plain context it has
        # always had and pays none of the indirection.
        from .pins import PinPolicy
        from .server.routing import ContextRegistry, RoutingContext
        _pins_dir = args.pins_dir or Path(str(Path(args.db).expanduser())).parent / "pins"
        from .pins import PinStore
        registry = ContextRegistry(
            live, PinStore(PinPolicy.from_env(_pins_dir), live_db=str(Path(args.db))),
            build=lambda path: build_context(path, embedder=embedder, read_only=True))
        ctx = RoutingContext(registry)
    else:
        ctx = live
    # Server instructions are surfaced by clients even when individual tools are deferred
    # behind a tool-search step. Benchmarking showed the agent used mind1 in only 9 of
    # 24 runs, and in every one of those 9 it had first searched for tools — so telling the
    # client what this server is FOR is the lever that decides whether it gets used at all.
    # Host and port go in at construction, not after. The SDK fixes its DNS-rebinding
    # policy from the host it is built with, so setting them later left a server bound to
    # 0.0.0.0 enforcing a loopback-only Host allowlist.
    server_kwargs: dict = {}
    if args.http:
        from .server.http import security_settings
        server_kwargs = {"host": args.host, "port": args.port,
                         "transport_security": security_settings(
                             args.host, [h for h in (args.allowed_host or []) if h])}
    mcp = FastMCP("mind1", **server_kwargs, instructions=(
        "Cross-repository microservice context for this codebase: the service dependency "
        "graph, every service's HTTP endpoints and message queues, and the call graph "
        "behind them — derived from source, not from a hand-written catalog.\n\n"
        "Reach for these tools whenever a question spans MORE THAN ONE repository or "
        "service, for example: which services call X; what breaks if X changes; which "
        "service is depended on most; which services are unused; who publishes or consumes "
        "a queue; what does service X expose; which code runs for endpoint Y.\n\n"
        "Start with `get_service_graph` — it returns every service and every dependency "
        "edge in ONE call and answers most fleet-wide questions outright. Use "
        "`list_interfaces` for one service's endpoints and queues, "
        "`get_endpoint_call_graph` to trace an endpoint into code, and "
        "`get_callers`/`get_callees` for blast radius.\n\n"
        "Prefer these over grepping the repositories: grep cannot see across repository "
        "boundaries, and a confident guess about a service boundary is indistinguishable "
        "from a fact. Every answer here carries evidence and a confidence label."
        + _guidance_instructions(ctx)))
    if args.http:
        # Configured here rather than in the --http block below, because the recorder is
        # built before it and logs the file it chose at INFO. A logger with no handler
        # drops INFO entirely, so that line went nowhere: an operator checking the journal
        # for confirmation that recording is on found silence and could not tell it from
        # the flag not being set.
        import logging
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    # Off unless $MIND1_USAGE is set. None here means the tool wrapper is never applied
    # and the middleware below is never added, so a default server carries none of it.
    from .usage import open_recorder
    recorder = open_recorder(args.db)
    register_all(mcp, ctx, http=args.http, recorder=recorder)

    if args.http:
        from .pins import PinPolicy, check_pins_dir
        from .server.http import resolve_token, serve
        token = resolve_token(args.token_env, args.insecure)
        db_path = str(Path(args.db).expanduser())
        policy = PinPolicy.from_env(args.pins_dir or Path(db_path).parent / "pins")
        check_pins_dir(db_path, policy.pins_dir)
        # Over HTTP a pin is also served, at /pins/<alias>/mcp, by the same MCP server. The
        # registry owns the live context and a bounded cache of pinned ones; `ctx` is the
        # proxy the tools were already registered against, so nothing about them changes.
        serve(mcp, args.host, args.port, token, registry.live.store, db_path, policy,
              registry=registry, recorder=recorder)
        return 0

    if recorder is not None:
        # stdio has no sessions: one client owns this process for its lifetime, so the
        # process IS the session and gets an id at startup.
        import uuid

        from .usage import current_session, new_session
        session = uuid.uuid4().hex
        current_session.set(new_session(session))
        recorder.session(session, "stdio")
    mcp.run()  # stdio
    return 0


def _cmd_stats(args) -> int:
    """Report what the server was asked to do, from the usage database beside the index."""
    from .usage import FLAG, usage_db_path
    from .usage_report import NoUsageData, render, summary

    path = usage_db_path(args.db)
    if not path:
        print("mind1 stats: an in-memory index records nothing.", file=sys.stderr)
        return 2
    try:
        data = summary(path, days=args.days, utc=args.utc)
    except NoUsageData:
        print(f"mind1 stats: no usage recorded at {path}\n"
              f"  Recording is off by default. Turn it on where the server runs:\n"
              f"      export {FLAG}=1\n"
              f"  It writes only to that file and never sends anything anywhere.",
              file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(render(data))
    return 0


def _pin_run(args, fn) -> int:
    """Run one pin request and turn the outcome into an exit code.

    `fn(pin_client, url, token)` returns (response, line to print). 0 on success, 1 when
    the server refused (its message is printed), 2 when there was no server to ask. The pin
    client is imported here, not at the top, so every other command starts without it and
    `mind1 pin` starts without the server stack.
    """
    from . import pin_client
    try:
        url, token = pin_client.resolve_connection(args.url, args.token)
        out, line = fn(pin_client, url, token)
    except pin_client.ClientError as exc:
        print(f"mind1 pin: {exc.message}", file=sys.stderr)
        return 1 if exc.status is not None else 2
    note = pin_client.newer_server_note(out)
    if note:
        print(note, file=sys.stderr)
    print(line)
    return 0


def _cmd_pin_create(args) -> int:
    def run(pc, url, token):
        out = pc.create(url, token, args.alias, args.reason, args.owner)
        return out, pc.format_pinned(out)
    return _pin_run(args, run)


def _cmd_pin_list(args) -> int:
    def run(pc, url, token):
        out = pc.list_pins(url, token)
        pins = out.get("pins") or []
        return out, pc.format_table(pins) if pins else "no pins"
    return _pin_run(args, run)


def _cmd_pin_extend(args) -> int:
    def run(pc, url, token):
        out = pc.extend(url, token, args.alias, args.days)
        return out, f'"{args.alias}" now expires {str(out.get("expires_at", ""))[:10]}'
    return _pin_run(args, run)


def _cmd_pin_delete(args) -> int:
    def run(pc, url, token):
        out = pc.delete(url, token, args.alias)
        return out, f'unpinned "{args.alias}"'
    return _pin_run(args, run)


def _pin_args(p) -> None:
    p.add_argument("--url", default=None,
                   help="server URL (else $MIND1_URL, else ~/.config/mind1/config.toml)")
    p.add_argument("--token", default=None,
                   help="bearer token (else $MIND1_TOKEN, else the config file)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mind1", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    # Imported here rather than at module scope: `mind1 --version` must work on a base install,
    # and the point of the client-base-install CI job is that importing the CLI pulls in
    # nothing heavy.
    from . import __version__
    ap.add_argument("--version", action="version", version=f"mind1 {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("index", help="index one repo into the store")
    p.add_argument("repo")
    p.add_argument("--db", default=_DEFAULT_DB)
    p.add_argument("--slug", default=None)
    p.add_argument("--language", "-l", default="auto")
    p.add_argument("--fill-gaps", action="store_true", dest="fill_gaps",
                   help="after indexing, LLM-resolve the sites the parsers could not (grounded)")
    p.add_argument("--stats", action="store_true",
                   help="report how long each indexing step took")
    p.add_argument("--skip-manifest-check", action="store_true", dest="skip_manifest_check",
                   help="index even if the manifest is invalid (it is validated first by "
                        "default, because a bad manifest builds a wrong graph silently)")
    _llm_args(p, with_embed=False)
    p.set_defaults(func=_cmd_index)

    p = sub.add_parser("index-all", help="index every service repo under a directory")
    p.add_argument("dir")
    p.add_argument("--db", default=_DEFAULT_DB)
    p.add_argument("--language", "-l", default="auto")
    p.add_argument("--fill-gaps", action="store_true", dest="fill_gaps",
                   help="after indexing each repo, LLM-resolve the sites the parsers could not")
    p.add_argument("--jobs", "-j", type=int, default=1, metavar="N",
                   help="index N repositories at once. Most of the time is spent waiting on "
                        "external indexer processes, so this scales well past the core count")
    p.add_argument("--skip-manifest-check", action="store_true", dest="skip_manifest_check",
                   help="sweep even if some manifest is invalid")
    _llm_args(p, with_embed=False)
    p.set_defaults(func=_cmd_index_all)

    p = sub.add_parser("check", help="validate repository manifests without indexing")
    p.add_argument("path", help="a repository, or a directory of them with --all")
    p.add_argument("--all", action="store_true",
                   help="check every repository directly under the given directory")
    p.set_defaults(func=_cmd_check)

    p = sub.add_parser("resolve", help="(re)compute cross-repo service->service edges")
    p.add_argument("--db", default=_DEFAULT_DB)
    p.set_defaults(func=_cmd_resolve)

    p = sub.add_parser("forget", help="remove a repository, service or library from the index")
    p.add_argument("name", nargs="+",
                   help="service or library slug, or a repository as get_index_info reports it")
    p.add_argument("--db", default=_DEFAULT_DB)
    p.add_argument("--yes", "-y", action="store_true", help="skip the confirmation")
    p.set_defaults(func=_cmd_forget)

    p = sub.add_parser("export-graph", help="render the service mesh to a self-contained HTML file")
    p.add_argument("--db", default=_DEFAULT_DB)
    p.add_argument("--output", "-o", default="mind1-graph.html")
    p.set_defaults(func=_cmd_export_graph)

    p = sub.add_parser("enrich", help="optional LLM tier: summaries + embeddings, or gap-filling (opt-in)")
    p.add_argument("--db", default=_DEFAULT_DB)
    _llm_args(p, with_embed=True)
    p.add_argument("--kinds", default="interface,service,library",
                   help="comma list of: interface, service, library "
                        "(summaries+embeddings), "
                        "guidance (embed authored rules; no LLM), "
                        "gaps (LLM-resolve sites the parsers could not; grounded, no embeddings)")
    p.add_argument("--service", default="",
                   help="limit to one service or library slug, for every kind")
    p.add_argument("--jobs", "-j", type=int, default=1, metavar="N",
                   help="summarise N objects at once. For a remote provider most of the "
                        "time per object is a round trip, so this scales well; for a local "
                        "model one request already saturates the hardware, so leave it at 1")
    p.set_defaults(func=_cmd_enrich)

    p = sub.add_parser("doctor", help="check this machine can index, and that a repo can be")
    p.add_argument("repo", nargs="?", default=None,
                   help="optional repo to check for indexability")
    p.add_argument("--base-url", default="", dest="base_url")
    p.set_defaults(func=_cmd_doctor)

    p = sub.add_parser("serve", help="run the MCP server over the store (stdio, or --http)")
    p.add_argument("--db", default=_DEFAULT_DB)
    p.add_argument("--http", action="store_true",
                   help="serve over streamable-HTTP for a shared/remote deployment "
                        "instead of stdio. Opens the index read-only and requires a "
                        "shared bearer token.")
    p.add_argument("--host", default="127.0.0.1",
                   help="with --http: bind address (default loopback; use 0.0.0.0 to "
                        "accept connections from other machines)")
    p.add_argument("--port", type=int, default=8081, help="with --http: bind port")
    p.add_argument("--token-env", default="MIND1_TOKEN", dest="token_env",
                   help="with --http: env var holding the shared bearer token")
    p.add_argument("--insecure", action="store_true",
                   help="with --http: serve with NO authentication. Local trials only.")
    p.add_argument("--allowed-host", action="append", default=[], metavar="HOST",
                   help="with --http: accept only these Host headers (repeatable). "
                        "Off by default when binding a non-loopback address, where the "
                        "bearer token is the control and Host validation guards nothing.")
    p.add_argument("--embed-model", default="", dest="embed_model",
                   help="enable semantic discover_* (use the SAME model you enriched with)")
    p.add_argument("--embed-provider", default="ollama", dest="embed_provider")
    p.add_argument("--base-url", default="", dest="base_url")
    p.add_argument("--api-key-env", default="OPENAI_API_KEY", dest="api_key_env")
    p.add_argument("--pins-dir", default=None, dest="pins_dir",
                   help="with --http: where pinned snapshots are kept (default: a pins/ "
                        "directory next to --db, so the same volume holds both)")
    p.set_defaults(func=_cmd_serve)

    # Shared by every pin command so --url/--token work after the subcommand, where people
    # type them.
    conn = argparse.ArgumentParser(add_help=False)
    _pin_args(conn)

    p = sub.add_parser("stats", help="what the server was asked to do (needs $MIND1_USAGE)")
    p.add_argument("--db", default=_DEFAULT_DB, help="the index whose usage to report")
    p.add_argument("--days", type=int, default=USAGE_DAYS, metavar="N",
                   help=f"whole local days to cover (default {USAGE_DAYS})")
    p.add_argument("--utc", action="store_true", help="bucket days by UTC, not local time")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=_cmd_stats)

    p = sub.add_parser("pin", help="freeze the served index as a named, expiring snapshot")
    pin_sub = p.add_subparsers(dest="pin_cmd", required=True)
    # Deliberately no duration option on create: the server decides how long a pin lives.
    q = pin_sub.add_parser("create", parents=[conn], help="pin the index as it is now")
    q.add_argument("--as", required=True, dest="alias", metavar="ALIAS")
    q.add_argument("--reason", default="")
    q.add_argument("--owner", default=None, help="a label only (default: your user name)")
    q.set_defaults(func=_cmd_pin_create)
    q = pin_sub.add_parser("list", parents=[conn], help="list pins")
    q.set_defaults(func=_cmd_pin_list)
    q = pin_sub.add_parser("extend", parents=[conn],
                           help="add days to a pin (the server caps each extension)")
    q.add_argument("alias")
    q.add_argument("--days", type=int, required=True)
    q.set_defaults(func=_cmd_pin_extend)
    q = pin_sub.add_parser("delete", parents=[conn], help="remove a pin")
    q.add_argument("alias")
    q.set_defaults(func=_cmd_pin_delete)

    p = sub.add_parser("unpin", parents=[conn], help="remove a pin (same as `pin delete`)")
    p.add_argument("alias")
    p.set_defaults(func=_cmd_pin_delete)

    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
