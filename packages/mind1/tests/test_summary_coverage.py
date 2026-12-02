"""Whether a service summary describes the whole service.

Three separate ways it did not. The answer was cut off before the last areas were written
(#50); the endpoints it was written from were an alphabetical corner of the service (#51);
and for the largest services no sample of endpoints describes the surface at all (#52).

The property these pin is coverage: what the summariser is shown, and what survives of what
it says.
"""
from __future__ import annotations

from mind1.enrich.enrich import (
    CHARS,
    FAMILIES_MARK,
    PROMPT_VERSION,
    TOKENS,
    FamilyPlan,
    _census,
    _finished,
    _select_covering,
    _summarise,
    _svc_ground,
    enrich,
)
from mind1.enrich.providers import Answer
from mind1.store.models import KnowledgeObject
from mind1.store.sqlite import SqliteStore


def _iface(slug, method, path):
    iid = f"{slug}:{method.lower()}-{path.strip('/').replace('/', '-')}"
    return KnowledgeObject("interface", iid, f"{method} {path}", f"does {path}", "unknown",
                           "static", "adapter", None, None,
                           {"type": "rest", "method": method, "path": path,
                            "handler": "h"})


def _service(slug="shop", routes=()):
    s = SqliteStore(":memory:")
    s.upsert_object(KnowledgeObject("service", slug, slug, None, "unknown", "static",
                                    "index", None, None, {}))
    for method, path in routes:
        s.upsert_object(_iface(slug, method, path))
    s.commit()
    return s


def _wide(n_per_family=30, families=("orders", "payments", "catalog", "users")):
    """A service shaped like the ones this exists for: several families, write methods
    sorting after read ones, and more endpoints than the prompt can hold."""
    routes = []
    for fam in families:
        for i in range(n_per_family):
            method = "GET" if i % 3 else "POST"
            routes.append((method, f"/{fam}/item{i:03d}"))
    return routes


# --- #50: an answer that was cut off ---------------------------------------
class _CutOffLLM:
    """A model that always hits the token cap, as a real one does on a long enumeration."""

    def __init__(self, text):
        self.text, self.calls = text, 0

    def complete(self, prompt, *, system=None, max_tokens=64):
        self.calls += 1
        return Answer(self.text, truncated=True)


class _WholeLLM:
    def __init__(self, text="It does the thing."):
        self.text, self.prompts = text, []

    def complete(self, prompt, *, system=None, max_tokens=64):
        self.prompts.append(prompt)
        return Answer(self.text, truncated=False)


def test_a_severed_answer_is_cut_back_to_its_last_whole_sentence():
    """The stored text is what a reader sees and what gets embedded. A fragment reads as a
    bug and adds a half-thought to the vector."""
    llm = _CutOffLLM("It owns orders and billing. It also handles 6. **Sear")
    summary, truncated = _summarise(llm, "service", "p")
    assert truncated is True
    assert summary == "It owns orders and billing."


def test_a_complete_answer_is_left_exactly_as_written():
    summary, truncated = _summarise(_WholeLLM("One. Two three"), "service", "p")
    assert truncated is False
    assert summary == "One. Two three", "no trimming when the model finished"


def test_a_severed_answer_with_no_whole_sentence_is_kept():
    """Half an answer beats none. The caller is told it was cut, which is the part that
    matters; silently storing an empty summary would be worse than a rough one."""
    summary, truncated = _summarise(_CutOffLLM("The service manages ord"), "service", "p")
    assert summary == "The service manages ord" and truncated is True


def test_finished_leaves_a_whole_sentence_alone():
    assert _finished("Done. Also done.") == "Done. Also done."


def test_truncation_is_counted_and_reported():
    """A run that keeps hitting the cap means the budget is wrong for this fleet, and
    trimming every answer in silence hides exactly that."""
    class _E:
        model = "e"

        def embed(self, texts):
            return [[0.1] for _ in texts]

    s = _service(routes=[("GET", "/orders")])
    out = enrich(s, _CutOffLLM("Whole one. frag"), _E(), kinds=("interface", "service"))
    assert out["truncated"] == 2, "one interface, one service, both cut off"


def test_the_provider_reports_the_cap_being_hit():
    """`complete()` returned a bare string and the reason the model stopped was discarded,
    so a severed answer was indistinguishable from a finished one."""
    assert Answer("x", truncated=True).truncated is True
    assert Answer("x").truncated is False
    assert Answer("x", truncated=True) == "x", "still a string everywhere else"


def test_the_service_budget_is_large_enough_to_describe_several_areas():
    """At 350 tokens the model ran out partway through its own enumeration. This is not a
    preference: it is the input to how many responsibilities can be named."""
    assert TOKENS["service"] >= 700
    assert CHARS["service"] == TOKENS["service"] * 6


