"""Service-graph MCP tools: enumerate services and read the cross-repo dependency graph."""
from __future__ import annotations

from ...server.app import ServiceContext
from ._offload import offloaded


def _serving() -> dict:
    """The pin this request is being answered from, or the live index.

    Imported lazily and defensively: stdio has no routing at all, and a context built
    before pins existed has no registry.
    """
    try:
        from ..routing import current_alias
    except ImportError:  # pragma: no cover - server extra not installed
        return {"pin": None, "live": True}
    alias = current_alias.get()
    return {"pin": alias, "live": alias is None}


def register(mcp, ctx: ServiceContext) -> None:
    @mcp.tool()
    # The one tool measured to get slower with more threads: it returns the whole graph, and
    # assembling that response is Python dict and list construction, which holds the GIL.
    @offloaded(cpu_bound=True)
    def get_service_graph(min_confidence: str = "") -> dict:
        """THE WHOLE microservice dependency graph in one call — every service and every
        service-to-service edge across all repositories.

        Use this FIRST for any fleet-wide or cross-repository question: which service is
        depended on by the most others, what depends on X, what would break if X changed,
        which services are unused or isolated, how many services exist, which talk over
        HTTP vs queues. Answers these without reading any source files.

        Each service carries depends_on_count / depended_on_by_count, so ranking and
        fan-in/fan-out questions are answered directly from this one response. Each edge
        carries `relationship` (calls | publishes_to | shares_channel), a `confidence`, and
        the evidence that produced it (request paths, queue names, config keys).

        `min_confidence` optionally filters weaker edges: "high" or "corroborated".

        One repository is often deployed several times under different names, and each
        deployment is its own service here. A service carries `codebase` when it differs
        from its own name; its absence means they are the same. For one entry per
        repository, which is what a blast-radius or ranking question wants, group by
        `codebase` falling back to `name`. `deployments_of_one_codebase` gives that grouping
        directly for repositories that declare it, and `likely_duplicate_deployments` is a
        guess at the ones that do not.
        """
        return ctx.relationships.graph(min_confidence)

    @mcp.tool()
    @offloaded
    def get_index_info() -> dict:
        """When this index was built, and how much it covers.

        Worth checking before you trust an answer on a shared server: the index is a
        snapshot of the repositories at the moment it was built, so anything merged since
        is invisible to every other tool here. Also tells you how many services are
        covered, which is how you find out a repository was never indexed at all.

        `build_id` identifies this exact build. A harness running an evaluation should
        record it with each result, so the answer can be attributed to the index that
        produced it. `repositories` maps each indexed repository to the git commit it was
        built from; it is here and not on /healthz because it can run to hundreds of
        entries."""
        out = {"status": "ok", **ctx.store.index_info(),
               "repositories": ctx.store.repo_shas()}
        # Which index answered. Without this a result recorded against "the server" cannot
        # be attributed to anything, which is the whole reason pinning exists.
        out["serving"] = _serving()
        return out

    @mcp.tool()
    @offloaded
    def list_services() -> dict:
        """List every indexed microservice in this codebase, with interface and symbol
        counts. Use to discover what services exist before drilling in. For dependencies
        between them, prefer get_service_graph, which returns the whole mesh at once.

        A service carries `codebase` when it differs from its own name, meaning several
        deployments share one repository. Its absence means the two are the same."""
        return ctx.relationships.list_services()

    @mcp.tool()
    @offloaded
    def list_interfaces(service_id: str) -> dict:
        """Every interface a service exposes: id, method, path, handler, and provenance
        (`source` = static from the parsers, or llm from the grounded gap-filler). The
        entry point to get_endpoint_call_graph when you know the service but not the
        endpoint. `service_id` is fully-qualified (e.g. "service:orders")."""
        return ctx.relationships.list_interfaces(service_id)

    @mcp.tool()
    @offloaded
    def get_service_relationships(service_id: str) -> dict:
        """Dependencies of ONE service: `downstream` (services it calls or publishes to) and
        `upstream` (services that call it). Use for a single service; for questions spanning
        the whole fleet use get_service_graph instead, which returns everything in one call.

        `service_id` is fully-qualified (e.g. "service:orders"). Edges are derived
        deterministically from source and config, and each carries a confidence and the
        evidence that produced it.

        Each listed service carries `codebase` when it differs from its own name, because
        several deployments of one repository are one place to change: group by `codebase`
        falling back to `name` to count the repositories a change would touch. Where the
        subject is itself one of several deployments, `deployments_of_this_codebase` names
        the others."""
        return ctx.relationships.for_object(service_id)
