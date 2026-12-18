# Changelog

## 0.6.0

### A fresh install indexes again

`tree-sitter-language-pack` was unbounded and upstream moved twice. From 1.24 the grammars
are fetched from a GitHub release on first parse rather than shipped in the wheel, so
indexing needs network access. 2.0 is a different library reusing the name: it has no
`get_parser`, so every adapter imports it, finds nothing to call, and extracts zero
interfaces without raising.

Installing 0.5.0 on Python 3.11 or later resolved to one of those and built an empty index
while reporting success. Only 3.10 escaped, because 1.24 dropped it and pip resolved back
to a working version.

The pin is `<1.24`. `tree-sitter` itself is fine at 0.27 and stays unbounded. Reindex if
you installed 0.5.0 on 3.11 or later: that index is empty, not merely stale.

### Tool calls work over stdio

`mind1 serve` over stdio started, advertised its ten tools, and then failed every call
with "SQLite objects created in a thread can only be used in that same thread". Tool
bodies run on a worker thread, and only `--http` opened the index read-only, so stdio
held a writable store. A writable store keeps one connection for the whole process, and
SQLite refuses it to any thread but the one that made it. CI exercises `--http` alone, so
it stayed green while the documented default path answered nothing.

Neither transport writes to the index, a pin being a separate store on the HTTP path, so
both now open it read-only and get a connection per thread. An in-memory index stays
writable: it has no file to reopen read-only. Two tests cover the halves this fell
between, that serve opens the index read-only and that a read-only index answers from a
worker thread.

### An embedding change takes effect

`EMBED_CHARS`, `EMBED_VOCAB_CHARS` and `EMBED_PATHS` were silent no-ops. They decide what
`_embed_text` hands the embedder, no hash covered them, so changing one left every stored
hash matching, every object skipped, and every vector as it was. The run reported success.

Enrichments now carry an embed hash beside the content hash. When the content hash matches
and the embed hash does not, the summary already on disk is re-embedded and the model is
never called. Folding the two together would have worked and cost the wrong thing: a
fleet-wide re-summarise to change a layout decision that needs no model. An existing index
has the column added by migration and re-embeds once.

`TOKENS` is still outside both hashes, so changing a summary budget still needs a
`PROMPT_VERSION` bump to take effect.
### A library summary describes the whole library

The budget for a library summary was 500 tokens against a prompt asking the model to cover
every capability it was shown. A large library has more surface than that, so the answer
was cut off, and the loss did not show: a truncated answer is trimmed back to its last
whole sentence, so the stored text ends cleanly and reads as a finished description. On one
private deployment a library exporting a public outbound HTTP client had it summarised away
entirely, and no query for an HTTP client could reach it.

The budget is 900, which is what the service budget was raised to for the same failure.
`PROMPT_VERSION["library"]` moves with it: the content hash covers the prompt version, the
slug, the exported names and the README, but not the budget, so without the bump every
stored hash would still match and nothing would regenerate.
### Summaries are reproducible

Summarising ran at the provider's default temperature, which for an OpenAI-compatible API
is 1.0. Every regeneration re-sampled every summary, so a library's described capabilities
appeared and disappeared between runs with nothing about the code having changed, and a
prompt change could not be separated from the resampling that came with it. On one private
fleet that variation was about the size of the score gaps being compared, which made
run-to-run comparison of ranking worthless without anyone being told.

Temperature is now 0, with a seed where the provider honours one. Both are overridable, and
setting either to empty leaves that field out of the request, which is not the same as
sending 0: a model that accepts only its own default refuses an explicit temperature, and
that refusal is not retried.

This buys repeatability rather than correctness. A wrong summary becomes reliably wrong,
which is what makes it fixable. Temperature is not part of the content hash, so existing
summaries keep the sampling they were written with until something else regenerates them.
### A library's exported names are searchable

The text a library's vector is built from was its name, its slug, its summary and its
top-level module names. The classes and functions it exports were in the prompt and in the
index but never in the vector, so a class named for exactly the capability someone searched
for contributed nothing to the ranking, and whether the library won depended on whether its
prose happened to use the asker's words.

