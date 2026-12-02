"""RelationshipService + service listing — reads over the cross-repo service graph."""
from __future__ import annotations

from typing import Any

from ..codebase import CODEBASE, codebase_of, interface_prefix
from ..store.base import KnowledgeStore, RelationshipStore


#: Rule for every response that names services: `codebase` appears only when it differs
#: from the service's own name, and its absence means the two are the same. A caller
#: grouping by "codebase if present, else name" gets one entry per repository without
#: special-casing anything.
#:
#: It is carried because the answer to "what breaks if I change this" is a list of places
#: to edit, and a deployment is not one of those: ten deployments of one repository are one
#: edit. Without the field the only route from a name back to a repository is guessing at a
#: shared prefix, and that guess is wrong exactly where it matters, since a repository is
#: often deployed under a name that has nothing to do with its own.
def _codebase(payload: dict, name: str) -> dict:
    cb = (payload or {}).get(CODEBASE)
    return {CODEBASE: cb} if cb and cb != name else {}


class RelationshipService:
    def __init__(self, relationships: RelationshipStore, knowledge: KnowledgeStore):
        self.relationships = relationships
        self.knowledge = knowledge

    def list_services(self) -> dict[str, Any]:
        # A store that can pull the two counts out of the payload itself does so; building
        # an object and parsing a JSON document per service in Python was most of the cost
        # of this call. Any store that cannot still answers the slower way.
        summaries = getattr(self.knowledge, "service_summaries", None)
        if summaries is not None:
            rows = summaries()
            return {"status": "ok", "count": len(rows),
                    "services": [{"id": i, "name": n, "interfaces": ifaces, "symbols": syms,
                                  **({CODEBASE: cb} if cb and cb != n else {})}
                                 for i, n, ifaces, syms, cb in rows]}
        objs = self.knowledge.list_objects("service")
        return {"status": "ok", "count": len(objs),
                "services": [{"id": o.id, "name": o.name,
                              "interfaces": o.payload.get("interface_count", 0),
                              "symbols": o.payload.get("symbol_count", 0),
                              **_codebase(o.payload, o.name)} for o in objs]}

    def graph(self, min_confidence: str = "") -> dict[str, Any]:
        """The whole service mesh in one response: every service and every edge.

        Exists because answering "which service is depended on most" by calling
        get_service_relationships once per service took 18-26 round trips in benchmarking.
        Fleet-wide questions want the fleet, not a walk over it.
        """
        order = {"config": 0, "direction-unknown": 0, "ambiguous": 1, "high": 2,
                 "corroborated": 3, "static": 2}
        floor = order.get(min_confidence, -1)
        svcs = self.knowledge.list_objects("service")
        ids = [o.id for o in svcs]
        edges, seen = [], set()
        for e in self.relationships.edges_batch(ids, None, "out"):
            if not (e.from_id.startswith("service:") and e.to_id.startswith("service:")):
                continue
            if e.from_id == e.to_id:
                continue
            conf = e.metadata.get("confidence", "")
            if order.get(conf, 99) < floor:
                continue
            key = (e.from_id, e.relationship, e.to_id)
            if key in seen:
                continue
            seen.add(key)
            row = {"from": e.from_id, "relationship": e.relationship, "to": e.to_id,
                   "confidence": conf}
            for k in ("via_paths", "channels", "via_hosts", "via_config_keys"):
                if e.metadata.get(k):
                    row[k] = e.metadata[k][:6]
            edges.append(row)
        inbound: dict[str, int] = {}
        outbound: dict[str, int] = {}
        for e in edges:
            outbound[e["from"]] = outbound.get(e["from"], 0) + 1
            inbound[e["to"]] = inbound.get(e["to"], 0) + 1
        # Teams routinely check the same repository out several times to deploy it as a web
        # service and a worker. Those appear here as separate services, so raw fan-in counts
        # double-count them.
        #
        # Where the repository declares its deployments the grouping is a fact and is
        # reported as one. The guess below then covers only what is left, which is what it
        # was always for: it reads identical symbol AND interface counts as a strong signal
        # of one codebase. Running it over declared deployments as well would report every
        # declared group a second time as a suspicion, which reads as though mind1 does not
        # know its own index.
        declared: dict = {}
        for o in svcs:
            cb = (o.payload or {}).get(CODEBASE)
            if cb and cb != o.name:
                declared.setdefault(cb, []).append(o.id)
        for o in svcs:
            cb = (o.payload or {}).get(CODEBASE)
            if cb in declared and o.id not in declared[cb]:
                declared[cb].append(o.id)
        groups: dict = {}
        for o in svcs:
            if (o.payload or {}).get(CODEBASE) in declared:
                continue
            sig = (o.payload.get("symbol_count", 0), o.payload.get("interface_count", 0))
            if sig != (0, 0):
                groups.setdefault(sig, []).append(o.id)
        dupes = [sorted(v) for v in groups.values() if len(v) > 1]

        return {
            "status": "ok",
            "service_count": len(svcs), "edge_count": len(edges),
            "deployments_of_one_codebase": {k: sorted(v) for k, v in sorted(declared.items())},
            "likely_duplicate_deployments": dupes,
            "note": " ".join(filter(None, [
                ("Each service carries `codebase` when it differs from its own name. Group "
                 "by codebase, falling back to name, for one entry per repository: counts "
                 "below treat every deployment as separate, and a repository deployed ten "
                 "times would otherwise rank ten times."
                 ) if declared else "",
                ("Services in likely_duplicate_deployments share a symbol and interface "
                 "count, so they are probably one codebase deployed more than once. Declare "
                 "`deployments` in mind1.yaml to turn that guess into a fact."
                 ) if dupes else ""])),
            "services": [{"id": o.id, "name": o.name,
                          "interfaces": o.payload.get("interface_count", 0),
                          "symbols": o.payload.get("symbol_count", 0),
                          "depends_on_count": outbound.get(o.id, 0),
                          "depended_on_by_count": inbound.get(o.id, 0),
                          **_codebase(o.payload, o.name)} for o in svcs],
            "edges": sorted(edges, key=lambda r: (r["from"], r["to"])),
        }

    def list_interfaces(self, service_id: str) -> dict[str, Any]:
        svc = self.knowledge.get(service_id)
        if svc is None or svc.object_type != "service":
            seg = service_id.split(":")[-1]
            resp = {"status": "not_found", "id": service_id, "expected_format": "service:<slug>"}
            hits = self.knowledge.find_ids(seg, "service", limit=5)
            if hits:
                resp["did_you_mean"] = hits
            return resp
        # Interfaces are filed under the codebase, which for a repository deployed once
        # is the service's own slug. See mind1.codebase.
        prefix = interface_prefix(codebase_of(self.knowledge, svc.object_id))
        # Ids are `<type>:<slug>:<rest>`, so one service's interfaces are a contiguous run
        # on the primary key. Scanning every interface in the fleet and filtering in Python
        # took 111ms to return a single row.
        under = getattr(self.knowledge, "list_objects_under", None)
        objs = (under(prefix) if under
                else [o for o in self.knowledge.list_objects("interface")
                      if o.id.startswith(prefix)])
        objs.sort(key=lambda o: (o.payload.get("type") or "", o.payload.get("path") or "",
                                 o.payload.get("method") or ""))
        rows = []
        for o in objs:
            p = o.payload
            row = {"id": o.id, "name": o.name, "type": p.get("type"), "method": p.get("method"),
                   "path": p.get("path"), "handler": p.get("handler"), "source": o.source,
                   "evidence": p.get("evidence") or []}
            if p.get("confidence"):
                row["confidence"] = p["confidence"]
            rows.append(row)
        return {"status": "ok", "service_id": service_id, "count": len(rows), "interfaces": rows}

    def for_object(self, object_id: str) -> dict[str, Any]:
        edges = self.relationships.edges_of(object_id, "both")
        neighbor_ids = {(e.to_id if e.from_id == object_id else e.from_id) for e in edges}
        neighbors = {o.id: o for o in self.knowledge.get_many(list(neighbor_ids))}

        def card(nid: str, e) -> dict[str, Any]:
            o = neighbors.get(nid)
            out = {"id": nid, "type": o.object_type if o else None,
                   "name": o.name if o else None, "relationship": e.relationship,
                   "source": e.source,
                   **(_codebase(o.payload, o.name) if o else {})}
            if e.metadata:
                out["metadata"] = e.metadata
            return out

        if self.knowledge.get(object_id) is None:
            seg = object_id.split(":")[-1]
            hits = self.knowledge.find_ids(seg, "service", limit=5)
            resp = {"status": "not_found", "id": object_id,
                    "expected_format": "service:<slug>"}
            if hits:
                resp["did_you_mean"] = hits
            return resp

        me = self.knowledge.get(object_id)
        resp: dict[str, Any] = {"status": "ok", "id": object_id}
        # The subject gets its siblings outright rather than only its codebase name. A
        # caller holding one deployment is usually about to ask what else runs this code,
        # and the alternative is listing every service in the fleet to find out.
        cb = (me.payload or {}).get(CODEBASE) if me else None
        if cb:
            home = self.knowledge.get(f"codebase:{cb}")
            siblings = sorted((home.payload or {}).get("deployments") or []) if home else []
            if len(siblings) > 1 or cb != me.name:
                resp[CODEBASE] = cb
                resp["deployments_of_this_codebase"] = siblings
        resp["downstream"] = [card(e.to_id, e) for e in edges if e.from_id == object_id]
        resp["upstream"] = [card(e.from_id, e) for e in edges if e.to_id == object_id]
        return resp
