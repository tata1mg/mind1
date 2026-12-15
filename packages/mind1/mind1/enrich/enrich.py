"""Enrichment producer — LLM capability summaries + embeddings for semantic discovery.

Opt-in, off the hot path. For each interface, service and library it:
  1. builds a small grounding string + a content hash of it,
  2. skips if an enrichment with that hash already exists (gating — only new/changed work),
  3. generates a one-line summary (LLM, output-capped),
  4. embeds the summary and stores summary + vector as an enrichment overlay (source="llm").

The deterministic objects are never mutated; enrichment lives in its own table.
"""
from __future__ import annotations

import hashlib
import os
import re
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from ..codebase import codebase_of, interface_prefix, symbol_prefix
from ..store.base import KnowledgeStore, SemanticStore
from .providers import EmbeddingProvider, LLMProvider
from .repo_docs import declared

_IFACE_SYS = "You write terse, one-sentence descriptions of what an API endpoint does."
_SVC_SYS = ("You describe what a microservice is responsible for, in plain prose, for an "
            "engineer who has never seen it. Cover the distinct areas of functionality it "
            "owns. Use only what you are given; do not invent capabilities. Write "
            "continuous prose: no markdown headings, no numbered or bulleted lists, and do "
            "not quote endpoint paths back. Name the domain concepts instead.")
_LIB_SYS = ("You describe what a shared code library provides, in plain prose, for an "
            "engineer deciding whether to reuse it instead of writing their own. Cover the "
            "distinct capabilities it offers. Use only what you are given; do not invent "
            "capabilities. Write continuous prose: no markdown headings and no lists.")
#: One route family of a large service, condensed before the service itself is described.
_FAMILY_SYS = ("You describe, in one or two sentences, what one group of a service's "
               "endpoints is collectively for. Use only what you are given.")
_SYSTEM = {"interface": _IFACE_SYS, "service": _SVC_SYS, "library": _LIB_SYS}

#: Bumped when a kind's prompt changes, because the content hash is built from the facts a
#: prompt is made of and not from the prompt itself. Without this, rewording a prompt
#: changes nothing: every object still matches its stored hash, is skipped, and keeps the
#: summary the old wording produced. Per kind, so improving the service prompt does not
#: pay to regenerate every interface in the fleet.
#:
#: Version "1" contributes nothing to the hash, which is what makes that promise real: a
#: kind still on its first prompt hashes exactly as it did before versioning existed, so
#: adding this mechanism did not by itself invalidate every stored summary. On one private
#: fleet that distinction is about fifteen thousand LLM calls.
PROMPT_VERSION = {"interface": "1", "service": "3", "library": "6"}


def _version_of(kind: str) -> list[str]:
    """The version as a hash component, or nothing at all on version "1"."""
    v = PROMPT_VERSION.get(kind, "1")
    return [] if v == "1" else [v]
#: Every kind, in the order they must run: a service's prompt reads its endpoints'
#: summaries, so endpoints go first whatever order the caller listed them in.
KINDS = ("interface", "service", "library")

