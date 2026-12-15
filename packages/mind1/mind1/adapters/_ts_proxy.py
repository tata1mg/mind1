"""Proxy mounts in a Node BFF — the dependency a UI server states by forwarding to it.

A very common shape for an admin UI or BFF is one proxy per downstream service:

    import proxy = require('express-http-proxy');
    export function notificationProxy() {
      return proxy(config.base_notification_url, { ... });
    }

`proxy(...)` is not a verb call and has no receiver, so the outbound extractor's two
shapes do not match it and the call was dropped before anything else ran. A BFF built this
way therefore had almost no outbound calls mind1 could see, and the edges that survived
were whatever generic paths happened to match.

Only the packages below are recognised, by their import, not by the local name a file
gives them. A function called `proxy` that came from somewhere else is not this, and
matching on the name alone would make every such function an outbound call.
"""
from __future__ import annotations

import re

#: npm packages whose default (or named) export forwards a request to another host.
PROXY_PACKAGES = frozenset((
    "express-http-proxy",
    "http-proxy-middleware",
    "express-request-proxy",
    "fastify-http-proxy",
    "@fastify/http-proxy",
))

# `import proxy = require('pkg')`, `const proxy = require('pkg')`, `import proxy from 'pkg'`
_DEFAULT = re.compile(
    r"""(?:import|const|let|var)\s+(\w+)\s*(?:=\s*require\(|from\s+)['"]([^'"]+)['"]""")
# `import { createProxyMiddleware as mw, foo } from 'pkg'`
_NAMED = re.compile(r"""import\s*\{([^}]*)\}\s*from\s*['"]([^'"]+)['"]""")


def proxy_bindings(text: str) -> set[str]:
    """Local names in this file that refer to a proxy factory, lowercased.

    Resolved per file rather than globally: the binding is only a proxy because of where
    it was imported from, and two files may use the same name for different things.
    """
    out: set[str] = set()
    for m in _DEFAULT.finditer(text):
        if m.group(2) in PROXY_PACKAGES:
            out.add(m.group(1).lower())
    for m in _NAMED.finditer(text):
        if m.group(2) not in PROXY_PACKAGES:
            continue
        for part in m.group(1).split(","):
            # `createProxyMiddleware as mw` binds `mw`; a bare name binds itself.
            name = part.split(" as ")[-1].strip() if " as " in part else part.strip()
            if name:
                out.add(name.lower())
    return out


def host_key_of(expr: str) -> str:
    """The config key a proxy target expression reads, e.g. `config.base_notification_url`.

    Returned as a dotted key so it reaches the same resolvers a config binding does. The
    leading accessor is dropped: `config` and `serverConfig` name where the value lives,
    not what it addresses.
    """
    parts = [p.strip() for p in (expr or "").split(".") if p.strip()]
    if len(parts) < 2:
        return ""
    if not all(re.fullmatch(r"\w+", p) for p in parts):
        return ""
    return ".".join(parts[1:])