Exported names now ride along with the module names. `_embed_text` fits the pieces rather
than concatenating and clipping, so this does not cost the module vocabulary its place.

Applying this needed a second fix. The embed hash covered the three settings that decide
how the embedded text is laid out, and not the vocabulary itself, so a change to what rides
along in it matched both gates and was skipped. The vocabulary is derived rather than
written: adding a public class alters no prompt and no summary, so nothing else notices.
The embed hash covers it now, which means a change of this kind costs a re-embed and no
model calls.

### An empty semantic search says which kind of empty it is

`discover_libraries`, `discover_services` and `discover_interfaces` returned
`status: "ok"` with no results whether nothing scored or the kind held no vectors at all.
Those are different answers. The first is about the fleet, the second about the index, and
only the first is something a caller should act on.

This cost a real conclusion. On one private deployment a team searching for a shared
library got `ok` and no results from an index that did hold libraries, and reported that
shared libraries are not indexed. They were indexed; nothing had embedded them. The tool
reported success either way, so there was no way to tell from the response, and an enrich
run that never covered a kind stayed invisible.

A search against a kind with no stored vectors now returns `status: "unavailable"` and a
reason that names the kind, points at `mind1 enrich`, and says in as many words that the
result is not evidence about the fleet. Successful searches carry `indexed`, the number of
objects the query was scored against, so a caller reading three results can tell a
shortlist out of thousands from the whole of a small corpus.

`SemanticStore` gains `enrichment_count(object_type, model)`. The default implementation
works for any backend; the SQLite store counts in SQL instead of materialising every hash.

**This does not populate anything.** A deployment whose enrich run skips a kind still has
no vectors for it; the difference is that the server now says so instead of answering every
query with a confident empty result.


### Upgrading

Reindex if you installed 0.5.0 on Python 3.11 or later. That build extracted nothing, so
the index it wrote is empty rather than out of date.

An existing index gains the `embed_hash` column by migration on first open and re-embeds
once, which costs no LLM calls. `PROMPT_VERSION["library"]` moved, so library summaries are
regenerated, and that does cost one call per library.

## 0.5.0

One repository can be deployed under several names, manifests are validated before anything
is indexed, and a service summary now describes the whole service.

The minor moves rather than the patch: `index-all` now refuses to sweep past a broken
manifest, which is a change of policy for anyone whose sweep has been tolerating one. Not
1.0.0, for the same reason as last time: nothing here commits to a stable API.

### Service summaries cover the whole service

Three separate defects meant a summary described part of a service and read as though it
described all of it.

**Answers were stored cut off.** The service budget was 350 tokens and the prompt asked for
an exhaustive list of responsibilities, so the model began an enumeration it could not
finish and the stored text ended mid-sentence. Nothing noticed: `complete()` returned a bare
string and discarded the reason the model stopped. Providers now report it, a cut-off answer
is trimmed to its last complete sentence, and the run says how many were trimmed. The
service budget is 900 tokens and the library budget 500, and both prompts now ask for
continuous prose rather than headed lists, which spent the budget on structure.

Trimming is careful about one thing in particular: a full stop after a digit is a list
marker, not a sentence ending. These are exactly the answers cut off partway through an
enumeration, so the last full stop in the text is usually the `6.` of a heading the model
never finished.

**Endpoints were selected in storage order.** Interfaces arrive in primary-key order and an
id is `interface:<codebase>:<method>-<path>`, so the first 60 were sorted by HTTP method and
then by path. A large service handed its summariser every `DELETE` it owned, then `GET`s
until the budget ran out, and no `POST` or `PUT` at all. Selection now round-robins across
route families *and* methods, so both are represented before any group gets a second slot.

The prompt also carries a count for every family, including those with no endpoint shown.
What it said before was `… and N more`, which tells a model something is missing but not
what, so it described what it saw and implied that was everything.

**The content hash covered only the shown endpoints**, so on a large service a change
outside that window left the hash identical and the service was never re-summarised. It now
covers all of them.

### Two passes for the largest services

Above `MIND1_SUMMARY_FAMILY_THRESHOLD` endpoints (default 120) no sample of endpoints
describes the surface. Each route family is summarised first, and the service summary is
written from those family summaries rather than from raw endpoints. This is the same move
that makes service summaries work at all: interfaces are summarised before services so the
model condenses rather than invents.