#: Output budget per summary, by kind.
#:
#: An endpoint is one thing and a sentence describes it. A service is not. The budget has
#: to hold every area the service owns, because the model writes them in order and a cap
#: does not truncate evenly: it drops whichever areas it had left to describe. At 350
#: tokens that was most services with more than a handful of responsibilities, and the
#: stored text ended mid-sentence. There are two orders of magnitude fewer services than
#: interfaces, so a budget this size costs a few percent of a run that is otherwise
#: entirely interfaces.
TOKENS = {
    "interface": int(os.environ.get("MIND1_SUMMARY_TOKENS_INTERFACE", "48")),
    "service": int(os.environ.get("MIND1_SUMMARY_TOKENS_SERVICE", "900")),
    # 500 was not enough to describe a large library and the answer was cut off partway
    # through, which does not show: a truncated answer is trimmed back to its last whole
    # sentence, so the stored text ends cleanly and reads as a finished description. A
    # library that exported an outbound HTTP client had it summarised away entirely, and
    # the same library at 900 names it. Same shape as the service budget, same fix.
    "library": int(os.environ.get("MIND1_SUMMARY_TOKENS_LIBRARY", "900")),
    "family": int(os.environ.get("MIND1_SUMMARY_TOKENS_FAMILY", "80")),
}
#: Hard cap on stored text, in characters, after generation. Roughly four characters per
#: token with headroom, so it bounds a runaway model without truncating a complete answer.
CHARS = {k: v * 6 for k, v in TOKENS.items()}
#: How many endpoints to describe to the service summariser.
#:
#: Which 60 matters more than the 60. Interfaces arrive in primary-key order, and an id is
#: `interface:<codebase>:<method>-<path>`, so the head of the list is sorted by HTTP method
#: and then by path. Taking it gave a large service every DELETE it had, then GETs until
#: the budget ran out, and no POST or PUT at all. `_select_covering` spreads the budget
#: across route families instead.
SVC_ENDPOINTS = int(os.environ.get("MIND1_SUMMARY_ENDPOINTS", "60"))
#: Above this many endpoints, describe each route family first and write the service
#: summary from those, rather than from a sample of raw endpoints. No sample represents a
#: surface this large, and the families are what an engineer would name anyway.
FAMILY_THRESHOLD = int(os.environ.get("MIND1_SUMMARY_FAMILY_THRESHOLD", "120"))
#: Endpoints shown when describing one family, and families described at all. Both bound
#: what one very large service can cost: a service of 1200 endpoints over 70 families would
#: otherwise be 70 extra calls.
FAMILY_ENDPOINTS = int(os.environ.get("MIND1_SUMMARY_FAMILY_ENDPOINTS", "40"))
FAMILY_LIMIT = int(os.environ.get("MIND1_SUMMARY_FAMILY_LIMIT", "40"))
#: Families named with a count in the census line, whether or not any of their endpoints
#: were shown. Cheap, and it is what stops the model claiming full coverage of a surface
#: it only saw part of.
CENSUS_LIMIT = int(os.environ.get("MIND1_SUMMARY_CENSUS", "60"))
#: How many endpoint paths ride along in the embedded text, and how long that text may be.
#:
#: Embedding cost rises with sequence length, and on a host without a GPU it rises enough
#: to matter: 60 characters embed in 0.33s on four CPU cores where 2000 take 7.9s. Measured
#: against one service's text, capping at 1500 characters cost about 5% of similarity on
#: two queries and improved a third, while the tail beyond it bought almost nothing.
#:
#: That held while summaries were short. They are not: a library summary now runs past 2500
#: characters, and at 1500 the window held about 40% of one. What fell outside was the part
#: that distinguishes libraries from each other, because a summary states the general thing
#: first and the specifics later. On one private deployment a library describing itself as
#: an HTTP server framework had that phrase at character 1155 and was ranked by the 1040
#: characters before it, which read like every other library in the fleet.
#:
#: 2500 covers a summary of that length without the cost of the long tail the original
#: measurement rejected. A deployment embedding locally on CPU should lower it, and one
#: using a hosted embedding API can raise it: the API limit is far above either number.
EMBED_PATHS = int(os.environ.get("MIND1_EMBED_PATHS", "30"))
EMBED_CHARS = int(os.environ.get("MIND1_EMBED_CHARS", "2500"))
#: Characters of that path vocabulary held back from the summary's share of the budget.
#:
#: The vocabulary used to be appended after the summary and the whole thing truncated, so
#: on any service whose summary ran past the budget it was cut off entirely: measured at
#: 3 characters of 400 surviving for one large service, and 0 for another. The paths exist
#: precisely because the prose does not contain them, so losing them silently undid the
#: reason they were collected.
EMBED_VOCAB_CHARS = int(os.environ.get("MIND1_EMBED_VOCAB_CHARS", "450"))
#: How much of a README's opening section to read. 0 turns it off, for anyone who wants the
#: index to assert nothing a human wrote by hand.
README_CHARS = int(os.environ.get("MIND1_SUMMARY_README_CHARS", "1500"))
#: Exported symbols to list when a service has no endpoints and no queues. A library's
#: public functions are its interface; without this its summary is written from a slug.
SVC_SYMBOLS = int(os.environ.get("MIND1_SUMMARY_SYMBOLS", "40"))
#: Exported symbols to list for a library. Higher than for a service, because for a library
#: they are the whole of the observed surface rather than a fallback for a missing one.
LIB_SYMBOLS = int(os.environ.get("MIND1_SUMMARY_LIB_SYMBOLS", "80"))


def _hash(*parts: str) -> str:
    return hashlib.sha1("|".join(p or "" for p in parts).encode()).hexdigest()[:16]


def _embed_version() -> str:
    """Which configuration `_embed_text` would assemble under right now.

    Not part of the content hash on purpose. A content hash covers what a summary is made
    of, and changing it means paying the model again for every object. These knobs only
    change how the already-written summary is laid out for the embedder, which costs an
    embedding call and nothing else. Keeping them apart is what makes widening the window
    a cheap operation instead of a fleet-wide re-summarise.

    Read at call time rather than at import, so a test or a run can set the environment
    and have the gate agree with what `_embed_text` will actually do.
    """
    return _hash(str(EMBED_CHARS), str(EMBED_VOCAB_CHARS), str(EMBED_PATHS))


def _iface_ground(obj) -> tuple[str, str, str]:
    """Prompt and content hash for one endpoint.

    The handler's own docstring is the best description of an endpoint that exists, it is
    written by someone who knew what the code does, and the adapter already stores it. It
    was not being passed to the summariser, so a model was inferring from a URL what a
    human had spelled out two lines above the function.
    """
    p = obj.payload
    method, path, handler = p.get("method", ""), p.get("path", ""), p.get("handler") or ""
    doc = (obj.summary or "").strip()
    lines = [f"Endpoint: {method} {path}", f"Handler: {handler}"]
    if doc:
        lines.append(f"Docstring: {doc}")
    lines.append("In one short sentence, describe what this endpoint does, naming the "
                 "domain concepts involved. Reply with only the sentence.")
    return "\n".join(lines), _hash(method, path, handler, doc), ""


#: Symbol kinds that can be part of a public API, most interesting first. A method belongs
#: to a class that is already listed, so it is the weakest signal and ranks last. An
#: `interface` is a type shape rather than behaviour, which describes data and not what the
#: code does, so it ranks below both.
_SURFACE_KINDS = ("class", "function", "interface", "method")
#: Files that declare types and contain no implementation. A repository full of these would
#: otherwise fill its whole budget with the shapes of its data.
_DECLARATION_ONLY = (".d.ts", ".pyi", ".h", ".hpp")
#: Directory names that every repository uses and that name nothing about this one. Dropped
#: so the module list carries domain vocabulary rather than layout convention.
_GENERIC_DIRS = {"src", "app", "lib", "libs", "pkg", "internal", "source", "main", "java",
                 "com", "org", "net", "index", "core", "common", "shared", "utils", "util",
                 "helpers", "scripts", "components", "pages", "views", "view", "public",
                 "static", "assets", "types", "config", "constants", "node_modules"}


