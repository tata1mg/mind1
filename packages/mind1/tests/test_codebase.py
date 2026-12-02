"""Which indexed code a service node is made of.

A service and its code are the same thing until one repository is deployed more than once.
These tests pin the indirection that separates them, and in particular that it changes
nothing for a repository deployed once, which is every repository that does not declare
deployments.
"""
from __future__ import annotations

from mind1.codebase import CODEBASE, codebase_of, interface_prefix, symbol_prefix
from mind1.store.models import KnowledgeObject, Relationship
from mind1.store.sqlite import SqliteStore


def _rel(frm: str, rel: str, to: str) -> Relationship:
    return Relationship(frm, rel, to, "static", {"confidence": "high"})


def _obj(store, gid: str, payload: dict | None = None) -> None:
    otype, _, local = gid.partition(":")
    store.upsert_object(KnowledgeObject(otype, local, local, None, "unknown", "static",
                                        "index", None, None, payload or {}))


def test_a_service_is_its_own_codebase_by_default():
    s = SqliteStore(":memory:")
    _obj(s, "service:orders", {CODEBASE: "orders"})
    assert codebase_of(s, "service:orders") == "orders"


def test_an_index_built_before_this_existed_still_resolves():
    """No payload key, so the slug is the answer. This is what makes the change need no
    re-index."""
    s = SqliteStore(":memory:")
    _obj(s, "service:orders", {"root": "/repos/orders"})
    assert codebase_of(s, "service:orders") == "orders"


def test_a_deployment_points_at_the_codebase_it_is_made_of():
    s = SqliteStore(":memory:")
    _obj(s, "service:orders_api", {CODEBASE: "orders"})
    _obj(s, "service:orders_worker", {CODEBASE: "orders"})
    assert codebase_of(s, "service:orders_api") == "orders"
    assert codebase_of(s, "service:orders_worker") == "orders"


def test_a_library_resolves_the_same_way():
    s = SqliteStore(":memory:")
    _obj(s, "library:commonutils", {CODEBASE: "commonutils"})
    assert codebase_of(s, "library:commonutils") == "commonutils"
    # and by bare slug, since callers hold ids of several shapes
    assert codebase_of(s, "commonutils") == "commonutils"


def test_an_unknown_slug_falls_back_to_itself_rather_than_failing():
    """Callers use this to build an id prefix. Raising here would turn a missing service
    into an exception inside a read that should return `not_found`."""
    s = SqliteStore(":memory:")
    assert codebase_of(s, "service:nosuchthing") == "nosuchthing"


def test_the_prefixes_are_the_ids_the_loaders_write():
    """Guards the one thing that would silently return nothing: a prefix that does not
    match what `loaders.interfaces` and `loaders.callgraph` actually wrote."""
    from mind1.loaders import callgraph as cg
    from mind1.loaders import interfaces as iface
    assert symbol_prefix("orders") == cg.node_prefix("orders")
    assert interface_prefix("orders") == iface.node_prefix("orders")


def test_list_interfaces_reads_through_the_codebase():
    from mind1.service.relationships import RelationshipService

    s = SqliteStore(":memory:")
    _obj(s, "service:orders_api", {CODEBASE: "orders"})
    _obj(s, "interface:orders:get-v1-orders",
         {"type": "rest", "method": "GET", "path": "/v1/orders", "handler": "list_orders"})
    s.commit()

    out = RelationshipService(s, s).list_interfaces("service:orders_api")

    assert out["status"] == "ok"
    assert [i["path"] for i in out["interfaces"]] == ["/v1/orders"]


def test_two_deployments_of_one_codebase_see_the_same_interfaces():
    """Until a deployment narrows its routes by path, each owns all of them. The point of
    the indirection is that they share one copy rather than holding three."""
    from mind1.service.relationships import RelationshipService

    s = SqliteStore(":memory:")
    _obj(s, "service:orders_api", {CODEBASE: "orders"})
    _obj(s, "service:orders_worker", {CODEBASE: "orders"})
    _obj(s, "interface:orders:get-v1-orders",
         {"type": "rest", "method": "GET", "path": "/v1/orders", "handler": "list_orders"})
    s.commit()

    svc = RelationshipService(s, s)
    api = svc.list_interfaces("service:orders_api")
    worker = svc.list_interfaces("service:orders_worker")

    assert api["interfaces"] == worker["interfaces"]
    assert len(s.list_objects("interface")) == 1, "one stored copy, not one per deployment"


def test_indexing_records_the_codebase(tmp_path):
    """The pointer has to be written, or every lookup silently falls back to the slug and
    the indirection does nothing."""
    from mind1.indexing import index_repo

    repo = tmp_path / "orders"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "main.py").write_text("def handler():\n    return 1\n")
    store = SqliteStore(str(tmp_path / "x.db"))
    index_repo(repo, store)

    svc = store.get("service:orders")
    assert svc is not None
    assert svc.payload[CODEBASE] == "orders"