The extra calls happen only for services past the threshold, only after the content hash has
decided the service needs summarising, and never during grounding, which runs for every
service on every run.

### What a summary is searched on

The path vocabulary carried alongside a summary was being truncated away. `_embed_text`
appended it after the summary and clipped the result to the embedding budget, so for any
service whose summary ran past that budget it was gone: measured at 3 characters of 400
surviving on one large service and 0 on another. Those paths are collected precisely
because the prose does not contain them. The pieces are now fitted rather than
concatenated and clipped, so the short identifying fields and the vocabulary keep their
room and the summary takes what is left, cut at a sentence.

Nothing asked a service to say which domain it serves, so two services in neighbouring
domains both described themselves as healthcare order management and search could separate
them only on their most distinctive words. The prompt now asks for an opening sentence
naming the kind of service and the domain, in terms that would tell it apart from a
neighbour.

### Measured

On one private fleet of 196 repositories:

- 33 services exceed the two-pass threshold; the largest has 1186 endpoints across 38 route
  families, of which 15 previously reached the prompt and all 38 now do.
- Of the 21 services between 61 and 120 endpoints, every one now sees every HTTP method it
  serves; before, some saw two of five. Family coverage reached 100% for 20 of the 21, the
  exception covering 51 of 52.
- Summarising eight services on both builds from identical endpoint summaries: 6 of 8 ended
  mid-sentence before and 0 of 8 after, and the share of route families whose subject
  matter reaches the summary went from 76% to 88%.
- Two neighbouring services across five search queries: the query that had become nearly
  tied recovered a clear margin, both queries whose separation had narrowed recovered it,
  and one now separates better than before any of this work.

A service whose own README does not name its domain stays hard to find, and no prompt can
fix that without inventing words the source does not use. That is what `declared()` reads
a README for.

### Upgrading

Service and library summaries are regenerated once on the next `mind1 enrich`, because the
prompts changed. Prompt wording is not part of the content hash, so a per-kind prompt version
was added to it; without that, rewording a prompt changed nothing and every object kept the
summary the old wording produced. Interface summaries are not affected and are not
regenerated: a kind still on its first prompt hashes exactly as it did before versioning
existed, which on one private fleet is the difference between a few hundred LLM calls and
about fifteen thousand.

An existing index does not need rebuilding. `codebase` is read with a fallback, so an index
built before it existed resolves unchanged, and the config and port fix applies on the next
`mind1 resolve` alone. Only a repository that declares `deployments` needs re-indexing, and
only that repository: its deployments are written at index time.

Re-indexing such a repository also removes the node it used to be. Indexing upserts and
never deletes, so a repository indexed once and then given deployments left `service:<slug>`
behind beside its deployments, keeping its edges and answering as a live service that
nothing deploys. It survived only where the repository name was not itself a deployment
name, which is most of why it was easy to miss.

### One repository, several deployments

A repository deployed more than once from one image can declare each run as a node:

```yaml
deployments:
  - name: orders_api
    default: true
    aliases: [orders]
  - name: orders_client
```

Each name becomes a node callers resolve to. The code is indexed once and shared, not
copied per deployment. `aliases` are matched and never become nodes. Exactly one
deployment must be marked `default: true`, which is where an edge goes when nothing in the
caller names a deployment in particular; this is declared rather than inferred from the
repository name, because a repository is not always deployed under its own name.

An edge lands on one deployment, not all of them. The caller's host wins, then a config
key of its own that names one, then the default. Queue edges resolve the same way: a
channel is declared by an interface and interfaces are filed under the codebase, so both
ends start out as a codebase and are narrowed to the declared default. Emitting the bare
codebase named a node that does not exist and the edge was dropped, which cost 11 of 14
shared-channel edges and 11 of 51 publish edges on one private fleet.

