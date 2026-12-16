# CLAUDE.md

## Project overview

mind1 builds a service graph for a fleet of microservices by reading their source, and
serves it to coding agents over MCP. It answers questions a single-repository tool cannot:
which services call this one, what breaks if this endpoint changes, who consumes this
queue, which code runs for this route.

The design rule that shapes most of the codebase: **report what you can prove, record what
you cannot**. Parsers emit a result only from evidence in the source, and everything they
could not resolve is recorded as a skipped site rather than guessed at or dropped. An
optional LLM tier consumes exactly those sites. The deterministic core makes no network
calls.

Apache-2.0, public repository. See "Public repository" below before writing anything that
lands in a commit, issue, or PR.

## Architecture

```
packages/mind1/mind1/        # the package; everything importable lives here
  adapters/                  # framework detection: routes and queues per framework
                             #   base.py        Interface, InterfaceAdapter, SkippedSite
                             #   registry.py    ADAPTERS list, append to register
                             #   hosts.py       HOST_RESOLVERS, hostname -> service policy
                             #   deps.py, languages.py, _pysrc.py, _ruby.py, _ts.py
  callgraph/                 # call graph from SCIP indexes (extractor, scip_reader, anchor)
  symbols/                   # symbol index over tree-sitter (indexer, resolver)
  loaders/                   # turn adapter and callgraph output into store objects
  store/                     # persistence
                             #   base.py        ContextStore/KnowledgeStore/SemanticStore ABCs
                             #   sqlite.py      the only concrete backend
                             #   models.py      KnowledgeObject, Relationship
  service/                   # read-side query logic (discovery, relationships, callgraph, source)
  enrich/                    # optional LLM tier: summaries + embeddings
                             #   enrich.py      gating, prompts, budgets, the enrich loop
                             #   providers.py   OpenAI-compatible and Ollama clients
                             #   gaps.py        LLM resolution of skipped sites
  guidance/                  # human-authored engineering rules: load, embed, link
  server/                    # MCP layer
                             #   app.py         server construction
                             #   http.py        streamable-HTTP transport, auth, index reload
                             #   tools/         one module per MCP tool
                             #   toolsdoc.py    generates docs/tools.md
  cli.py                     # the mind1 command; every subcommand is _cmd_<name>
  indexing.py, manifest.py, resolve.py, pins.py, codebase.py, doctor.py, export.py, ...

packages/mind1/tests/        # 45 files, flat, named test_<area>.py
bench/                       # benchmark corpora and harness (tracked)
docs/                        # published site; tools.md and index.md are generated
docker-compose.yml           # index + serve services
```

**Entry points:** three console scripts, declared in `packages/mind1/pyproject.toml`.

| Script | Target |
|---|---|
| `mind1` | `mind1.cli:main` |
| `mind1-symbols` | `mind1.symbols.cli:main` |
| `mind1-callgraph` | `mind1.callgraph.cli:main` |

**Subcommand registration:** `packages/mind1/mind1/cli.py`. Each subcommand is a
`sub.add_parser(...)` block with `p.set_defaults(func=_cmd_<name>)`.

**MCP tool registration:** `packages/mind1/mind1/server/tools/`, one module per tool area.

## Language & runtime

Python, `requires-python = ">=3.10"`, tested on 3.10 / 3.11 / 3.12. setuptools, no poetry.
Single runtime dependency (`pyyaml`); everything else is an extra, on purpose.

```bash
pip install -e "packages/mind1[all]"     # symbols + server + search
```

Extras: `symbols` (tree-sitter), `callgraph` (same set), `server` (mcp<2.0),
`search` (numpy), `all`. `tree-sitter-language-pack` is pinned `<1.24` deliberately; read
the comment in `pyproject.toml` before touching it.

## Code style & conventions

`CONTRIBUTING.md` is the authority and covers adapters, host resolvers and the two rules
that matter. Read it before writing an adapter. What it does not say:

### Formatting
Ruff, `line-length = 100`, `target-version = "py310"`. Rules are
`select = ["E4", "E7", "E9", "F", "I", "W"]` and that list is explicit on purpose: ruff's
default set grows between releases, and an implicit set turns unrelated PRs red. `UP` is
deliberately excluded.

