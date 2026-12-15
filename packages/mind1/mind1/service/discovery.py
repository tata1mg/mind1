"""DiscoveryService — semantic (natural-language) lookup over enrichments.

Embeds the query with the SAME model used at enrich time, brute-force cosine over the
stored enrichment vectors, then hydrates hits with name + summary. Requires an embedder
(the enrichment tier); without one, the tools report themselves unavailable.
"""
from __future__ import annotations

import os
import re
from typing import Any, Optional

from ..enrich.providers import EmbeddingProvider
from ..store.base import KnowledgeStore, SemanticStore

#: How many candidates to score before taking the top `limit`. Reranking can only reorder
#: what it is given, and the object it should promote is often outside the first few.
RERANK_POOL = int(os.environ.get("MIND1_RERANK_POOL", "25"))
#: Weight on term coverage, relative to cosine. Deliberately small. Cosine carries the
#: meaning and this only breaks the ties cosine cannot: on one private fleet the top five
#: libraries for a query spanned 0.04, so a tenth of that is enough to reorder them and
#: not enough to float something the embedding considered unrelated.
RERANK_WEIGHT = float(os.environ.get("MIND1_RERANK_WEIGHT", "0.05"))

_WORD = re.compile(r"[a-z0-9]+")
#: Words that carry no discriminating signal. Short, and about English rather than about
#: any one fleet: a list tuned to the vocabulary of one estate would rank that estate well
#: and every other one worse.
_STOP = frozenset((
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "how",
    "in", "is", "it", "of", "on", "or", "that", "the", "this", "to", "what", "which",
    "with", "does", "do", "any", "all", "its",
))


def _terms(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _STOP and len(w) > 1}


def _coverage(query_terms: set[str], text: str) -> float:
    """What share of the query's distinct words the candidate's own text contains.

    Cosine over a summary-length text cannot separate "HTTP client" from "HTTP server":
    both are mostly the same words in the same proportions, and the embedding of a long
    document averages its sentences until the one distinguishing clause stops moving the
    vector much. Coverage is blunt but it reads the words themselves, so a summary that
    never says "client" scores below one that does, whatever the prose around it.

    Deliberately not a frequency measure. Rewarding repetition would promote a library
    that exports a dozen classes with the same word in their names, which is the problem
    this is here to solve rather than a solution to it.
    """
    if not query_terms:
        return 0.0
    return len(query_terms & _terms(text)) / len(query_terms)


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
        hits = self.semantic.search(vec, object_type, self.embedder.model,
                                    max(limit, RERANK_POOL))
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
        qterms = _terms(query)
        scored = []
        for oid, score in hits:
            obj = self.knowledge.get(oid)
            summary = (self.semantic.summary_of(oid)
                       if hasattr(self.semantic, "summary_of") else None)
            # The name counts as well as the summary. A library can be called exactly what
            # the query asks for and describe itself in other words entirely.
            cover = _coverage(qterms, f"{obj.name if obj else ''} {oid} {summary or ''}")
            scored.append((score + RERANK_WEIGHT * cover, score, cover, oid, obj, summary))
        # Cosine breaks its own ties, so an identical coverage score cannot reorder two
        # objects the embedding already separated.
        scored.sort(key=lambda r: (-r[0], -r[1], r[3]))

        results = []
        for blended, score, cover, oid, obj, summary in scored[:limit]:
            results.append({"id": oid, "type": object_type,
                            "name": obj.name if obj else None,
                            "summary": summary,
                            "score": round(blended, 4),
                            # Both parts, so a caller can see which one put this here and
                            # is not left guessing why the order is what it is.
                            "similarity": round(score, 4),
                            "term_coverage": round(cover, 4)})
        return {"status": "ok", "query": query, "count": len(results),
                # How many objects of this kind the query was scored against. An agent
                # reading three results cannot otherwise tell a shortlist out of thousands
                # from the whole of a small corpus.
                "indexed": indexed, "results": results}