def _exported(knowledge: KnowledgeStore, slug: str, limit: int) -> tuple[list[str], list[str]]:
    """(prompt lines, module names) for a repository whose public surface is its code.

    A library, a frontend or a worker with no routes has nothing in the endpoint list, and
    asking a model to describe a service from its slug alone is asking it to invent. What a
    library exposes is its exported symbols, and those are already indexed.

    Public is approximated by the convention every language shares: a leading underscore
    means private. Nothing here is specific to one ecosystem, and a wrong guess costs a line
    in a prompt rather than a wrong fact in the index.
    """
    under = getattr(knowledge, "list_objects_under", None)
    cb = codebase_of(knowledge, slug)
    syms = under(symbol_prefix(cb)) if under else []
    if not syms:
        return [], []

    def rank(o) -> tuple:
        pay = o.payload or {}
        name = pay.get("qualname") or o.name or ""
        leaf = name.rsplit(".", 1)[-1]
        kind = pay.get("kind", "")
        path = pay.get("path", "")
        return (leaf.startswith("_"),                      # private last
                path.endswith(_DECLARATION_ONLY),          # type-only files after real code
                _SURFACE_KINDS.index(kind) if kind in _SURFACE_KINDS else len(_SURFACE_KINDS),
                path.count("/"),                           # shallower is more public
                name)

    # Grouped by file and then taken one file at a time, round-robin. Ranking alone puts
    # the whole budget into whichever file happens to sort first: a store with twenty
    # near-identical action creators would describe that file and nothing else. One symbol
    # per file per pass covers the repository instead.
    by_file: dict[str, list] = {}
    for o in sorted(syms, key=rank):
        by_file.setdefault((o.payload or {}).get("path", ""), []).append(o)
    files = sorted(by_file, key=lambda f: rank(by_file[f][0]))

    seen, picked, depth = set(), [], 0
    while len(picked) < limit and any(len(by_file[f]) > depth for f in files):
        for f in files:
            if len(picked) >= limit:
                break
            if len(by_file[f]) <= depth:
                continue
            o = by_file[f][depth]
            pay = o.payload or {}
            name = pay.get("qualname") or o.name or ""
            if not name or name in seen:
                continue
            seen.add(name)
            bits = [f"  {name}"]
            if pay.get("kind"):
                bits.append(f"({pay['kind']})")
            if f:
                bits.append(f"in {f}")
            doc = (o.summary or "").strip()
            if doc:
                bits.append("— " + doc.splitlines()[0])
            picked.append(" ".join(bits))
        depth += 1
    # Directory names from the symbol paths, rather than another walk of the disk. On a
    # library these are the domain vocabulary and often the only one present. Taken at every
    # depth and ranked by how many symbols sit under them, because the interesting level
    # differs per ecosystem: a Python package names its domain at depth one and a frontend
    # does it three directories down, under src/view/pages.
    freq: dict[str, int] = {}
    for o in syms:
        for part in (o.payload or {}).get("path", "").split("/")[:-1]:
            part = part.strip().lower()
            if part and part not in _GENERIC_DIRS and not part.startswith("."):
                freq[part] = freq.get(part, 0) + 1
    mods = sorted(freq, key=lambda m: (-freq[m], m))[:25]
    return picked, mods


def _names(exported: list[str]) -> list[str]:
    """The symbol names from `_exported` lines, for a content hash.

    The lines are indented, so splitting on a single space put an empty string first and
    the hash never saw a single name: adding or removing a public function left the summary
    as it was.
    """
    return [e.split()[0] for e in exported if e.strip()]


#: Split an identifier where a reader would: `BaseAPIClient` -> `Base API Client`, and
#: `retry_with_backoff` -> `retry with backoff`. The second alternative is what keeps an
#: acronym run together, so `APIClient` does not become `A P I Client`.
_WORD_EDGE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _name_words(exported: list[str]) -> list[str]:
    """Exported names as words to search on, for the embedded text.

    A name is often the only place a capability is stated plainly. A library exporting
    `BaseAPIClient` is the best answer in a fleet to a question about HTTP clients, and
    whether it won depended entirely on whether its summary happened to use the words the
    asker typed. The name itself was in the prompt and in the index but not in the vector.

    Split rather than passed through, because an identifier is not what anyone types. The
    whole qualname is used, not its last part: `ClusterClient.get` says what it is, and
    `get` on its own says nothing. A name whose last part is private is dropped, since
    `_exported` ranks those last rather than excluding them.

    Deduplicated word by word, not name by name. A library exporting `BaseClient`,
    `ClusterClient` and `DirectClient` otherwise puts "Client" into the vector three times,
    which weights the one word that cannot tell a cache client from an HTTP one. That is
    the opposite of what this is for, and it is paid for out of the room the summary needs.
    Each distinct word earns its place once, in the order `_exported` ranked it, so the
    most public names are the ones that keep their phrasing.
    """
    out, seen = [], set()
    for name in _names(exported):
        if name.rsplit(".", 1)[-1].startswith("_"):
            continue
        for word in _WORD_EDGE.sub(" ", name.replace("_", " ").replace(".", " ")).split():
            key = word.lower()
            if key not in seen:
                seen.add(key)
                out.append(word)
    return out


