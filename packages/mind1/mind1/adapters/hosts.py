"""Service addresses declared in configuration — the symmetric case to `config_channels`.

Twelve-factor apps keep the address of every service they call in config or env, under
keys like `ORDERS_HOST`, `PAYMENTS_BASE_URL`, `AUTH_SERVICE_ENDPOINT`. That convention is
not one organisation's habit: Kubernetes service DNS, docker-compose service names, Consul
and `.env` files all express "where service X lives" this way. Extracting those bindings is
therefore generic, and is exactly what the messaging adapter already does for queue names.

What is NOT generic is deciding WHICH service a given host string denotes. `orders-svc`,
`orders.prod.svc.cluster.local` and `internal-lb-7.example.com` may all mean the `orders`
service, and only the last one needs local knowledge. So resolution is pluggable:

    1. ManifestResolver      — explicit `hosts:` mappings in mind1.yaml (zero code)
    2. KubernetesDNSResolver — <service>.<ns>.svc.cluster.local and friends
    3. SlugMatchResolver     — the host names a fleet service (the common default)

Resolvers are tried in order and the first hit wins. Register your own by appending to
`HOST_RESOLVERS`; nothing in the core needs to change.

A config-declared address is evidence of INTENT to call, not proof of a call — a config may
list a host nobody uses. Edges from this source are therefore emitted at `config`
confidence, and upgraded when an observed request path corroborates them.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import Optional, Protocol, runtime_checkable

from ._walk import ALWAYS_EXCLUDE, _excluded, load_ignore_file

_SKIP = {".git", ".venv", "venv", "env", "node_modules", "__pycache__", "dist", "build",
         "vendor", ".context", "tests", "test"}
_CONFIG_GLOBS = ("config*.json", "config*.yaml", "config*.yml", "settings*.json",
                 "settings*.yaml", "settings*.yml", ".env*", "*.env")

# A key that names somewhere to send requests.
_HOST_KEY = re.compile(r"(^|_)(HOST|HOSTNAME|URL|URI|ENDPOINT|BASE_URL|BASE_URI|ADDR|ADDRESS|SERVER)$", re.I)
#: The same words with NOTHING in front of them, so the key carries no service name.
_BARE_HOST_KEY = re.compile(r"^(BASE_)?(HOST|HOSTNAME|URL|URI|ENDPOINT|ADDR|ADDRESS|SERVER)$", re.I)
#: A datastore's address is not a service call. These appear as `DB.ORDERS_DB.MASTER_HOST`
#: and the middle segment names the database, so the key-name resolver would read it as the
#: service of the same name and invent an HTTP edge to it.
_DATASTORE_SEG = re.compile(
    r"(^|_)(DB|DATABASE|DATABASES|DATASOURCE|REPLICA|MASTER|SLAVE|REDIS|CACHE|MEMCACHE|"
    r"MONGO|POSTGRES|POSTGRESQL|MYSQL|MARIADB|ELASTIC|ELASTICSEARCH|CLICKHOUSE|CASSANDRA|"
    r"KAFKA|RABBIT|RABBITMQ|AMQP|ZOOKEEPER|SOLR|NEO4J|INFLUX)($|_)", re.I)
#: A blank value is weaker evidence than a filled one, so it is held to a narrower set of
#: key endings. `ADDRESS` is excluded on purpose: a postal address, a wallet address and a
#: CSV column are all called that, and with no value to sanity-check against there is
#: nothing to tell them apart from a host.
_PLACEHOLDER_KEY = re.compile(r"(^|_)(HOST|HOSTNAME|URL|URI|ENDPOINT|BASE_URL|BASE_URI)$", re.I)
# Public suffixes we will never treat as a fleet service.
_THIRD_PARTY = re.compile(
    r"(amazonaws\.com|googleapis\.com|google\.com|stripe\.com|twilio\.com|sentry\.io|"
    r"datadoghq\.com|slack\.com|github\.com|facebook\.com|cloudfront\.net|akamai)", re.I)

# An unsubstituted template expression: `{{ env }}`, `{% if %}`, `< env_name >`.
_TEMPLATE_EXPR = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|<[^>]*>")
# A word written where an address belongs, meaning "fill this in".
_DUMMY = re.compile(r"^(dummy|changeme|change[-_]me|todo|fixme|x{2,}|placeholder|example|"
                    r"none|null|na|tbd|(your|some|my)[-_].*)$", re.I)


# `scheme://user:password@host` — the standard way a connection string carries a secret,
# and the reason a DATABASE_URL or AMQP_URL cannot be stored as written.
_USERINFO = re.compile(r"(?P<scheme>[a-z][a-z0-9+.\-]*://)[^/@\s]*@", re.I)
# A value that is mostly opaque characters is a token, whatever the key is called.
_OPAQUE = re.compile(r"^[A-Za-z0-9+/_\-]{24,}={0,2}$")


def redact(value: str) -> str:
    """A config value safe to keep.

    mind1 reads config to learn which services talk to which, and the useful part of
    `postgres://admin:hunter2@db.internal:5432/orders` is `db.internal:5432`. The credential
    in the middle is incidental, and an index is meant to be shared: the deployment guide
    says to copy the database file around, and the benchmark publishes what it contains. So
    the value is stored with the secret removed rather than trusting that no one looks.
    """
    if not value:
        return value
    cleaned = _USERINFO.sub(lambda m: m.group("scheme"), value)
    if _OPAQUE.match(cleaned.strip()):
        return "[redacted]"
    return cleaned


@dataclass
class HostBinding:
    """One `<key> = <address>` pair found in a repo's configuration."""
    key: str            # dotted key path, e.g. "SERVICES.ORDERS.HOST"
    value: str          # address with any credential removed, e.g. "http://orders-svc:8080"
    file: str = ""      # repo-relative config file
    host: str = ""      # bare hostname
    port: str = ""      # port, when the address carries one
    #: The host names nothing, so only `key` can identify the target. See `is_placeholder`.
    placeholder: bool = False

    def __post_init__(self):
        # Parse host and port from the value as written, then keep only the redacted form.
        # Doing it in this order means a credentialled URL still resolves to the right
        # service while the credential never reaches the store.
        if not self.host:
            self.host = bare_host(self.value)
        if not self.port:
            self.port = bare_port(self.value)
        self.placeholder = is_placeholder(self.host)
        self.value = redact(self.value)