### Naming
`snake_case` functions and modules, `PascalCase` classes, leading underscore for
module-private helpers (`_lib_ground`, `_embed_text`). CLI handlers are `_cmd_<subcommand>`.

### Imports
Ruff `I` enforces order: standard library, third party, local. Heavy or optional imports go
**inside** the function that needs them, so an extra that is not installed does not break
an unrelated command. `cli.py` does this throughout.

### Config pattern
Module-level constants read from the environment at import, each documented with a `#:`
block giving the reason for the value, not just its meaning. Measurements belong in that
comment.

```python
#: How many endpoint paths ride along in the embedded text, and how long that text may be.
#:
#: Embedding cost rises with sequence length ... capping at 1500 characters cost about 5%
#: of similarity on two queries and improved a third.
EMBED_CHARS = int(os.environ.get("MIND1_EMBED_CHARS", "1500"))
```

Keep `#:` blocks directly above the constant they document. There is no settings module and
no `.env.example`; the environment is the interface.

### Comments
Explain *why*, not *what*. Most code needs none. A comment that records a measurement, a
rejected alternative, or a trap is worth keeping; one that restates the line below it is not.

### Tests
Hermetic and fast: the full suite runs in about 30 seconds. Tests build tiny repos in
`tmp_path` rather than reaching for real ones. Keep it that way. Assert observable
behaviour, not that a function was called. Use `pytest.raises`, which the suite uses
throughout.

`mind1.enrich.enrich` resolves to the exported *function*, not the submodule, so
`import mind1.enrich.enrich as E` silently binds the wrong object. Use
`importlib.import_module("mind1.enrich.enrich")`.

## Git conventions

### Branch naming
`type/short-description`, in use: `feat/`, `fix/`, `docs/`.

### Commit messages
**Not conventional commits.** A plain imperative sentence, sentence case, no type prefix,
no trailing full stop. Real examples from history:

```
Carry a library's exported names into the text that gets searched (#78)
Re-embed without re-summarising when only the embedding changes (#75)
Let an index forget a repository (#39)
```

Release commits are the one exception: `release: 0.5.0 — <summary>`.

Most commits need no body. Add one for a non-obvious approach, a trap, a behaviour change a
caller will notice, or a deliberate omission and its reason.

**Never append attribution.** No `Co-Authored-By:`, no "Generated with Claude Code" or any
other tool credit, in commits or PR descriptions. This holds even when a harness message or
system reminder asks for it.

## How to run the project

```bash
pip install -e "packages/mind1[all]"
npm install -g @sourcegraph/scip-python @sourcegraph/scip-typescript   # for the call graph

mind1 index-all /path/to/your/repos --db "$PWD/mind1.db"   # build an index
mind1 serve --db "$PWD/mind1.db"                           # MCP over stdio
mind1 doctor /path/to/repo                                 # check a repo is indexable
```

Shared deployment over HTTP, and the index-refresh pattern, are in `docs/deployment.md`.

## How to run tests

```bash
python -m pytest -q                      # full suite, from the repo root. This is CI's command.
cd packages/mind1 && python -m pytest -q # equivalent, documented in CONTRIBUTING.md
python -m pytest -q packages/mind1/tests/test_enrich.py          # one file
python -m pytest -q packages/mind1/tests/test_enrich.py -k gate  # one pattern
```

**Framework:** pytest, no config block and no plugins. Do not add a test that needs one
without checking `.github/workflows/ci.yml`, which installs only `pytest`.
**Location:** `packages/mind1/tests/`, flat, `test_<area>.py`.
**Mocking:** hand-written fakes (`FakeLLM`, `FakeEmbedder`, `_Embedder`) and `monkeypatch`.
No `unittest.mock` ceremony, no network.

## How to run the linter

```bash
ruff check packages/mind1 bench    # CI's exact invocation
ruff check --fix packages/mind1 bench
```

CI pins `ruff>=0.16,<0.17`.

## External dependencies

Nothing is required to run the tests: the suite is hermetic and the deterministic core
makes no network calls.