def _dependents(knowledge, obj) -> list[str]:
    """Services that call or publish to this one. Derived, so it never goes stale.

    Who depends on something is strong evidence about what it is for, and it is evidence
    the service itself cannot give you: a shared library looks small from the inside and
    central from the outside.
    """
    edges_batch = getattr(knowledge, "edges_batch", None)
    if edges_batch is None:
        return []
    try:
        edges = edges_batch([obj.id], direction="in")
    except Exception:       # noqa: BLE001 - grounding must never fail a run
        return []
    return sorted({e.from_id.split(":", 1)[-1] for e in edges
                   if e.from_id.startswith("service:") and e.from_id != obj.id})[:25]


# --- which endpoints a service's summariser gets to see ---------------------
def family_of(path: str) -> str:
    """The route family a path belongs to: its first meaningful segment.

    Grouping key for both the census and the two-pass summariser. The first segment is
    what a team names a surface by, it is present on every route in every framework, and
    it is stable: a path parameter can only appear after it. A variable first segment, the
    rare `/<tenant>/...` shape, groups under itself, which is correct -- those routes do
    share a surface.
    """
    for part in (path or "").strip("/").split("/"):
        if part:
            return part
    return "/"


def _by_family(ifaces: list) -> "dict[str, list]":
    """Interfaces grouped by family, each group in the order it arrived."""
    out: dict[str, list] = {}
    for i in ifaces:
        out.setdefault(family_of((i.payload or {}).get("path", "")), []).append(i)
    return out


def _select_covering(ifaces: list, budget: int) -> list:
    """`budget` interfaces chosen to cover the service, not the first `budget` of them.

    Round-robin across groups, largest first, until the budget is spent. Every group
    contributes one endpoint before any contributes a second, and a larger group still ends
    up with more of the budget.

    The group is a family *and* a method, not a family alone. Ids sort by method and then
    path, which is the whole of the original problem: a service with hundreds of endpoints
    handed its summariser every DELETE it owned and then GETs until the budget ran out, so
    the summary described a read-only service. Spreading across families alone does not fix
    that, because the same sort applies inside each family: the reads still come first and
    still fill the quota. What a service does to a resource is half of what it is for.
    """
    if len(ifaces) <= budget:
        return list(ifaces)
    buckets: dict[tuple[str, str], list] = {}
    for i in ifaces:
        pay = i.payload or {}
        buckets.setdefault((family_of(pay.get("path", "")), pay.get("method") or ""),
                           []).append(i)
    groups = sorted(buckets.values(), key=lambda g: (-len(g), g[0].id))
    picked: list = []
    for rnd in range(max(len(g) for g in groups)):
        for g in groups:
            if rnd < len(g):
                picked.append(g[rnd])
                if len(picked) == budget:
                    return picked
    return picked


def _census(ifaces: list, limit: int) -> str:
    """`family count` for every family, as one line, or "" when there is nothing to add.

    What the prompt said before was "… and N more", which tells a model nothing it can act
    on: it knows something is missing but not what, so it describes what it was shown and
    implies that is everything. A count per family lets it name an area it has only seen
    the size of, and makes the omission visible to anyone reading the prompt back.
    """
    counts = {f: len(g) for f, g in _by_family(ifaces).items()}
    if not counts:
        return ""
    # A service whose routes all sit under one prefix still needs accounting for. Going
    # quiet here dropped it below what the old `… and N more` managed: the model was shown
    # sixty endpoints out of a hundred and told nothing about the rest.
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    shown = ", ".join(f"/{f} {n}" for f, n in ranked)
    more = len(counts) - len(ranked)
    return (f"All {len(ifaces)} endpoints by family"
            + (f" (top {len(ranked)} of {len(counts)})" if more else "")
            + f": {shown}" + (f", and {more} smaller families" if more else ""))


def _iface_line(i, summary_of) -> str:
    """One endpoint as the summariser sees it: what it is, and what it was found to do."""
    pay = i.payload or {}
    bits = [f"{pay.get('method', '')} {pay.get('path', '')}".strip()]
    if pay.get("handler"):
        bits.append(f"handler {pay['handler']}")
    said = (summary_of(i.id) if summary_of else None) or (i.summary or "")
    if said:
        bits.append(said.strip())
    return "  " + " — ".join(bits)


#: Where a `FamilyPlan`'s summaries are spliced into the prompt once they exist. The prompt
#: is built before the calls are made, so it is written with a hole in it.
FAMILIES_MARK = "<<FAMILIES>>"


class FamilyPlan:
    """LLM work that has to happen before a large service's own prompt can be written.

    Held as data rather than done on the spot because `_svc_ground` runs on the thread that
    owns the store connection, and because it runs for every service including the ones the
    content hash is about to skip. Grounding must stay free; the calls happen in
    `_summarise`, on a worker, only for services that got past the gate.
    """

    __slots__ = ("families",)

    def __init__(self, families: "list[tuple[str, list[str]]]"):
        self.families = families