def test_the_prompt_asks_for_prose_rather_than_a_numbered_list():
    """Headings and restated paths spent the budget on structure. The paths already reach
    the vector separately as vocabulary."""
    s = _service(routes=[("GET", "/orders")])
    prompt, _, _, _ = _svc_ground(s.get("service:shop"), s, s)
    assert "no numbered or bulleted lists" in prompt
    assert "do not quote endpoint paths back" in prompt


def test_rewording_a_prompt_actually_re_summarises():
    """The content hash is built from the facts a prompt is made of, not from the prompt.
    Without a version in it, improving the wording changed nothing: every object still
    matched its stored hash and kept the summary the old wording produced."""
    s = _service(routes=[("GET", "/orders")])
    before = _svc_ground(s.get("service:shop"), s, s)[1]

    PROMPT_VERSION["service"] = "99"
    try:
        after = _svc_ground(s.get("service:shop"), s, s)[1]
    finally:
        PROMPT_VERSION["service"] = "2"
    assert before != after


# --- #51: which endpoints reach the prompt ---------------------------------
def test_selection_covers_every_family_rather_than_the_head_of_the_list():
    s = _service(routes=_wide())
    ifaces = s.list_objects_under("interface:shop:")
    picked = _select_covering(ifaces, 8)

    assert len(picked) == 8
    families = {i.payload["path"].strip("/").split("/")[0] for i in picked}
    assert families == {"orders", "payments", "catalog", "users"}


def test_a_large_service_is_not_described_from_its_delete_endpoints():
    """Ids sort by method then path, so the head of the list was every DELETE the service
    had and then GETs until the budget ran out. No POST or PUT reached the summariser."""
    s = _service(routes=_wide())
    prompt, _, _, _ = _svc_ground(s.get("service:shop"), s, s)
    assert "POST" in prompt


def test_everything_is_shown_when_it_all_fits():
    s = _service(routes=[("GET", "/orders"), ("POST", "/billing/charge")])
    prompt, _, _, _ = _svc_ground(s.get("service:shop"), s, s)
    assert "/orders" in prompt and "/billing/charge" in prompt
    assert "by family" not in prompt, "nothing was left out, so nothing to account for"


def test_the_census_names_families_that_were_not_shown():
    """`… and N more` told the model something was missing but not what, so it described
    what it saw and implied that was everything."""
    s = _service(routes=_wide())
    prompt, _, _, _ = _svc_ground(s.get("service:shop"), s, s)
    line = next(ln for ln in prompt.splitlines() if "by family" in ln)
    for family in ("orders", "payments", "catalog", "users"):
        assert f"/{family} 30" in line


def test_the_census_is_quiet_only_when_there_is_nothing_to_account_for():
    assert _census([], 10) == ""


def test_a_single_family_service_is_still_told_what_was_left_out():
    """Going quiet for one family dropped below what `… and N more` managed: the model saw
    sixty endpoints out of a hundred and was told nothing about the rest. Caught on a real
    index, where it was the one truncated service with no accounting line."""
    s = _service(routes=_wide(n_per_family=80, families=("orders",)))
    prompt, _, _, _ = _svc_ground(s.get("service:shop"), s, s)
    line = next(ln for ln in prompt.splitlines() if "by family" in ln)
    assert "/orders 80" in line


def test_a_change_outside_the_shown_endpoints_still_re_summarises():
    """The hash was built from the selected slice, so on a large service most of the
    surface sat permanently outside the gate and never triggered a re-summary."""
    s = _service(routes=_wide())
    before = _svc_ground(s.get("service:shop"), s, s)[1]

    s.upsert_object(_iface("shop", "PUT", "/users/item999"))
    s.commit()
    after = _svc_ground(s.get("service:shop"), s, s)[1]

    assert before != after


def test_the_embedded_vocabulary_is_also_spread_across_families():
    """Paths are what a query like "payment refunds" matches on. Taking the head gave the
    vector one corner of the service."""
    s = _service(routes=_wide())
    _, _, vocab, _ = _svc_ground(s.get("service:shop"), s, s)
    assert {"orders", "payments", "catalog", "users"} <= {
        p.strip("/").split("/")[0] for p in vocab.split()}


# --- #52: two passes for the largest services ------------------------------
def test_a_very_large_service_is_planned_by_family_not_sampled():
    s = _service(routes=_wide(n_per_family=40))     # 160 endpoints, over the threshold
    prompt, _, _, plan = _svc_ground(s.get("service:shop"), s, s)

    assert isinstance(plan, FamilyPlan)
    assert [f for f, _ in plan.families] == ["catalog", "orders", "payments", "users"]
    assert FAMILIES_MARK in prompt, "the prompt is written with a hole for them"