Every response that names a service carries `codebase` when it differs from the service's
own name; its absence means the two are the same. Group by codebase falling back to name
for one entry per repository, which is what a blast-radius or ranking question wants: ten
deployments of one repository are one place to edit, and nothing in their names reliably
says so, since a repository is often deployed under a name of its own.
`get_service_relationships` also tells a deployment what else runs its code, and
`get_service_graph` reports declared groups as fact in `deployments_of_one_codebase`,
leaving `likely_duplicate_deployments` to guess only at repositories that declare nothing.

### Config addresses resolved by a shared port

A config value of the form `localhost:<port>` was resolved by matching the port against
every service's listen port, and the first claimant alphabetically won. Where several
services declare the same port, that produced confident edges to the wrong service, and it
outranked the config key name, which usually said plainly which service was meant. A port
claimed by more than one codebase is now no evidence at all, and the key name is used.

Placeholder addresses are also recognised and skipped: an unsubstituted `{{ template }}`,
a bare `dummy` or `changeme`, prose where a host belongs.

### Manifests are validated before indexing

```bash
mind1 check path/to/repo        # one repository
mind1 check ~/repos --all       # every repository under a directory
```

Reports every problem it finds and indexes nothing. Exits non-zero on an error, so a
service repository can gate its own CI on it.

`index` and `index-all` run the same pass before indexing anything and stop without writing
if it fails.

**Breaking:** `index-all` is otherwise tolerant, and a repository that fails to index does
not end the sweep. A manifest error now does. A manifest changes how the graph is
assembled rather than just what goes into it, so continuing produces a wrong graph with
nothing to say so. If your sweep has been tolerating a broken manifest without your
knowing, it will now stop. `--skip-manifest-check` restores the old behaviour.

Separately, `index-all` used to abort entirely on an unparseable manifest, before any
repository was indexed, because rulebooks were collected ahead of the resilient loop. That
repository is now recorded as failed and the sweep continues.

### Measured

- A fleet of 11 repositories re-resolves to the same 45578 edges, confirming no change for
  repositories that declare no deployments.
- On one private fleet, 5 of 28 declared ports were claimed by more than one service, one
  of them by eight.

### Also

- A large service whose routes all sit under one prefix is told how many endpoints were
  left out of its prompt. The per-family census replaced `… and N more` and went quiet when
  there was only one family, which was less than what it replaced.
- Two error messages still called the command `fl`, missed by the 0.4.0 rename. A test now
  greps for the old names on every run.

### Known limits

- Every deployment owns every interface in the repository, so `list_interfaces` reports all
  of them for each. Narrowing routes per deployment is not built.
- Outbound calls are shared between deployments for the same reason: one codebase, one set
  of call sites. On a fleet where 49 of 196 repositories declare deployments this inflated
  the raw edge count from 1779 to 3057; collapsed to codebase pairs it is 1779 to 1806, so
  the duplication is verbosity rather than wrongness, and every response carries `codebase`
  for collapsing it. Attributing an outbound call to the default deployment alone is the
  alternative and is not built.

## 0.4.0

fleetlens is now mind1, and an index can be told to forget a repository.

### The rename

A hard rename with no compatibility aliases. The repository moved to
`github.com/tata1mg/mind1`; GitHub redirects the old URL, but the documentation site did
not move with it, so links to `tata1mg.github.io/fleetlens` are dead rather than
forwarded. The site is now at `tata1mg.github.io/mind1`.

### Upgrading

- The package, import name and PyPI distribution are `mind1`. Update install pins and
  `from fleetlens...` imports.
- The MCP server is named `mind1`, so tool names change from `mcp__fleetlens__*` to
  `mcp__mind1__*`. Update `.mcp.json` entries and tool allowlists.
- Every `FLEETLENS_*` environment variable is now `MIND1_*` (for example `MIND1_HOME`,
  `MIND1_TOKEN`, `MIND1_URL`). The old names are ignored.
- `fleetlens.yaml` and `fleetlens.json` manifests are now `mind1.yaml` and `mind1.json`,
  and `.fleetlensignore` is now `.mind1ignore`. Rename them in each repository.
- The default data directory and `fleetlens.db` index are now under `mind1`. Re-index, or
  move the old directory by hand.
- The commands are renamed: `fl` is `mind1`, `fl-symbols` is `mind1-symbols`, and
  `fl-callgraph` is `mind1-callgraph`. The old `build-symbols` and `build-callgraph` names
  in help and error output now match the installed commands.