# --- reading a deployment back to the repository it is made of -------------
def _deployed(store, codebase: str, names: list, counts=(10, 3)) -> None:
    """A codebase object plus one service node per deployment, as indexing writes them."""
    _obj(store, f"codebase:{codebase}",
         {"root": f"/repos/{codebase}", "deployments": names,
          "symbol_count": counts[0], "interface_count": counts[1]})
    for n in names:
        _obj(store, f"service:{n}", {CODEBASE: codebase, "symbol_count": counts[0],
                                     "interface_count": counts[1]})


def test_a_caller_can_tell_which_repository_a_deployment_belongs_to():
    """The answer to "what breaks if I change this" is a list of places to edit, and a
    deployment is not one. Ten deployments of one repository are one edit. Without this the
    only route from a name back to a repository is guessing at a shared prefix, which fails
    exactly where it matters: a repository is routinely deployed under names that share
    nothing with its own, as `falcon` is deployed here as `osprey` and `osprey_worker`."""
    from mind1.service.relationships import RelationshipService

    s = SqliteStore(":memory:")
    _deployed(s, "falcon", ["osprey", "osprey_worker"])
    _obj(s, "service:caller", {})
    s.replace_edges("static", [], [_rel("service:osprey_worker", "calls",
                                        "service:caller")])
    s.commit()

    up = RelationshipService(s, s).for_object("service:caller")["upstream"]

    assert [u["name"] for u in up] == ["osprey_worker"]
    assert up[0][CODEBASE] == "falcon", "nothing about the name says this"


def test_the_codebase_is_left_out_when_it_is_the_name():
    """Absence means they are the same, so a caller's rule is "codebase if present, else
    name". Emitting it for every single-deployment service would be pure repetition on a
    response that lists the whole fleet."""
    from mind1.service.relationships import RelationshipService

    s = SqliteStore(":memory:")
    _obj(s, "service:orders", {CODEBASE: "orders"})
    _obj(s, "service:caller", {})
    s.replace_edges("static", [], [_rel("service:orders", "calls", "service:caller")])
    s.commit()

    up = RelationshipService(s, s).for_object("service:caller")["upstream"]
    assert CODEBASE not in up[0]


def test_a_deployment_is_told_what_else_runs_its_code():
    """A caller holding one deployment is usually about to ask what else runs this code,
    and the alternative is listing every service in the fleet to find out."""
    from mind1.service.relationships import RelationshipService

    s = SqliteStore(":memory:")
    _deployed(s, "falcon", ["osprey", "osprey_worker"])
    s.commit()

    out = RelationshipService(s, s).for_object("service:osprey")
    assert out[CODEBASE] == "falcon"
    assert out["deployments_of_this_codebase"] == ["osprey", "osprey_worker"]


def test_a_service_deployed_once_is_told_nothing_extra():
    from mind1.service.relationships import RelationshipService

    s = SqliteStore(":memory:")
    _obj(s, "service:orders", {CODEBASE: "orders"})
    s.commit()

    out = RelationshipService(s, s).for_object("service:orders")
    assert "deployments_of_this_codebase" not in out


def test_list_services_carries_the_codebase():
    from mind1.service.relationships import RelationshipService

    s = SqliteStore(":memory:")
    _deployed(s, "falcon", ["osprey", "osprey_worker"])
    s.commit()

    rows = {r["name"]: r for r in RelationshipService(s, s).list_services()["services"]}
    assert rows["osprey"][CODEBASE] == "falcon"
    assert rows["osprey_worker"][CODEBASE] == "falcon"


def test_the_fleet_graph_groups_declared_deployments_as_fact_not_suspicion():
    """`likely_duplicate_deployments` guesses from identical symbol and interface counts.
    Declared deployments match that signature exactly, so without excluding them every
    declared group would be reported a second time as a suspicion, which reads as though
    mind1 does not know its own index."""
    from mind1.service.relationships import RelationshipService

    s = SqliteStore(":memory:")
    _deployed(s, "falcon", ["osprey", "osprey_worker"])
    s.commit()

    g = RelationshipService(s, s).graph()

    assert g["deployments_of_one_codebase"] == {
        "falcon": ["service:osprey", "service:osprey_worker"]}
    assert g["likely_duplicate_deployments"] == []
    assert "Group by codebase" in g["note"]


def test_the_guess_still_covers_repositories_that_declare_nothing():
    from mind1.service.relationships import RelationshipService

    s = SqliteStore(":memory:")
    _obj(s, "service:shop_web", {"symbol_count": 9, "interface_count": 4})
    _obj(s, "service:shop_worker", {"symbol_count": 9, "interface_count": 4})
    s.commit()

    g = RelationshipService(s, s).graph()
    assert g["likely_duplicate_deployments"] == [["service:shop_web", "service:shop_worker"]]
    assert "mind1.yaml" in g["note"]
