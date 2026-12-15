"""DiscoveryService — semantic (natural-language) lookup over enrichments.

Embeds the query with the SAME model used at enrich time, brute-force cosine over the
stored enrichment vectors, then hydrates hits with name + summary. Requires an embedder
(the enrichment tier); without one, the tools report themselves unavailable.
"""
from __future__ import annotations

from typing import Any, Optional

from ..enrich.providers import EmbeddingProvider
from ..store.base import KnowledgeStore, SemanticStore


class DiscoveryService:
    def __init__(self, semantic: SemanticStore, knowledge: KnowledgeStore,
                 embedder: Optional[EmbeddingProvider]):
        self.semantic = semantic
        self.knowledge = knowledge
        self.embedder = embedder

    def discover(self, query: str, object_type: str, limit: int = 5) -> dict[str, Any]:
        if self.embedder is None:
            return {"status": "unavailable",
                    "reason": "semantic search needs an embedding model — run `mind1 enrich` "
                              "and start the server with --embed-model"}
        vec = self.embedder.embed([query])[0]
        hits = self.semantic.search(vec, object_type, self.embedder.model, limit)
        # An empty hit list has two causes and a caller cannot tell them apart from the
        # result alone. Nothing scored, which is a fact about the fleet, or this kind holds
        # no vectors at all, which is a fact about the index. Reporting the second as a
        # successful empty search reads as "this fleet has no such thing", which is a much
        # stronger claim than the index can support, and it hides an enrich run that never
        # covered the kind.
        indexed = self.semantic.enrichment_count(object_type, self.embedder.model)
        if not indexed:
            return {"status": "unavailable", "query": query, "count": 0, "indexed": 0,
                    "reason": f"no {object_type} summaries in this index, so nothing can "
                              f"match. The index may hold {object_type} objects that "
                              f"`mind1 enrich` has not covered; this is not evidence that "
                              f"the fleet has no {object_type}."}
        results = []
        for oid, score in hits:
            obj = self.knowledge.get(oid)
            results.append({"id": oid, "type": object_type,
                            "name": obj.name if obj else None,
                            "summary": self.semantic.summary_of(oid)
                            if hasattr(self.semantic, "summary_of") else None,
                            "score": round(score, 4)})
        return {"status": "ok", "query": query, "count": len(results),
                # How many objects of this kind the query was scored against. An agent
                # reading three results cannot otherwise tell a shortlist out of thousands
                # from the whole of a small corpus.
                "indexed": indexed, "results": results}