- Reinstall rather than pull. An existing environment keeps a working `fl` on PATH that no
  longer matches the source, which is the confusing failure: `pip uninstall fleetlens`
  first.

### An index can forget a repository

`mind1 forget <name>...` takes a service or library slug, or a repository as
`get_index_info` reports it under `repositories`.

Re-indexing replaces what it visits, so a repository you stop indexing was never visited
and its rows stayed. A decommissioned service went on answering `list_services` and
`get_service_graph` as a live service, carrying evidence and a confidence label, and
`get_index_info` went on reporting its commit. Nothing in any response said the row was
stale, and the only honest fix was deleting the database and rebuilding the fleet.

The rule it follows is that forgetting leaves the index in the state a full rebuild
without that repository would have produced, and the decisions fall out of it. Edges into
a forgotten service go, because `resolve` matches callers against indexed services and
could not recreate them. Enrichments go, although nothing cascades them. A `repo_shas`
entry goes only when nothing indexed from that repository survives, since one repository
can declare several services. Authored guidance goes when the repository does, and stays
when only one of its services was removed. The build is re-stamped, because two different
indexes sharing a `build_id` is what that field exists to prevent.

It prints what it matched and asks before writing. `--yes` skips the prompt; a
non-interactive run without it refuses rather than hanging.

### Also

- The documentation is published as a site, from `docs/` on `main`.
- Every documented install pin is held to `__version__` by a test, so a release that moves
  the version and forgets a file now fails instead of sending readers to an older build.

### Verified

Indexed two repositories with a real cross-repo edge, forgot one, and compared the result
to a rebuild of the remaining repository alone: same objects, same edges, same
`repositories` map.

### Known limits

- `mind1 forget` is not an undo. Nothing records what was removed, and rebuilding stays
  the way back.
- `repo_shas` is keyed by directory name while objects carry an absolute path, and nothing
  in the index joins the two, so a repository is matched by walking up a service's root
  looking for that name. That is ambiguous when a directory inside one repository shares a
  name with another, which is why the command shows what it matched before writing.
- The old `FLEETLENS_*` variables and `fleetlens.yaml` manifests are ignored silently.
  Nothing warns that a setting stopped being read.

## 0.3.1

`get_source` could not read a single symbol in a library.

A repository declared as a library is filed as `library:<slug>`, never `service:<slug>`,
so that a shared package does not become a node in the mesh or inflate the service count.
`get_source` resolved a symbol's slug by looking only under `service:`, so every library
in the index was unreadable while `find_symbol` and `get_symbol` answered for them
normally. Both object types already record the `root` the read needs; they differ only in
the key they are filed under.

This is the headline feature of 0.3.0 failing for an entire object type, and shared
packages are exactly the code an agent is most often sent to read.

### The refusal was wrong too, not just unhelpful

It reported "the checkout for '<slug>' is not on this machine" for a checkout that was
present, indexed, and had its commit recorded. Two unrelated failures shared one return:
a slug that matches no object, which no amount of re-indexing or remounting will fix, and
a recorded root that is no longer on disk, which is a deployment problem. They now give
different reasons and different hints.

### Upgrading

No re-index. The library rows already carry everything the read needs, so the fix takes
effect as soon as the server restarts on this version.

### Tests

`test_source.py` had no library case, which is why this shipped. It now covers a library
at the checkout root and one in a subdirectory, since the path has to be rebased onto the
checkout before git will recognise it, and both fail against the previous code.

Closing one gap turned up another. Nothing exercised `get_source` against a pin, and the
routing tests asserted that the store, the relationship service and the discovery service
follow the request's alias but not the source service, which is the one attribute where
being wrong returns confident, plausible, wrong code rather than an error. Covered now,
end to end: a repository indexed at one commit and pinned, the checkout moved on, and the
pinned read still answering from the commit it pinned.

## 0.3.0

Read the source behind an indexed symbol, when the operator allows it.

Every other tool here answers from the index and hands back a `file:line`. That is enough
when the agent is sitting on the repository and useless when it is not, which is the normal
case for every repository but the one being worked in. `get_source` returns the lines
themselves, so "what does this handler validate", "which branch returns that error" and
"what does this caller actually send" can be answered without cloning anything.