def _svc_ground(obj, knowledge: KnowledgeStore, semantic=None):
    """Prompt, content hash, embedding vocabulary and any deferred LLM work, for a service.

    Enrichment runs interfaces before services, so by the time a service is summarised
    every endpoint it owns already has its own grounded one-liner. Synthesising from those
    means the model is condensing rather than inventing, which is what lets the output be
    long without becoming fiction: ask for several hundred tokens from a slug and twelve URL
    paths and a model will pad confidently with responsibilities the service does not have.

    Handler names carry meaning a path does not -- `personalised_package_abnormal_params`
    says more than `/pkd/personalised-pkg-abnormal-params` -- and outbound calls and queues
    say what the service is for in a way its own endpoints cannot.

    Above `FAMILY_THRESHOLD` endpoints no sample is a fair description, so the endpoint
    listing is replaced by a per-family one written by the model itself. That work is
    returned as a `FamilyPlan` rather than done here; see the class for why.
    """
    slug = obj.object_id
    # A prefix range, not a scan: this runs once per service, and loading every interface
    # in the fleet each time cost 155ms a service before any LLM work began.
    under = getattr(knowledge, "list_objects_under", None)
    cb = codebase_of(knowledge, slug)
    ifaces = (under(interface_prefix(cb)) if under
              else [i for i in knowledge.list_objects("interface")
                    if i.id.split(":")[1] == cb])
    summary_of = getattr(semantic, "summary_of", None)

    # The hash covers every endpoint, not the ones that happen to be shown. It used to be
    # built from the selected slice, so on a large service a change to anything outside
    # that slice left the hash identical and the service was never re-summarised.
    shape = [f"{(i.payload or {}).get('path', '')}:"
             f"{((summary_of(i.id) if summary_of else None) or i.summary or '')[:40]}"
             for i in ifaces]

    plan = None
    lines: list[str] = []
    if len(ifaces) > FAMILY_THRESHOLD:
        groups = sorted(_by_family(ifaces).items(), key=lambda kv: (-len(kv[1]), kv[0]))
        plan = FamilyPlan([(f, [_iface_line(i, summary_of) for i in g[:FAMILY_ENDPOINTS]])
                           for f, g in groups[:FAMILY_LIMIT]])
    else:
        lines = [_iface_line(i, summary_of)
                 for i in _select_covering(ifaces, SVC_ENDPOINTS)]

    outbound = sorted({o.get("host") or o.get("path", "")
                       for o in (obj.payload.get("outbound") or [])})[:20]
    queues = sorted({i.payload.get("path", "") for i in ifaces
                     if i.payload.get("type") == "event"})[:20]

    # What a repository says about itself, kept separate from what was extracted from it.
    claims, claims_hash = declared(obj.payload.get("root", ""), README_CHARS)

    # The public surface is whatever this thing exposes, and routes are only one form of
    # it. A library exposes exported symbols, a worker exposes queue handlers. Falling back
    # rather than printing "(none discovered)" is what stops a model inventing a service
    # from its slug.
    exported, modules = ([], [])
    if not ifaces and not queues:
        exported, modules = _exported(knowledge, slug, SVC_SYMBOLS)

    prompt = [f"Service: {slug}"]
    if claims:
        prompt += [""] + claims
    prompt += ["", "Observed surface, extracted from source this run:"]
    if plan is not None:
        prompt += ["", f"It exposes {len(ifaces)} endpoints, in these groups:",
                   FAMILIES_MARK]
    elif lines:
        prompt += ["", "Endpoints it exposes:"] + lines
    census = _census(ifaces, CENSUS_LIMIT)
    if census and (plan is not None or len(ifaces) > len(lines)):
        prompt += ["", census]
    if queues:
        prompt += ["", "Message channels: " + ", ".join(queues)]
    if exported:
        prompt += ["", "It exposes no endpoints. Its public surface is the code it "
                       "exports:"] + exported
    if modules:
        prompt += ["", "Top-level modules: " + ", ".join(modules)]
    if not ifaces and not queues and not exported:
        prompt += ["", "  (nothing discovered)"]
    if outbound:
        prompt += ["", "It calls out to: " + ", ".join(outbound)]
    dependents = _dependents(knowledge, obj)
    if dependents:
        prompt += ["", "Depended on by: " + ", ".join(dependents)]
    prompt += ["",
               "Open with one sentence saying what kind of service this is and which "
               "business domain it serves, in terms that would tell it apart from another "
               "service doing similar work in a neighbouring domain. Then describe what "
               "this service is responsible for. Cover every area of "
               "functionality above, including the ones listed only as a family and a "
               "count, and give the later ones as much attention as the first. Name the "
               "domain concepts an engineer would search for. Continuous prose: no "
               "headings, no numbered or bulleted lists, no preamble, no closing summary, "
               "and do not quote endpoint paths back. Nothing that is not supported by "
               "what you were given. Where the declared purpose and the observed surface "
               "disagree, follow the observed surface."]
    # Endpoint paths are vocabulary a summary will not fully contain, and they are what a
    # query like "payment refunds" actually matches on. Carried separately so they reach
    # the vector without being shown to a reader. Selected for coverage for the same reason
    # the prompt is: the head of the list is one corner of the service. With no endpoints,
    # the module names play the same role.
    vocab = (" ".join((i.payload or {}).get("path", "")
                      for i in _select_covering(ifaces, EMBED_PATHS))
             or " ".join(modules))
    # claims_hash is in the hash so that editing a README re-summarises that one service.
    return ("\n".join(prompt),
            _hash(*_version_of("service"), slug, *sorted(shape), *outbound, *queues,
                  *dependents, *_names(exported), claims_hash),
            vocab, plan)