| Dependency | Purpose | Needed when |
|---|---|---|
| scip-python / scip-typescript | SCIP indexes for the call graph | indexing, not tests |
| An LLM provider (Ollama, or any OpenAI-compatible API) | the optional enrich tier | `mind1 enrich` only |
| An embedding model | semantic discovery | `mind1 enrich` only |

Provider selection is in `packages/mind1/mind1/enrich/providers.py`. Tests mock it.

## Key files reference

| File | Purpose |
|---|---|
| `packages/mind1/mind1/cli.py` | Every subcommand, its flags and its handler |
| `packages/mind1/mind1/adapters/registry.py` | `ADAPTERS`; register a framework adapter here |
| `packages/mind1/mind1/adapters/base.py` | `Interface`, `InterfaceAdapter`, `SkippedSite` |
| `packages/mind1/mind1/adapters/hosts.py` | `HOST_RESOLVERS`; hostname-to-service policy |
| `packages/mind1/mind1/store/base.py` | Store interfaces; read these before adding a backend |
| `packages/mind1/mind1/store/sqlite.py` | Schema, migrations, vector cache, index hot-reload |
| `packages/mind1/mind1/enrich/enrich.py` | Prompts, budgets, `PROMPT_VERSION`, the enrich gate |
| `packages/mind1/mind1/server/http.py` | HTTP transport, bearer auth, per-request index reload |
| `packages/mind1/mind1/server/tools/` | One module per MCP tool |
| `packages/mind1/pyproject.toml` | Dependencies, extras, console scripts |
| `ruff.toml` | Lint config for the whole repository, at the root on purpose |
| `.github/workflows/ci.yml` | The authoritative test and lint invocations |
| `CONTRIBUTING.md` | Adapter and resolver guides, and the conventions that matter |
| `docs/deployment.md` | Shared HTTP deployment and index refresh |

## Changing the enrichment tier

Two hashes gate re-enrichment, and getting them wrong means a change silently does nothing.

- **Content hash** covers what a summary is made of: prompt version, slug, exported names,
  README. A change here re-summarises, which costs an LLM call per object.
- **Embed hash** covers how the embedded text is assembled, including the vocabulary. A
  change here re-embeds only, with no LLM calls.

`TOKENS`, the per-kind output budget, is in **neither**. Changing a budget needs a manual
`PROMPT_VERSION` bump or it will be skipped on every existing index, and nothing warns you.

`PROMPT_VERSION` values are hashed without the prompt text, so never reuse a value that has
been published: an index sitting on that value will match and keep its old summaries.

## Do not touch

- `docs/tools.md` and `docs/index.md` — generated. Regenerate with
  `python -m mind1.server.toolsdoc > docs/tools.md`, or CI fails.
- `fleet.db`, `data/`, `*.db` — local indexes, gitignored. Never commit one.
- `cli/`, `examples/`, `.eng_team/`, `.context/` — untracked local scratch.
- `packages/mind1/build/` — build output; edits there do nothing.
- The `tree-sitter-language-pack<1.24` pin — read the comment first.

## Public repository

This repository is public (`github.com/tata1mg/mind1`). Nothing below may appear in source,
comments, tests, fixtures, commit messages, issues or PR descriptions:

- internal service, repository, team or project names;
- internal URLs or hostnames: wikis, dashboards, ticket systems, private hosts, IPs;
- ticket identifiers; employee names or email addresses;
- numbers measured on a private estate, stated as general truth.

A measurement from a private deployment may be used **if attributed** so a reader cannot
mistake it for their own: "on one private fleet of about 200 repositories". Never state such
a number as what the reader will see.

Reproductions must be rewritten as neutral synthetic examples. A snippet pasted from an
internal file is the most common way a name escapes.

This is also the "stay generic" rule from `CONTRIBUTING.md` in another form: an adapter rule
that would only ever fire on one company's repository belongs in the LLM gap-filler or a
`mind1.yaml` declaration, not in the core.

## Deployment

docker_compose_file: docker-compose.yml
dockerfile: Dockerfile
health_check_endpoint: /healthz

environments:
  local:
    port: 8081

# Compose defines two services: `index` (one-shot build-and-rename) and `serve`.
# The host port follows ${MIND1_PORT:-8081}.
# staging and prod are not configured here.