### `get_source`

```bash
FLEETLENS_EXPOSE_SOURCE=1 fl serve --http --host 0.0.0.0
```

Off unless an operator turns it on, and not offered over stdio at all. Over stdio the agent
is already on the machine holding the repositories and can open the file itself, so the tool
would add a lookup and no capability. Absent rather than registered and refusing, because an
advertised tool that always fails costs an agent a turn and teaches it to stop trusting the
server.

It takes the `code_symbol:...` ids that `find_symbol`, `get_callers`, `get_callees` and
`get_endpoint_call_graph` already return, so the usual path is to locate a symbol with the
existing tools and read it with this one.

Scoped to the symbol's own span. `context_lines` widens it by up to 50 lines either side,
for a decorator or a signature sitting just outside. At most 500 lines come back in one
response and `truncated` says when that bit. There is no whole-file mode: the point of
fleetlens is that an agent stops opening files, and a tool that hands back a thousand lines
invites it straight back.

Paths excluded from indexing are unreachable through it. Not by a second filter, but because
a symbol that was never indexed has no id to ask for.

### Spans you can trust

A span is a pair of line numbers, and line numbers mean nothing without the file they were
counted in. Returning whatever occupies lines 42 to 58 today would be confidently wrong in
the one way this project exists to avoid: indistinguishable from a fact, because shifted
lines usually land on real code that reads perfectly.

So every symbol now records a hash of the file it was parsed from. `get_source` reads at the
commit the index was built from, falls back to the working copy, and returns whichever one
matches that hash, saying which in `read_from`. A pinned index reads at the pin's commit.
When neither matches you get `span_mismatch` and no source, which says the index is stale
for that file rather than guessing at an offset.

### Also

- **`fl serve` refuses a `--db` that does not exist** instead of creating it. Only `--http`
  opened the store read-only, so a mistyped or wrongly-resolved path made stdio create an
  empty database and then answer every question with zero services, with no error anywhere.
  An MCP client picks its own working directory, so a relative path that was right in the
  shell is routinely wrong there.
- **`build-callgraph` no longer reuses `.context/_symbols.json` on sight.** Nothing writes
  that file during a normal index, so it only appeared when someone had run `fl-symbols` by
  hand, and from then on every index of that repo reported spans frozen at that moment while
  recording the current commit beside them. Reuse is now `--symbols`, and the caller owns it.
- **A failed SCIP indexer degrades to symbols only and exits 2.** The output is cleared
  before the attempt, so a failure leaves no call graph rather than the last successful one.
  Loaders read `.context/` without consulting exit status, so a stale file there became
  spans in a fresh index, attached to today's commit.
- **`scip-typescript` is optional**, which is what `fl doctor` always reported. A missing
  indexer now costs the call edges and keeps routes, outbound calls and messaging.
- **The repo's own virtualenv goes on the SCIP indexer's PATH.** `scip-python` resolves
  dependencies by shelling out to `pip`, and without this it resolves against whichever
  environment comes first, or fails outright where there is no `pip` at all.
- **`fl --version`**.
- **`callgraph` and `all` refer to the other extras** rather than repeating their pins, so
  adding a dependency to one cannot leave the others behind.

### Upgrading

An index built before 0.3.0 carries no file hashes. `get_source` still answers from it, with
`verified: false` and a warning saying the span could not be checked against the file it was
measured in. Re-index to make spans verifiable. Nothing else requires a re-index, and the
store schema is unchanged at version 1.

### Measured

Verification is free and reading from history is not. On one developer machine, against a
10 KB file, the `sha1` comparison that decides whether a span is trustworthy takes 7
microseconds, while the `git show` that fetches the bytes takes 48 ms at the median and 63 ms
at p95. Essentially all of that is process spawn, so it scales with the number of calls
rather than with file size, against a tool latency budget of 3 to 100 ms.

The drift this guards against is not theoretical. In one repository carrying a
`_symbols.json` left from an earlier manual run, 15% of 4,110 spans no longer matched the
file they had been measured in. Before this release those spans would have been served as
source with nothing to indicate a problem.