def _lib_ground(obj, knowledge: KnowledgeStore) -> tuple[str, str, str]:
    """Prompt and content hash for one library.

    A library has no endpoints, queues or outbound calls, so it is described by what it
    exports, next to what its README and manifest claim it is for. Both come from the same
    helpers the service prompt uses for a service with no routes; only the framing differs,
    because the reader is deciding whether to reuse this code, not whether to call it.
    """
    slug = obj.object_id
    claims, claims_hash = declared(obj.payload.get("root", ""), README_CHARS)
    exported, modules = _exported(knowledge, slug, LIB_SYMBOLS)

    prompt = [f"Library: {slug}"]
    if claims:
        prompt += [""] + claims
    prompt += ["", "Observed surface, extracted from source this run:"]
    if exported:
        prompt += ["", "Public code it exports:"] + exported
    if modules:
        prompt += ["", "Top-level modules: " + ", ".join(modules)]
    if not exported:
        prompt += ["", "  (nothing discovered)"]
    prompt += ["",
               "Describe what this library provides. Group the surface above by capability "
               "and cover every group, naming the kind of thing each one is: an outbound "
               "HTTP client, an HTTP server framework, a cache client, logging, "
               "configuration, and so on. Walking the list in the order it is given spends "
               "the answer on whatever happens to come first and leaves later capabilities "
               "undescribed. Where a word is ambiguous on its own, say which kind it is: a "
               "client connects to something, so say what, and a wrapper wraps something, "
               "so say what. Take that from what the code does, not from what its names "
               "suggest: classes named for the calls they model are a description of a "
               "request or a response, and are not themselves a client. Where you cannot "
               "tell, say what it is plainly and leave the kind out, rather than writing "
               "that it likely or seemingly does something. Name the domain concepts and "
               "the problems it solves, in the "
               "words an engineer would search for. Continuous prose: no headings, no "
               "lists, no preamble, no closing summary paragraph, no repeating these "
               "instructions or the headings above back as part of the answer, and "
               "nothing that is not "
               "supported by what you were given. Where the declared purpose and the "
               "observed surface disagree, follow the observed surface."]
    # Module names and exported symbol names are the vocabulary a summary will not fully
    # contain, so they ride along in the embedded text the way endpoint paths do for a
    # service. The names matter on their own: a class called BaseAPIClient is the strongest
    # evidence a library has for a query about HTTP clients, and until it was carried here
    # it contributed nothing to the ranking however the prose happened to be worded.
    return ("\n".join(prompt),
            _hash(*_version_of("library"), slug, *_names(exported), claims_hash),
            " ".join(modules + _name_words(exported)), None)


def _ground(kind: str, obj, knowledge: KnowledgeStore, semantic):
    """(prompt, content hash, embedding vocabulary, deferred LLM work or None).

    Deliberately free of LLM calls, for both of the reasons this is called: the hash it
    returns decides whether any call is made at all, and it runs on the thread that owns
    the store connection.
    """
    if kind == "interface":
        prompt, chash, vocab = _iface_ground(obj)
        # Passed through rather than re-hashed. `_hash` of a hash is a different hash, so
        # wrapping it unconditionally would invalidate every stored endpoint summary to
        # record that the endpoint prompt had not changed.
        version = _version_of("interface")
        return prompt, (_hash(*version, chash) if version else chash), vocab, None
    if kind == "library":
        return _lib_ground(obj, knowledge)
    return _svc_ground(obj, knowledge, semantic)


_SENTENCE_END = (". ", ".\n", "! ", "? ", ".", "!", "?")