@dataclass
class ResolveContext:
    """Fleet-level facts a resolver may consult.

    Resolvers get the whole binding (key, value, host, port) rather than a bare hostname,
    because the signal is not always in the host: a dev config says `localhost:9402` and the
    PORT is what identifies the service, while `NOTIFICATION_SERVICE.HOST` carries it in the
    key.
    """
    slugs: set          # service slugs in the fleet
    declared: dict = field(default_factory=dict)   # manifest `hosts:` mappings
    ports: dict = field(default_factory=dict)      # "9402" -> slug, from each service's config
    aliases: dict = field(default_factory=dict)    # "notification_core" -> slug
    #: Ports more than one service listens on, so they identify none of them.
    ambiguous_ports: set = field(default_factory=set)


_LOOPBACK = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}


def bare_port(value: str) -> str:
    m = re.search(r":(\d{2,5})(?:[/?#]|$)", (value or "").strip())
    return m.group(1) if m else ""


def bare_host(value: str) -> str:
    """`http://orders-svc:8080/v1` -> `orders-svc`."""
    v = (value or "").strip()
    v = re.sub(r"^[a-z][a-z0-9+.\-]*://", "", v, flags=re.I)
    v = v.split("/")[0].split("?")[0]
    v = v.split("@")[-1]
    return v.split(":")[0].strip().lower()