### Known limits

- **One variable moves the server from publishing a map to publishing the code.** Without
  `get_source` a leaked token exposes service names, endpoint paths, queue names, symbol
  names and file paths. With it, a leaked token exposes the source of every repository in
  the index. A single shared token, no TLS and no per-user identity are defensible for a
  metadata service on a trusted network and are a different proposition for a code-read API.
- **No audit trail.** There is no record of which symbols were read or by whom, because
  there is no per-user identity to attribute a read to.
- **All or nothing.** The variable cannot be scoped to some repositories and not others.
- **The checkouts have to be on the serving machine.** An index outlives the repositories it
  was built from, and `get_source` returns `unavailable` when the checkout is gone.
- **A force-pushed or garbage-collected commit** falls back to the working copy, which is
  reported in `read_from` and may not verify.
- **`span_mismatch` returns nothing at all.** That is deliberate, but it means a stale index
  degrades a question into a re-index rather than into a partial answer.

## 0.2.0

Pin an index, so an agent evaluation can be reproduced.

The index is a snapshot, and on a server that reindexes on a schedule it moves constantly.
That is right day to day and wrong when you are measuring something: if the index changes
between two runs, a difference in the result cannot be attributed to the change you made.

### Pinning

```bash
fl pin create --as eval-q4 --reason "baseline for the Q4 agent run"
# pinned build 20261021T071755Z as "eval-q4", expires 2026-11-20
```

```
http://<host>:8081/mcp               # always the newest index
http://<host>:8081/pins/eval-q4/mcp  # that snapshot, until it expires
```

Same tools, same token, same responses, answered from the snapshot. One MCP server serves
both, so there is no second process to run and no port to allocate.

- **`fl pin create | list | extend | delete`**, and `fl unpin` as an alias for delete. A
  thin stdlib client over plain HTTP, so curl works just as well and installing the CLI is
  optional. A base `pip install` needs none of the indexing toolchain.
- **Admin routes** `GET/POST /pins` and `PATCH/DELETE /pins/<alias>`, on the existing port
  and bearer token. Deliberately not MCP tools: an agent would carry pin management in its
  tool list and eventually call it.
- **Snapshots are taken with `VACUUM INTO`** from a read-only connection, so they are
  consistent even while a build is running, and the source needs no write access.
- **Retention is server-controlled**, so one person cannot opt out of the policy the
  deployment's owner set. `fl pin create` takes no duration.

| | default | setting |
|---|---|---|
| a pin lives for | 30 days | `FLEETLENS_RETAIN_PINNED_DAYS` |
| one extension adds | up to 10 days | `FLEETLENS_PIN_EXTEND_MAX_DAYS` |
| pins served at once | 3 | `FLEETLENS_MAX_OPEN_PINS` |

### Build identity

Every index now records a build id, when it was built, the schema version, the fleetlens
version, and the git SHA of each indexed repository. `get_index_info` returns them, plus
`repositories` and a `serving` field saying whether the answer came from the live index or a
pin. Record those with a result and it stays attributable after the index has moved on.

An index built before this release reports null build fields rather than failing, but it
cannot be pinned until it is re-indexed.

### Also

- `fl enrich --kinds guidance` no longer requires a generation model to be installed. It
  embeds authored rules and calls no model that generates anything.
- A new CI job installs with no extras and asserts that importing the CLI pulls in none of
  mcp, numpy, tree-sitter, starlette or uvicorn, so the client stays installable on its own.

### Measured

Serving a pin costs a context-variable read and a dictionary lookup per tool call, 54 ns
against a tool latency of 3 to 100 ms.

The cost that matters is memory: each open pin holds its own vector block, measured at 92 MB
for 15,000 enriched interfaces at 1536 dimensions, built in about 280 ms on first use and
sub-millisecond after. That is why the number of pins served at once is a hard cap rather
than a hint. SQLite connections are per store per thread, so the count is stores times
threads.

### Known limits

- **No per-pin disk quota.** A pin is a full copy of the index, and with one shared token
  anyone can fill the disk. Retention bounds pins in time, not in size.