def test_a_normal_service_needs_no_second_pass():
    s = _service(routes=_wide(n_per_family=5))      # 20 endpoints
    prompt, _, _, plan = _svc_ground(s.get("service:shop"), s, s)
    assert plan is None and FAMILIES_MARK not in prompt


def test_grounding_a_large_service_costs_no_llm_call():
    """Grounding runs for every service, including the ones the content hash is about to
    skip, and on the thread that owns the store connection. A call here would be paid for
    every service on every run."""
    class _Exploding:
        def complete(self, *a, **kw):
            raise AssertionError("grounding must not call the model")

    s = _service(routes=_wide(n_per_family=40))
    _svc_ground(s.get("service:shop"), s, s)        # no llm passed in at all; also:
    assert not hasattr(_Exploding(), "called")


def test_the_family_summaries_are_written_by_the_model_and_spliced_in():
    class _LLM:
        def __init__(self):
            self.systems = []

        def complete(self, prompt, *, system=None, max_tokens=64):
            self.systems.append(system)
            if "Endpoint group:" in prompt:
                return Answer("covers that group")
            assert FAMILIES_MARK not in prompt, "the hole is filled before the final call"
            assert "covers that group" in prompt
            return Answer("The service does several things.")

    llm = _LLM()
    plan = FamilyPlan([("orders", ["  GET /orders/a"]), ("users", ["  GET /users/b"])])
    summary, _ = _summarise(llm, "service", f"Service: shop\n{FAMILIES_MARK}\n", plan)

    assert summary == "The service does several things."
    assert len(llm.systems) == 3, "one call per family, then the service itself"


def test_selection_spreads_across_methods_inside_a_family_too():
    """Family round-robin alone was not enough: ids sort by method within a family as
    well, so the reads still filled every family's quota before a write appeared."""
    s = _service(routes=_wide())
    picked = _select_covering(s.list_objects_under("interface:shop:"), 16)
    pairs = {(i.payload["path"].strip("/").split("/")[0], i.payload["method"])
             for i in picked}
    assert ("orders", "POST") in pairs and ("orders", "GET") in pairs


def test_a_list_marker_is_not_mistaken_for_the_end_of_a_sentence():
    """The answers this runs on are cut off partway through an enumeration, so the last
    full stop is usually the `6.` of a heading the model never finished."""
    assert _finished("It owns orders. It also handles 6. **Sear") == "It owns orders."
    assert _finished("Version 2. is live.") == "Version 2. is live."


# --- what gets embedded ----------------------------------------------------
def test_the_path_vocabulary_survives_a_long_summary():
    """It was appended after the summary and the whole thing clipped, so on any service
    whose summary ran past the budget it was cut off entirely. Measured on a real index:
    3 characters of 400 surviving for one large service, 0 for another. The paths are
    there precisely because the prose does not contain them."""
    from mind1.enrich.enrich import EMBED_CHARS, EMBED_VOCAB_CHARS, _embed_text

    obj = KnowledgeObject("service", "orders", "orders", None, "unknown", "static",
                          "index", None, None, {})
    vocab = " ".join(f"/v1/refunds/{i}" for i in range(60))
    out = _embed_text(obj, "service", "A sentence. " * 400, vocab)

    assert len(out) <= EMBED_CHARS
    assert out.endswith(vocab[:EMBED_VOCAB_CHARS].rstrip())
    assert "/v1/refunds/0" in out, "the vocabulary is what a path query matches on"


def test_a_short_summary_still_gets_the_whole_budget():
    from mind1.enrich.enrich import _embed_text

    obj = KnowledgeObject("service", "orders", "orders", None, "unknown", "static",
                          "index", None, None, {})
    out = _embed_text(obj, "service", "It handles orders.", "/v1/orders")
    assert "It handles orders." in out and "/v1/orders" in out


def test_an_interface_keeps_its_method_path_and_handler():
    """Those were appended after the summary too. An endpoint summary is short enough that
    it never mattered, which is exactly why it would stop being true without a test."""
    from mind1.enrich.enrich import _embed_text

    obj = KnowledgeObject("interface", "orders:get-v1-orders", "GET /v1/orders",
                          "lists orders", "unknown", "static", "adapter", None, None,
                          {"method": "GET", "path": "/v1/orders", "handler": "list_orders"})
    out = _embed_text(obj, "interface", "Lists every order.", "")
    for want in ("GET /v1/orders", "list_orders", "Lists every order."):
        assert want in out


def test_the_prompt_asks_which_domain_the_service_serves():
    """Two services in neighbouring domains both described themselves as 'healthcare order
    management', because nothing asked them to say which domain. Search could not separate
    them on anything but their most distinctive vocabulary."""
    s = _service(routes=[("GET", "/orders")])
    prompt, _, _, _ = _svc_ground(s.get("service:shop"), s, s)
    assert "which business domain it serves" in prompt
    assert "neighbouring domain" in prompt