def slugish(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")


def is_placeholder(host: str) -> bool:
    """Whether a host carries no address at all, so only the key can identify the target.

    Repositories ship example and template configs, and those values are written to be
    replaced: `localhost`, `DUMMY`, `payments service host`, `< env_name >`. Reading one as
    an address is how a config key that names its target exactly ends up resolved by
    something else entirely.

    Template expressions are removed before judging, because a templated address is often
    still informative: `orders.{{ env }}.svc.cluster.local` names `orders` in the part that
    was not templated, and the k8s resolver reads it correctly. Only what survives the
    substitution markers is considered.
    """
    bare = _TEMPLATE_EXPR.sub("", host or "").strip(" .-_")
    if not bare or bare in _LOOPBACK:
        return True
    if re.search(r"\s", bare):          # prose, e.g. "payments service host"
        return True
    return "." not in bare and bool(_DUMMY.match(bare))


# --- resolvers -------------------------------------------------------------
@runtime_checkable
class HostResolver(Protocol):
    name: str
    def resolve(self, binding: "HostBinding", ctx: "ResolveContext") -> Optional[str]: ...


class ManifestResolver:
    """Explicit mappings from a repo's `mind1.yaml`:

        hosts:
          internal-lb-7.example.com: orders
          "*.payments.internal": payments

    The escape hatch for addresses no heuristic could resolve, and the reason a team never
    has to patch mind1 to describe their own naming.
    """
    name = "manifest"

    def resolve(self, binding, ctx):
        host = binding.host
        if host in ctx.declared:
            return ctx.declared[host]
        for pattern, svc in ctx.declared.items():
            if "*" in pattern and re.fullmatch(re.escape(pattern).replace(r"\*", ".*"), host):
                return svc
        return None


class KubernetesDNSResolver:
    """`orders.default.svc.cluster.local` / `orders.default` -> `orders`."""
    name = "k8s-dns"

    def resolve(self, binding, ctx):
        host = binding.host
        if ".svc" not in host and not host.endswith(".cluster.local"):
            return None
        return _match_slug(host.split(".")[0], ctx.slugs)


class SlugMatchResolver:
    """The host names a service in the fleet: `orders-svc`, `orders_service:8080`, `orders`.

    Deliberately conservative — never matches a known third-party domain, and requires the
    slug to appear as whole tokens, so `orders` does not match `reorders-legacy`.
    """
    name = "slug-match"

    def resolve(self, binding, ctx):
        if _THIRD_PARTY.search(binding.host):
            return None
        hit = _match_slug(binding.host, ctx.slugs)
        if hit:
            return hit
        # A deployment alias is a name callers address a service by, so it belongs here as
        # much as a slug does. Checked second: a real slug is never overridden by one.
        alias = _match_slug(binding.host, set(ctx.aliases))
        return ctx.aliases.get(alias) if alias else None


class PortResolver:
    """`http://localhost:9402` -> the service whose own config declares `PORT: 9402`.

    Development and docker-compose configurations address peers on loopback, so the hostname
    carries no information but the port identifies the service exactly. Only applied to
    loopback addresses: on a real hostname the host itself is the better signal, and a port
    like 8080 is shared by everything.

    "Exactly" holds only while the port is unique. `identity.port` is the port a service
    LISTENS on and `binding.port` is the port a caller DIALS, and equating them is sound
    only when one service owns the number. Fleets reuse ports across services, and a tie
    broken by name order is a guess wearing a label. A shared port is therefore declined
    outright, which lets `KeyNameResolver` read the key instead.
    """
    name = "port"

    def resolve(self, binding, ctx):
        if binding.host not in _LOOPBACK or not binding.port:
            return None
        if binding.port in ctx.ambiguous_ports:
            return None
        return ctx.ports.get(binding.port)


class KeyNameResolver:
    """`NOTIFICATION_SERVICE.HOST = localhost:9402` -> the service called that.

    When the value is uninformative the KEY often names the target. Matched against both
    fleet slugs and the names services declare for themselves in their own config.

    Applies to any host that names nothing, not only loopback: an example config saying
    `DUMMY` or `payments service host` is as uninformative as `localhost`, and the key
    beside it is just as likely to be right.
    """
    name = "key-name"

    def resolve(self, binding, ctx):
        if binding.host and not is_placeholder(binding.host):
            return None          # a real host is better evidence than a key name
        segments = binding.key.split(".")
        for i, seg in enumerate(reversed(segments)):
            # A datastore segment anywhere stops the walk. `DB.ORDERS_DB.MASTER_HOST` is
            # a database address, and reading `DB` or `ORDERS_DB` as a service name turns
            # one into an HTTP edge that nothing in the fleet makes.
            if _DATASTORE_SEG.search(seg):
                return None
            token = re.sub(r"(?i)_?(HOST|HOSTNAME|URL|URI|ENDPOINT|BASE_URL|BASE_URI|ADDR|ADDRESS|SERVER)$", "", seg)
            if not token:
                continue
            # Partial matching is allowed on the LEAF only. The leaf is the key that names
            # the address; an ancestor names the group it sits in, and groups are called
            # things like `SUPPLIER` and `CONSTANTS` that extend some slug or other on any
            # large fleet. Requiring the full name there costs nothing and stops the
            # resolver reading a section heading as a dependency.
            hit = ctx.aliases.get(slugish(token)) or _match_slug(token, ctx.slugs,
                                                                 partial=(i == 0))
            if hit:
                return hit
        return None


#: Leading words that name no service. Deliberately tiny: every entry here is a token the
#: anchor will step over, and each one is a chance to match the wrong service.
_GENERIC_PREFIXES = frozenset(("base", "api", "svc", "service", "host", "url", "endpoint"))


def _match_slug(host: str, slugs, partial: bool = True) -> Optional[str]:
    """The slug must appear as a CONTIGUOUS run of tokens starting at the first one.

    Anchoring matters for precision. `USER_GENERATED_CONTENT_SERVICE` contains the tokens
    of `content_service` contiguously, but it names a different service — the tokens are not
    at the start, so it is rejected. `orders-svc` and `orders-service:8080` still match,
    because a service's address begins with its name.
    """
    tokens = [t for t in re.split(r"[^a-z0-9]+", (host or "").lower()) if t]
    if not tokens:
        return None
    # The anchor may start after a leading word that carries no identity. `base_orders_url`
    # is a widespread way to name a peer's address and the `base` is pure noise, but the
    # anchor read it as the first token of the name and rejected every such key. Only a
    # closed set is skipped, and only from the front, so the precision the anchor buys is
    # unchanged: `user_generated_content_service` still does not match `content_service`,
    # because `user` is not in the set.
    starts = [tokens]
    if len(tokens) > 1 and tokens[0] in _GENERIC_PREFIXES:
        starts.append(tokens[1:])
    best = None
    for toks in starts:
        for slug in slugs:
            s = slugish(slug)
            parts = [p for p in s.split("-") if p]
            if not parts or len(parts) > len(toks):
                continue
            if toks[:len(parts)] == parts and (best is None or len(s) > len(slugish(best))):
                best = slug      # prefer the most specific match
        if best is not None:
            return best          # a match without skipping is better evidence than one with
    if best is not None:
        return best
    if not partial:
        return None
    # The other direction: the key names the service with its trailing words left off.
    # `base_notifications_url` addresses `notifications_core`, and no amount of anchoring
    # finds a `core` that the key never wrote. Accepted ONLY when exactly one slug extends
    # it, so the moment a fleet gains a second `notification_*` this stops answering rather
    # than starts guessing. A single token is required to match a slug's first part
    # exactly, which is what keeps `order` off `orders`.
    for toks in starts:
        # What is left after skipping must name something. `base_api_url` reduces to `api`,
        # which extends any service whose name happens to start that way; answering it
        # would be picking one at random and calling it evidence.
        if all(t in _GENERIC_PREFIXES for t in toks):
            continue
        hits = []
        for slug in slugs:
            parts = [p for p in slugish(slug).split("-") if p]
            if len(parts) > len(toks) and parts[:len(toks)] == toks:
                hits.append(slug)
        if len(hits) == 1:
            return hits[0]
        if hits:
            return None          # ambiguous: several services extend this key
    return None


# Tried in order; first hit wins. Append your own — the core never changes.
HOST_RESOLVERS: list = [
    ManifestResolver(), KubernetesDNSResolver(), SlugMatchResolver(),
    PortResolver(), KeyNameResolver(),
]


def resolve_host(binding, ctx) -> Optional[str]:
    if isinstance(binding, str):                       # convenience for callers/tests
        binding = HostBinding(key="", value=binding)
    for r in HOST_RESOLVERS:
        hit = r.resolve(binding, ctx)
        if hit:
            return hit
    return None


# --- extraction ------------------------------------------------------------
def _flatten(obj, prefix: str = ""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _flatten(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _flatten(v, f"{prefix}[{i}]")
    else:
        yield prefix, obj


def _load(p: Path):
    text = p.read_text(encoding="utf-8", errors="replace")
    if p.suffix == ".json":
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None
    if p.suffix in (".yaml", ".yml"):
        try:
            import yaml
            return yaml.safe_load(text)
        except Exception:  # noqa: BLE001
            return None
    out = {}
    for line in text.splitlines():
        m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[=:]\s*['\"]?([^'\"#\n]+?)['\"]?\s*(#.*)?$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out or None


def _config_files(repo: Path, max_parts: int) -> list[Path]:
    """Config files lying within `max_parts` path segments of the repo root.

    Walks once, pruning skipped directories as it descends, rather than globbing the whole
    tree per pattern and discarding the misses afterwards. `rglob` cannot be pruned, so on
    a repo with a virtualenv or node_modules in the working tree the old approach visited
    thousands of files, once for each of eight patterns, to find a handful of configs. That
    cost scaled with what happened to be checked out rather than with the project.
    """
    out: list[Path] = []
    # A repo can exclude a config file from being read at all. Config is the one place
    # mind1 deliberately reads files that may hold secrets, so the escape hatch belongs
    # here more than anywhere else.
    patterns = load_ignore_file(repo)

    def walk(d: Path, depth: int) -> None:
        try:
            entries = sorted(d.iterdir())
        except OSError:
            return
        for p in entries:
            rel = p.relative_to(repo).as_posix()
            if p.is_dir():
                if (p.name not in _SKIP and depth + 1 < max_parts
                        and not _excluded(rel, p.name, patterns)):
                    walk(p, depth + 1)
            elif any(fnmatch(p.name, g) for g in _CONFIG_GLOBS):
                # ALWAYS_EXCLUDE is not applied to config: reading `.env` for `ORDERS_HOST`
                # is the point, and values are redacted on the way into HostBinding. A repo
                # that disagrees says so in .mind1ignore.
                if not _excluded(rel, p.name, tuple(patterns[len(ALWAYS_EXCLUDE):])):
                    out.append(p)

    walk(repo, 0)
    return out


def config_hosts(repo: Path) -> list[HostBinding]:
    """Every service address declared in this repo's configuration."""
    repo = Path(repo)
    seen, out = set(), []
    for p in _config_files(repo, 3):          # config lives near the root
        data = _load(p)
        if not isinstance(data, (dict, list)):
            continue
        for key, value in _flatten(data):
            leaf = key.rsplit(".", 1)[-1]
            if not isinstance(value, str):
                continue
            if not _HOST_KEY.search(leaf):
                continue
            host = bare_host(value)
            # An EMPTY value is kept, and is the whole reason `HostBinding.placeholder`
            # and `KeyNameResolver` exist. A template config whose addresses are injected
            # at deploy time names every one of its peers in a key and none of them in a
            # value; dropping those left the last resort in the resolver chain unreachable
            # for the case it was written for. On one private fleet a config of 26 address
            # keys contributed 2 bindings, the two that happened to be filled in.
            #
            # A value that is present but unreadable is still dropped: it was written to
            # say something and we could not read it, which is a different situation from
            # one deliberately left blank, and guessing from the key there would override
            # evidence rather than stand in for its absence.
            if value.strip() and not host:
                continue
            if not host and not _PLACEHOLDER_KEY.search(leaf):
                continue
            # A datastore address anywhere in the key path. Checked for blank values only:
            # a filled one carries a real host that the resolvers judge on its own merits,
            # and dropping those would lose edges that are correct today.
            if not host and any(_DATASTORE_SEG.search(seg) for seg in key.split(".")):
                continue
            # Loopback addresses are KEPT: PortResolver and KeyNameResolver exist to
            # resolve exactly those (dev/compose configs address peers on localhost).
            # A bare top-level HOST with no port is this service's own bind address. The
            # same reasoning covers a blank one, which is as likely to be this service's
            # own address as anything else when the key is not nested under a peer.
            if host in _LOOPBACK and "." not in key and not bare_port(value):
                continue
            # A blank value under a BARE address key names nothing at all: no host, and a
            # key with no service token in front of it. `URL = ""` is this service's own
            # address as often as a peer's, and the key cannot say which.
            # `"." not in key` matters: `ORDERS.HOST` is bare only in its last segment,
            # and the segment above it names the peer. Same test the loopback rule uses.
            if not host and "." not in key and _BARE_HOST_KEY.match(leaf):
                continue
            rec = (key, host)
            if rec in seen:
                continue
            seen.add(rec)
            out.append(HostBinding(key=key, value=value.strip(),
                                   file=p.relative_to(repo).as_posix()))
    return out


_SELF_PORT_KEY = re.compile(r"^(PORT|SERVER_PORT|HTTP_PORT|APP_PORT|LISTEN_PORT)$", re.I)
_SELF_NAME_KEY = re.compile(r"^(NAME|APP_NAME|SERVICE_NAME|PROJECT_NAME)$", re.I)


def service_identity(repo: Path) -> dict:
    """What a service says about ITSELF: the port it listens on and the name it calls itself.

    Peers address it by those, so they are the join keys for `PortResolver` and
    `KeyNameResolver`. Only shallow keys count — a nested `REDIS.PORT` is a dependency's
    port, not this service's.
    """
    repo = Path(repo)
    out: dict = {"port": "", "name": ""}
    for f in _config_files(repo, 2):
        data = _load(f)
        if not isinstance(data, dict):
            continue
        for k, v in data.items():
            if not isinstance(v, (str, int)):
                continue
            if not out["port"] and _SELF_PORT_KEY.match(str(k)):
                out["port"] = str(v).strip()
            if not out["name"] and _SELF_NAME_KEY.match(str(k)):
                out["name"] = str(v).strip()
    return out
