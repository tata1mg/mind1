"""TypeScript outbound-call extraction — axios / fetch / HTTP-client calls.

Catches `<x>.<verb>('url' | `url`)` (axios, http clients) and `fetch('url', {...})`. Keeps
the request path (join key) and, for literal URLs, the host (a corroborating hint).
"""
from __future__ import annotations

from pathlib import Path

from ._ts import _HTTP_VERBS, Call, iter_calls, iter_ts_files
from ._ts_proxy import host_key_of, proxy_bindings
from .base import SkippedSite, snippet_of
from .outbound import _CLIENT_HINTS, OutboundCall, _is_path_like, _url_to_path


def _looks_http(call: Call) -> bool:
    """Bound the noise: `map.get(key)` is not a request. Count it when awaited, given an
    options object, a bare fetch(), or a client-looking receiver."""
    if call.awaited or call.has_object_arg or call.obj is None:
        return True
    return any(h in call.obj.lower() for h in _CLIENT_HINTS) or call.obj.lower() == "axios"


def _unknown_client(call: Call, proxies: set[str]) -> bool:
    """Whether an unrecognised call shape is worth recording rather than dropping.

    Far narrower than `_looks_http`, and the bar is an IMPORT rather than a name. That
    matters: a call whose shape mind1 already knows is HTTP can afford a loose gate on the
    URL, but every file is full of ordinary function calls, so a loose gate here records
    the file rather than its requests.

    `_CLIENT_HINTS` was tried as the gate and measured on one private fleet's admin UI: 31
    real proxy mounts and 278 records of `response(...)`, `errorToShow(...)` and
    `error?.response?.data` — the hints match as substrings, and identifiers containing
    `api` or `request` are everywhere in a UI. Handing that to the LLM tier costs money to
    be told what we already knew.
    """
    if call.arg1_is_handler:
        return False                      # a route registration, not a request
    return (call.obj or call.verb or "").lower() in proxies


def discover_outbound(repo: Path, skipped: list[SkippedSite] | None = None) -> list[OutboundCall]:
    repo = Path(repo)
    out: list[OutboundCall] = []
    for p in iter_ts_files(repo):
        rel = p.relative_to(repo).as_posix()
        lines = None
        proxies = proxy_bindings(p.read_text(encoding="utf-8", errors="replace"))
        for call in iter_calls(p):
            is_verb = call.verb in _HTTP_VERBS and call.obj is not None
            is_fetch = call.verb == "fetch" and call.obj is None
            if not (is_verb or is_fetch):
                # An unfamiliar SHAPE used to be dropped here, before the skipped-site
                # record below. That made an unknown idiom invisible rather than merely
                # unresolved, which is backwards: the calls most likely to need the
                # fallback tier were the only ones that never reached it, and the run
                # reported nothing skipped, so the gap did not show up in any count.
                if skipped is not None and call.arg0_expr and _unknown_client(call, proxies):
                    if lines is None:
                        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                    # A proxy mount is named apart from the rest. It is not an unreadable
                    # URL but a whole-service forward, and the key it reads is the only
                    # thing naming the target, so it is worth more to whatever reads this
                    # than "we could not parse an argument".
                    is_proxy = (call.obj or call.verb or "").lower() in proxies
                    skipped.append(SkippedSite(
                        kind="outbound",
                        reason="proxy-mount" if is_proxy else "unrecognised-call-shape",
                        file=rel, line=call.line,
                        expr=(host_key_of(call.arg0_expr) or call.arg0_expr) if is_proxy
                             else call.arg0_expr,
                        snippet=snippet_of(lines, call.line, call.end_line),
                        names=call.arg0_names, method=""))
                continue
            url = call.arg0
            if not url or not _is_path_like(url):
                # non-string first arg, or a template whose prefix is interpolated
                dynamic = call.arg0_expr or (url and "{}" in url)
                if skipped is not None and dynamic and not call.arg1_is_handler and _looks_http(call):
                    if lines is None:
                        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                    skipped.append(SkippedSite(
                        kind="outbound", reason="non-literal-url", file=rel, line=call.line,
                        expr=call.arg0_expr or f"`{url}`",
                        snippet=snippet_of(lines, call.line, call.end_line),
                        names=call.arg0_names,
                        method="GET" if is_fetch else call.verb.upper()))
                continue
            path, host = _url_to_path(url)
            verb = "GET" if is_fetch else call.verb.upper()  # fetch default method is GET
            out.append(OutboundCall(verb, path, host, f"{rel}:{call.line}"))
    # de-dup identical (verb, path)
    seen, uniq = set(), []
    for c in out:
        key = (c.verb, c.path)
        if key not in seen:
            seen.add(key)
            uniq.append(c)
    return uniq