- **No locking** between `extend`, `delete` and `collect`. An extend racing the collector on
  an expired pin can leave a record with no snapshot.
- **`owner` is a label, not authentication.** One shared token means anyone can delete
  anyone's pin.
- **Expiry runs only while the server is up.** Sweeps happen at startup, hourly, and on
  `GET /pins`. There is no cron or timer.
- **Docker's `/data` mount is read-only**, so the default pins directory is not writable
  there. Add a writable volume and point `--pins-dir` at it.
- You can only pin the index that is current when you ask. Builds that have been replaced
  are not kept.

Guide: [docs/pinning.md](docs/pinning.md).

## 0.1.0

The first release. fleetlens derives a cross-repository service graph from source and serves
it to a coding agent over MCP.

Beta rather than 1.0: the tool surface has been stable for a while and is benchmarked, but
the index schema is at version 1 and some of what the roadmap calls likely next will change
things an integrator can see.

### What it does

**Indexes a folder of repositories** into one SQLite file, which is also the unit of
deployment. Python, TypeScript, JavaScript and Ruby.

- **Interfaces**: HTTP routes and message queue publishers and consumers, read from source
  rather than from a hand-written catalog. Flask, FastAPI, Sanic, Express and Rails
  routing, including mounted and nested routers.
- **Call graph**: symbols and calls through SCIP, with each endpoint linked to the handler
  that serves it.
- **Outbound calls**: the HTTP requests one service makes to another, with the config host
  bindings that say where those addresses point.
- **Cross-repo edges**: `calls` and `publishes_to` between services, joined across
  repository boundaries, each with evidence and a confidence label.

**A manifest, `fleetlens.yaml`,** declares what a repository is, because deployment topology
cannot be read from source:

```yaml
services:   [{name: orders, path: services/orders}]   # repos are not 1:1 with services
libraries:  [{path: packages/shared}]                 # code only, never a mesh node
guidance:   [{path: rules}]                           # authored engineering rules
hosts:      {orders-internal: orders}                 # addresses no resolver could map
```

**Serves it over MCP**, stdio for one engineer or HTTP behind a shared bearer token for a
team. Fourteen tools: `get_service_graph`, `list_services`, `list_interfaces`,
`get_service_relationships`, `get_endpoint_call_graph`, `get_callers`, `get_callees`,
`get_symbol`, `find_symbol`, `get_index_info`, `discover_services`, `discover_interfaces`,
`discover_libraries` and `get_engineering_guidance`.

**An optional LLM tier** adds a summary and an embedding per object, so services, interfaces
and libraries can be found by meaning rather than by name. Content-hash gated, so a re-run
only pays for what changed. Works against a local Ollama or any OpenAI-compatible endpoint;
the deterministic core never needs either.

**Human-authored engineering guidance** as a first-class object type, kept separate from
everything derived. A rulebook is a directory of Markdown rules declared in its manifest,
and each rule is joined to the services it governs by the dependencies they declare. What a
person wrote is labelled as a claim, with the date it was last reviewed, so it is never
served looking like an extraction.

### Measured

A controlled study of 48 runs, 12 cross-repository questions over a 16-service corpus, with
and without fleetlens available to the same agent:

| | baseline | with fleetlens |
|---|---|---|
| F1 against ground truth | 0.788 | 0.888 |
| Fabricated services | 45 | 6 |
| New tokens (mean) | 35,442 | 18,022 |
| Turns (mean) | 16.5 | 8.7 |

Questions, ground truth, harness and the runs where it did not help are in
[`bench/`](bench/) and [BENCHMARK.md](BENCHMARK.md). Server latency under concurrency is in
the README.

### Known limits

- One index per server, and a single team-wide token rather than per-user identity.
- gRPC and GraphQL are not extracted as interfaces.
- Go is not supported.
- A repository deployed more than once is indexed as one service, so both deployments'
  routes and queues are attributed to it ([#12](https://github.com/tata1mg/fleetlens/issues/12)).
- A removed service leaves orphaned enrichment rows behind on re-index.
- `find_symbol` scans when a term matches nothing, because a substring search cannot use a
  B-tree.

See [ROADMAP.md](ROADMAP.md) for what is likely next and what is deliberately out of scope.