def _whole_sentences(text: str, limit: int) -> str:
    """`text` cut to the last sentence that finishes inside `limit`.

    A budget is a budget, so a model that keeps writing gets cut off somewhere. Cutting at
    a character count leaves a dangling half-sentence in the stored summary, which reads as
    a bug to anyone who sees it and adds a fragment to what gets embedded. Cutting at the
    last full stop costs a few words and never looks broken.
    """
    text = text.strip()
    if len(text) <= limit:
        return text
    window = text[:limit]
    cut = max((window.rfind(e) + len(e.rstrip()) for e in _SENTENCE_END), default=-1)
    return (window[:cut].strip() if cut > limit // 3 else window.strip())


def _embed_text(obj, kind: str, summary: str, vocab: str = "") -> str:
    """What gets vectorised, which is not the same as what gets shown.

    Only the summary used to be embedded, so anything the model left out of its sentence
    was unreachable by search even though the index held it. A service named
    `payment_engine` with endpoints under `/refunds` lost a query about payment refunds to
    a service whose sentence happened to use the word. The stored summary is still what a
    client reads; this is the text the vector is built from.

    The pieces are fitted rather than concatenated and clipped. Everything here was added
    because the summary alone was not enough, so letting the summary push any of it out
    reverses each of those decisions in silence: the short identifying fields and the path
    vocabulary keep their room, and the summary takes what is left, cut at a sentence.
    """
    pay = obj.payload or {}
    if kind == "interface":
        keep = [obj.name or "", f"{pay.get('method', '')} {pay.get('path', '')}",
                pay.get("handler") or "", (obj.summary or "")]
    else:
        keep = [obj.name or "", obj.id.split(":", 1)[-1].replace("_", " ")]
    head = " ".join(p for p in (x.strip() for x in keep) if p)
    tail = (vocab or "").strip()[:EMBED_VOCAB_CHARS]
    room = EMBED_CHARS - len(head) - len(tail) - 2
    body = _whole_sentences((summary or "").strip(), room) if room > 0 else ""
    return " ".join(p for p in (head, body, tail) if p)[:EMBED_CHARS]


def _finished(text: str) -> str:
    """`text` with a trailing incomplete sentence removed.

    Only used on an answer the model did not finish. A cut-off answer is not just short:
    it ends mid-word, often mid-heading, and that fragment is what gets stored and shown as
    the service's description. Dropping back to the last sentence that completed costs a
    clause and never looks broken. If nothing completed, the fragment is still better than
    nothing, so it is kept.

    A full stop after a digit is not a sentence ending, it is a list marker. That matters
    precisely here: the answers this runs on are the ones cut off partway through an
    enumeration, so the last full stop in the text is usually the `6.` of the heading the
    model never finished writing. Cutting there keeps the stray number.
    """
    text = text.strip()
    cut = -1
    for i, ch in enumerate(text):
        if ch not in ".!?":
            continue
        if ch == "." and i and text[i - 1].isdigit():
            continue
        cut = i + 1
    return text[:cut].strip() if cut > 0 else text


def _families(llm: LLMProvider, plan: FamilyPlan) -> str:
    """One line per route family, each written by the model from that family's endpoints."""
    out = []
    for name, lines in plan.families:
        said = llm.complete(
            "\n".join([f"Endpoint group: /{name}", "", "Endpoints in it:", *lines, "",
                        "In one or two sentences, say what this group of endpoints is "
                        "collectively for. Reply with only those sentences."]),
            system=_FAMILY_SYS, max_tokens=TOKENS["family"])
        out.append(f"  /{name} ({len(lines)} shown) \u2014 {str(said).strip()}")
    return "\n".join(out)


def _summarise(llm: LLMProvider, kind: str, prompt: str,
               plan: "FamilyPlan | None" = None) -> tuple[str, bool]:
    """(summary, whether the model was cut off). Pure with respect to the store, so it is
    safe to run on a worker.

    A large service costs one call per route family before its own, which is why `plan` is
    resolved here and not during grounding: by this point the content hash has already
    decided that this service needs summarising at all.
    """
    system = _SYSTEM.get(kind, _SVC_SYS)
    if plan is not None:
        prompt = prompt.replace(FAMILIES_MARK, _families(llm, plan))
    answer = llm.complete(prompt, system=system, max_tokens=TOKENS.get(kind, 48))
    # Read before stripping: `str` methods return a plain `str` and drop the flag.
    truncated = bool(getattr(answer, "truncated", False))
    summary = str(answer).strip()
    # An endpoint answer is one line; a service answer is prose and may run to several, so
    # only the first line is kept where that is the shape asked for.
    if kind == "interface":
        summary = summary.split("\n")[0]
    if truncated:
        summary = _finished(summary)
    return _whole_sentences(summary, CHARS.get(kind, 300)), truncated


#: Objects per batch. Each batch is one embedding request and one commit, so this trades
#: request overhead against how much work a crash can cost. Small: on a local model a
#: summary takes seconds, so 5 keeps the loss window under half a minute on a run that
#: lasts hours, and an embedding request of 5 short texts is cheap enough that the extra
#: round trips do not show against the LLM time they sit between.
BATCH = int(os.environ.get("MIND1_ENRICH_BATCH", "5"))


def _owned_by(obj, kind: str, slug: str) -> bool:
    """Whether `obj` belongs to the service or library `slug`.

    An interface id is `interface:<slug>:<rest>`; a service's or library's own id is its slug.
    """
    if kind in ("service", "library"):
        return obj.object_id == slug
    parts = obj.id.split(":")
    return len(parts) > 1 and parts[1] == slug


def enrich(store, llm: LLMProvider, embedder: EmbeddingProvider, *,
           kinds: tuple[str, ...] = KINDS, only_slug: str = "",
           progress=None, jobs: int = 1) -> dict:
    """Enrich the given object kinds. `store` implements KnowledgeStore + SemanticStore.

    Work is committed in batches rather than at the end. On a fleet this runs for hours:
    one LLM call per object, and a large fleet has tens of thousands of them. Holding it all
    until the final commit meant a run killed at hour ten saved nothing, which also defeated
    the content-hash resumption that is supposed to make a second run cheap. Batching also
    keeps the embedding request to something a local model will accept, rather than posting
    every summary in the fleet as one payload.
    """
    knowledge: KnowledgeStore = store
    semantic: SemanticStore = store
    model = embedder.model
    generated = skipped = truncated = reembedded = 0
    embed_version = _embed_version()
    say = progress or (lambda *a: None)

    # Load the embedding model before any summarising. It is loaded lazily on first use,
    # and that first use is the batch flush, 64 LLM calls in: a model that cannot load, or
    # is slow to, then costs minutes of finished work rather than a second at the start.
    say("enrich", {"kind": "startup", "i": 0, "n": 0, "done": 0, "pending": 0,
                   "skipped": 0, "id": model, "state": "loading embedding model"})
    probe = embedder.embed(["warm"])
    if not probe or not probe[0]:
        raise RuntimeError(f"embedding model {model!r} returned nothing for a test input")

    def flush(kind: str, batch: list) -> int:
        if not batch:
            return 0
        vectors = embedder.embed([_embed_text(o, kind, s, v) for o, s, _, v in batch])
        if len(vectors) != len(batch):
            raise RuntimeError(
                f"embedder returned {len(vectors)} vectors for {len(batch)} texts; "
                f"model {model!r} may not support batching")
        for (obj, summary, chash, _v), vec in zip(batch, vectors):
            semantic.upsert_enrichment(obj.id, kind, model, len(vec), summary, chash, vec,
                                       embed_version)
        store.commit()
        n = len(batch)
        batch.clear()
        return n

    # Run in dependency order whatever the caller wrote. `--kinds service,interface` used to
    # summarise every service before any endpoint had a summary, and since a service's
    # hash does not cover those summaries, it was never redone once they existed.
    kinds = sorted(kinds, key=lambda k: KINDS.index(k) if k in KINDS else len(KINDS))
    for kind in kinds:
        existing = semantic.enrichment_hashes(kind, model)
        embedded_under = semantic.enrichment_embed_hashes(kind, model)
        objs = knowledge.list_objects(kind)
        # Narrowing to one service is what makes iterating on a prompt affordable: a change
        # to the wording alters every content hash, so without this each experiment costs a
        # summary for every object in the fleet.
        if only_slug:
            objs = [o for o in objs if _owned_by(o, kind, only_slug)]
        todo = len(objs)
        batch: list = []            # (obj, summary, content_hash, vocab)
        # Re-embeds are batched apart from summaries. They are produced inside the
        # generator, which only runs when the consumer pulls from it, and a kind that is
        # entirely re-embeds yields nothing at all to pull: sharing one list would hold
        # every vector in memory until the end of the kind and then post them as a single
        # embedding request, which is what BATCH exists to prevent.
        reembed: list = []

        def ready(kind=kind, objs=objs, existing=existing, todo=todo, batch=batch):
            """(obj, prompt, hash, vocab, plan) for each object that still needs a summary.

            Grounding stays on the calling thread even when the summaries do not: a
            service's prompt is built by reading its interfaces back out of the store, and
            the store is one connection.
            """
            nonlocal skipped, reembedded
            for n, obj in enumerate(objs, 1):
                prompt, chash, vocab, plan = _ground(kind, obj, knowledge, semantic)
                if existing.get(obj.id) == chash:
                    # The summary still stands. The vector may not: the text handed to the
                    # embedder is assembled from knobs the content hash does not cover, so
                    # a window that has been widened leaves every stored vector built from
                    # a narrower one. Re-embedding the summary already on disk fixes that
                    # without asking the model for anything.
                    if embedded_under.get(obj.id) == embed_version:
                        skipped += 1
                        say("enrich", {"kind": kind, "i": n, "n": todo, "done": generated,
                                       "pending": len(batch), "skipped": skipped,
                                       "id": obj.id, "state": "unchanged"})
                        continue
                    stored = getattr(semantic, "summary_of", lambda _i: None)(obj.id)
                    if stored:
                        reembedded += 1
                        say("enrich", {"kind": kind, "i": n, "n": todo, "done": generated,
                                       "pending": len(batch), "skipped": skipped,
                                       "id": obj.id, "state": "re-embedding"})
                        reembed.append((obj, stored, chash, vocab))
                        if len(reembed) >= BATCH:
                            flush(kind, reembed)
                        continue
                # Announced before the call, not after. The first request to a local model
                # loads several gigabytes of weights and can take minutes, which is exactly
                # the stretch where a silent run looks like a hung one.
                say("enrich", {"kind": kind, "i": n, "n": todo, "done": generated,
                               "pending": len(batch), "skipped": skipped,
                               "id": obj.id, "state": "summarising"})
                yield obj, prompt, chash, vocab, plan

        try:
            if jobs <= 1:
                for obj, prompt, chash, vocab, plan in ready():
                    summary, cut = _summarise(llm, kind, prompt, plan)
                    truncated += cut
                    batch.append((obj, summary, chash, vocab))
                    if len(batch) >= BATCH:
                        generated += flush(kind, batch)
            else:
                # A remote provider is latency-bound, not compute-bound: the sequential
                # path above spends most of a run waiting on a round trip, and from outside
                # the provider's region that round trip is most of the time per object.
                # Keeping several requests in flight turns that wait into throughput. A
                # local model is the opposite case, where one request already saturates the
                # hardware and a second only splits it, which is why this is off by default.
                work = ready()
                inflight: dict = {}
                with ThreadPoolExecutor(max_workers=jobs) as pool:
                    drained = False
                    while inflight or not drained:
                        # Submit at most twice the worker count. Unbounded submission would
                        # ground every object in the fleet up front and hold the results in
                        # memory, and would leave nothing to cancel if the provider starts
                        # refusing.
                        while not drained and len(inflight) < jobs * 2:
                            nxt = next(work, None)
                            if nxt is None:
                                drained = True
                                break
                            obj, prompt, chash, vocab, plan = nxt
                            fut = pool.submit(_summarise, llm, kind, prompt, plan)
                            inflight[fut] = (obj, chash, vocab)
                        if not inflight:
                            break
                        # Completion order, not submission order. Nothing downstream
                        # depends on the order within a kind: every row is keyed by object
                        # id, and the kinds themselves still run in sequence, which is what
                        # services need since their prompts read interface summaries.
                        done, _ = wait(inflight, return_when=FIRST_COMPLETED)
                        for fut in done:
                            obj, chash, vocab = inflight.pop(fut)
                            summary, cut = fut.result()
                            truncated += cut
                            batch.append((obj, summary, chash, vocab))
                            if len(batch) >= BATCH:
                                generated += flush(kind, batch)
            generated += flush(kind, batch)
            flush(kind, reembed)
        except Exception:
            # Keep what has already been paid for. Each summary in the part-filled batch
            # cost an LLM call, and on a model that answers in seconds that is minutes of
            # work the next run would otherwise buy again.
            try:
                generated += flush(kind, batch)
                flush(kind, reembed)
            except Exception:       # noqa: BLE001 - the original failure is the useful one
                pass
            raise

    # Reported rather than only handled. A run that keeps hitting the cap is a sign the
    # budget is too small for this fleet's services, and silently trimming every answer
    # would hide exactly the thing worth knowing.
    return {"generated": generated, "skipped": skipped, "truncated": truncated,
            "reembedded": reembedded,
            "model": model}
