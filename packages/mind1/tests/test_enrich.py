"""Enrichment tier: gated summary+embed, semantic discovery ranking, survives re-index."""
from __future__ import annotations

import pytest
from mind1.enrich.enrich import enrich
from mind1.service.discovery import DiscoveryService
from mind1.store.models import KnowledgeObject
from mind1.store.sqlite import SqliteStore

_VOCAB = ["orders", "billing", "email", "health", "user"]


class FakeLLM:
    """Summary echoes the endpoint path so it carries the path's words for ranking."""
    def __init__(self):
        self.calls = 0

    def complete(self, prompt, *, system=None, max_tokens=64):
        self.calls += 1
        # pull the path token out of the grounding prompt
        line = next((ln for ln in prompt.splitlines() if ln.startswith("Endpoint:")), "")
        return f"handles requests for {line.replace('Endpoint:', '').strip()}"


class FakeEmbedder:
    model = "fake-embed"

    def embed(self, texts):
        return [[float(t.lower().count(w)) for w in _VOCAB] for t in texts]


def _iface(slug, iid, method, path):
    return KnowledgeObject("interface", f"{slug}:{iid}", f"{method} {path}", None, "unknown",
                           "static", "adapter", None, None, {"method": method, "path": path})


def _store_with_ifaces():
    s = SqliteStore(":memory:")
    s.upsert_object(_iface("shop", "get-orders", "GET", "/orders"))
    s.upsert_object(_iface("shop", "post-billing", "POST", "/billing/charge"))
    s.upsert_object(KnowledgeObject("service", "shop", "shop", None, "unknown", "static",
                                    "index", None, None, {}))
    s.commit()
    return s


def test_enrich_generates_then_gates():
    s = _store_with_ifaces()
    llm = FakeLLM()
    r1 = enrich(s, llm, FakeEmbedder(), kinds=("interface",))
    assert r1["generated"] == 2 and r1["skipped"] == 0
    calls_after_first = llm.calls
    # re-run: nothing changed -> all gated, no new LLM calls
    r2 = enrich(s, llm, FakeEmbedder(), kinds=("interface",))
    assert r2["generated"] == 0 and r2["skipped"] == 2
    assert llm.calls == calls_after_first


def test_semantic_discovery_ranks_by_meaning():
    s = _store_with_ifaces()
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    disc = DiscoveryService(s, s, FakeEmbedder())
    res = disc.discover("orders", "interface", limit=2)
    assert res["status"] == "ok"
    assert res["results"][0]["id"] == "interface:shop:get-orders"
    assert "orders" in (res["results"][0]["summary"] or "")


def test_discovery_unavailable_without_embedder():
    s = _store_with_ifaces()
    assert DiscoveryService(s, s, None).discover("x", "interface")["status"] == "unavailable"


def test_enrichment_survives_reindex_delete():
    s = _store_with_ifaces()
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    # simulate a re-index deleting the repo's objects (full snapshot)
    s.delete_objects_by_id_prefix("interface:shop:")
    s.commit()
    # enrichment (no FK cascade) survives, so gating still skips unchanged on next enrich
    assert s.enrichment_hashes("interface", "fake-embed") != {}


def test_content_change_triggers_reenrich():
    s = _store_with_ifaces()
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    # the interface's path changes -> content hash differs -> regenerate just that one
    s.upsert_object(_iface("shop", "get-orders", "GET", "/orders/v2"))
    s.commit()
    r = enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    assert r["generated"] == 1 and r["skipped"] == 1


def test_ollama_model_match_requires_exact_tag():
    from mind1.enrich.providers import ollama_has_model
    installed = ["qwen2.5-coder:7b-instruct-q8_0", "qwen2.5-coder:14b", "bge-m3:latest"]
    assert ollama_has_model("qwen2.5-coder", installed)            # untagged: any tag
    assert ollama_has_model("bge-m3", installed)
    assert ollama_has_model("qwen2.5-coder:14b", installed)
    assert not ollama_has_model("qwen2.5-coder:7b", installed)     # sibling tag != installed
    assert not ollama_has_model("llama3.2", installed)


class _CountingLLM:
    """Counts calls and can fail partway, standing in for a run that gets killed."""

    def __init__(self, fail_after=None):
        self.calls, self.fail_after = 0, fail_after

    def complete(self, prompt, system=None, max_tokens=None):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise RuntimeError("killed")
        return f"summary {self.calls}"


class _Embedder:
    model = "test-embed"

    def __init__(self):
        self.batches = []

    def embed(self, texts):
        self.batches.append(len(texts))
        return [[0.1, 0.2, 0.3] for _ in texts]

    @property
    def real_batches(self):
        """Batches excluding the one-text warm-up probe enrich() makes at startup."""
        return self.batches[1:]


def _fleet(store, n):
    from mind1.store.models import KnowledgeObject
    for i in range(n):
        store.upsert_object(KnowledgeObject(
            object_type="service", object_id=f"svc{i:03d}", name=f"svc{i:03d}", summary=None,
            version="1", source="static", generation_strategy="index",
            last_generated_at=None, embed_text=None, payload={}))
    store.commit()


def test_work_is_committed_in_batches_not_only_at_the_end():
    """A fleet run is one LLM call per object over tens of thousands of objects. Holding
    everything until a final commit meant a run killed at hour ten saved nothing, which also
    defeated the content-hash resumption that makes a second run cheap."""
    from mind1.enrich.enrich import BATCH, enrich

    total = BATCH * 4
    died_after = BATCH * 2 + 2           # two full batches, then a part-filled one
    store = SqliteStore(":memory:")
    _fleet(store, total)
    emb = _Embedder()

    with pytest.raises(RuntimeError):
        enrich(store, _CountingLLM(fail_after=died_after), emb, kinds=("service",))

    # the full batches, plus the partial one flushed on the way out: an LLM call was paid
    # for each of those summaries, so none of them are discarded
    assert emb.real_batches == [BATCH, BATCH, 2]
    assert len(store.enrichment_hashes("service", "test-embed")) == died_after


def test_a_second_run_only_does_what_is_left():
    from mind1.enrich.enrich import BATCH, enrich

    total = BATCH * 4
    died_after = BATCH * 2 + 2
    store = SqliteStore(":memory:")
    _fleet(store, total)

    with pytest.raises(RuntimeError):
        enrich(store, _CountingLLM(fail_after=died_after), _Embedder(), kinds=("service",))

    resumed = _CountingLLM()
    r = enrich(store, resumed, _Embedder(), kinds=("service",))

    assert r["skipped"] == died_after              # everything already stored is skipped
    assert resumed.calls == total - died_after     # only the remainder costs LLM time
    assert r["generated"] == total - died_after


def test_the_embedder_is_never_sent_the_whole_fleet_at_once():
    """13,818 summaries in a single request is a payload a local model will refuse."""
    from mind1.enrich.enrich import BATCH, enrich

    store = SqliteStore(":memory:")
    _fleet(store, BATCH * 3 + 7)
    emb = _Embedder()
    enrich(store, _CountingLLM(), emb, kinds=("service",))

    assert max(emb.real_batches) <= BATCH
    assert sum(emb.real_batches) == BATCH * 3 + 7


def test_service_grounding_does_not_scan_every_interface_in_the_fleet():
    """It runs once per service. Loading and JSON-parsing every interface each time cost
    155ms a service on a real index, 33 seconds before any LLM work began."""
    from mind1.enrich.enrich import _svc_ground

    store = SqliteStore(":memory:")
    for svc in ("orders", "billing"):
        store.upsert_object(KnowledgeObject(
            object_type="service", object_id=svc, name=svc, summary=None, version="1",
            source="static", generation_strategy="index", last_generated_at=None,
            embed_text=None, payload={}))
        for i in range(5):
            store.upsert_object(KnowledgeObject(
                object_type="interface", object_id=f"{svc}:GET:/{svc}/{i}", name=f"/{svc}/{i}",
                summary=None, version="1", source="static", generation_strategy="index",
                last_generated_at=None, embed_text=None, payload={"path": f"/{svc}/{i}"}))
    store.commit()

    scans = {"n": 0}
    real = store.list_objects

    def counted(kind, *a, **kw):
        scans["n"] += 1
        return real(kind, *a, **kw)

    store.list_objects = counted
    prompt, _, _vocab, _plan = _svc_ground(store.get("service:orders"), store)

    assert scans["n"] == 0                      # no full scan at all
    assert "/orders/0" in prompt                # and it still found this service's paths
    assert "/billing/0" not in prompt           # without picking up anyone else's


def test_the_embedding_model_is_loaded_before_any_summarising():
    """It is loaded lazily on first use, and that first use was the batch flush, 64 LLM
    calls in. An embedder that cannot load then costs minutes of finished work instead of a
    second at the start."""
    from mind1.enrich.enrich import enrich

    store = SqliteStore(":memory:")
    _fleet(store, 10)

    class DeadEmbedder:
        model = "bge-m3"

        def embed(self, texts):
            raise RuntimeError("model failed to load")

    llm = _CountingLLM()
    with pytest.raises(RuntimeError, match="failed to load"):
        enrich(store, llm, DeadEmbedder(), kinds=("service",))

    assert llm.calls == 0        # nothing was summarised before the failure surfaced


def test_an_http_error_carries_the_server_s_own_explanation(monkeypatch):
    """"HTTP Error 500: Internal Server Error" says nothing. Ollama puts the real cause in
    the body, and for a runner the kernel killed that is the whole diagnosis."""
    import io
    import urllib.error

    from mind1.enrich import providers

    def raise_500(*a, **kw):
        raise urllib.error.HTTPError(
            "http://x/api/generate", 500, "Internal Server Error", {},
            io.BytesIO(b'{"error":"llama runner process has terminated: signal: killed"}'))

    monkeypatch.setattr(providers.urllib.request, "urlopen", raise_500)
    monkeypatch.setattr(providers, "ATTEMPTS", 1)

    with pytest.raises(providers.ProviderError) as err:
        providers._post("http://x/api/generate", {})

    msg = str(err.value)
    assert "signal: killed" in msg          # the server's own words
    assert "out of memory" in msg           # and what that means on a shared box


def test_a_4xx_is_not_retried_but_a_5xx_is(monkeypatch):
    """A model that does not exist will not start existing because we asked again."""
    import io
    import urllib.error

    from mind1.enrich import providers

    for code, expected in ((404, 1), (500, 3)):
        tries = {"n": 0}

        def raise_it(*a, _c=code, **kw):
            tries["n"] += 1
            raise urllib.error.HTTPError("http://x", _c, "err", {}, io.BytesIO(b"nope"))

        monkeypatch.setattr(providers.urllib.request, "urlopen", raise_it)
        monkeypatch.setattr(providers, "ATTEMPTS", 3)
        monkeypatch.setattr(providers.time, "sleep", lambda _s: None)
        with pytest.raises(providers.ProviderError):
            providers._post("http://x", {})
        assert tries["n"] == expected, code


# --- concurrent summarising (--jobs) ------------------------------------------------


class SlowLLM(FakeLLM):
    """Records how many calls are in flight at once, so overlap can be asserted on."""

    def __init__(self, delay=0.05):
        super().__init__()
        self.delay = delay
        self.live = 0
        self.peak = 0
        self._lock = __import__("threading").Lock()

    def complete(self, prompt, *, system=None, max_tokens=64):
        import time
        with self._lock:
            self.live += 1
            self.peak = max(self.peak, self.live)
        try:
            time.sleep(self.delay)
            return super().complete(prompt, system=system, max_tokens=max_tokens)
        finally:
            with self._lock:
                self.live -= 1


def _many_ifaces(n=12):
    s = SqliteStore(":memory:")
    for i in range(n):
        s.upsert_object(_iface("shop", f"get-{i}", "GET", f"/orders/{i}"))
    s.upsert_object(KnowledgeObject("service", "shop", "shop", None, "unknown", "static",
                                    "index", None, None, {}))
    s.commit()
    return s


def test_jobs_above_one_produces_the_same_enrichments():
    """Concurrency is a scheduling change, not a result change."""
    out = []
    for jobs in (1, 4):
        store = _many_ifaces()
        enrich(store, FakeLLM(), FakeEmbedder(), kinds=("interface",), jobs=jobs)
        rows = store._conn.execute(
            "SELECT object_id, summary, content_hash FROM enrichments ORDER BY object_id"
        ).fetchall()
        out.append([tuple(r) for r in rows])
    assert out[0] == out[1]
    assert len(out[0]) == 12


def test_jobs_above_one_actually_overlaps_requests():
    llm = SlowLLM()
    enrich(_many_ifaces(), llm, FakeEmbedder(), kinds=("interface",), jobs=4)
    assert llm.peak > 1, "requests were serialised despite jobs=4"
    assert llm.calls == 12


def test_jobs_of_one_stays_sequential():
    llm = SlowLLM()
    enrich(_many_ifaces(), llm, FakeEmbedder(), kinds=("interface",), jobs=1)
    assert llm.peak == 1


def test_concurrent_failure_keeps_what_was_already_paid_for():
    """A provider that dies mid-run must not throw away committed summaries."""
    class Dies(FakeLLM):
        def complete(self, prompt, *, system=None, max_tokens=64):
            if self.calls >= 8:
                raise RuntimeError("provider gave up")
            return super().complete(prompt, system=system, max_tokens=max_tokens)

    store = _many_ifaces()
    with pytest.raises(RuntimeError):
        enrich(store, Dies(), FakeEmbedder(), kinds=("interface",), jobs=4)
    kept = store._conn.execute("SELECT count(*) FROM enrichments").fetchone()[0]
    assert kept > 0


def test_concurrent_run_still_skips_unchanged_objects():
    store = _many_ifaces()
    first = enrich(store, FakeLLM(), FakeEmbedder(), kinds=("interface",), jobs=4)
    second = enrich(store, FakeLLM(), FakeEmbedder(), kinds=("interface",), jobs=4)
    assert first["generated"] == 12 and first["skipped"] == 0
    assert second["generated"] == 0 and second["skipped"] == 12


# --- rate limiting ------------------------------------------------------------------


def _http_error(code, headers=None):
    import io
    import urllib.error
    return urllib.error.HTTPError("http://x/api", code, "nope", headers or {},
                                  io.BytesIO(b'{"error":"slow down"}'))


def test_rate_limit_is_retried(monkeypatch):
    """429 means the request was fine and arrived too soon, so it is worth repeating."""
    from mind1.enrich import providers

    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _http_error(429, {"Retry-After": "0"})
        class R:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"response":"ok"}'
        return R()

    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(providers.time, "sleep", lambda _s: None)
    assert providers._post("http://x/api", {})["response"] == "ok"
    assert calls["n"] == 2


def test_other_client_errors_are_not_retried(monkeypatch):
    from mind1.enrich import providers

    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        raise _http_error(401)

    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(providers.time, "sleep", lambda _s: None)
    with pytest.raises(providers.ProviderError):
        providers._post("http://x/api", {})
    assert calls["n"] == 1


def test_persistent_rate_limit_says_what_to_do(monkeypatch):
    from mind1.enrich import providers

    def fake_urlopen(req, timeout=None):
        raise _http_error(429)

    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(providers.time, "sleep", lambda _s: None)
    with pytest.raises(providers.ProviderError, match="Lower --jobs"):
        providers._post("http://x/api", {})


# --- service grounding beyond endpoints ----------------------------------------------


def _svc(slug, root=""):
    return KnowledgeObject("service", slug, slug, None, "unknown", "static", "index",
                           None, None, {"root": root})


def _symbol(slug, path, qualname, kind="function"):
    return KnowledgeObject("code_symbol", f"{slug}:{path}::{qualname}", qualname, None,
                           "unknown", "static", "symbols", None, None,
                           {"path": path, "qualname": qualname, "kind": kind})


def test_a_service_with_no_endpoints_is_grounded_in_its_exported_code():
    """A library has no routes. Describing it from its slug would be invention."""
    from mind1.enrich.enrich import _svc_ground

    s = SqliteStore(":memory:")
    s.upsert_object(_svc("retrylib"))
    for name in ("CircuitBreaker", "retry_with_backoff", "_private_helper"):
        s.upsert_object(_symbol("retrylib", "retrylib/resilience.py", name))
    s.commit()
    prompt, _, vocab, _plan = _svc_ground(s.get("service:retrylib"), s, s)
    assert "public surface is the code it exports" in prompt
    assert "CircuitBreaker" in prompt and "retry_with_backoff" in prompt
    assert "(none discovered)" not in prompt
    assert "retrylib" in vocab
    # Private symbols rank last, so a budget that fits everything still shows them after.
    assert prompt.index("CircuitBreaker") < prompt.index("_private_helper")


def test_endpoints_still_win_when_a_service_has_them():
    """The symbol fallback is a fallback, not an addition."""
    from mind1.enrich.enrich import _svc_ground

    s = _store_with_ifaces()
    s.upsert_object(_symbol("shop", "shop/util.py", "helper"))
    s.commit()
    prompt, _, _, _plan = _svc_ground(s.get("service:shop"), s, s)
    assert "Endpoints it exposes:" in prompt
    assert "public surface is the code it exports" not in prompt


def test_readme_is_included_and_changes_the_content_hash(tmp_path):
    from mind1.enrich.enrich import _svc_ground

    (tmp_path / "README.md").write_text("# Shop\n\nOwns the pharmacy order ledger.\n")
    s = _store_with_ifaces()
    s.upsert_object(_svc("shop", str(tmp_path)))
    s.commit()
    prompt, h1, _, _plan = _svc_ground(s.get("service:shop"), s, s)
    assert "pharmacy order ledger" in prompt
    assert "Declared purpose" in prompt

    (tmp_path / "README.md").write_text("# Shop\n\nOwns the loyalty points ledger.\n")
    _, h2, _, _plan = _svc_ground(s.get("service:shop"), s, s)
    assert h2 != h1, "editing a README must re-summarise that service"


def test_grounding_survives_a_root_that_is_not_there():
    from mind1.enrich.enrich import _svc_ground

    s = _store_with_ifaces()
    s.upsert_object(_svc("shop", "/definitely/not/here"))
    s.commit()
    prompt, _, _, _plan = _svc_ground(s.get("service:shop"), s, s)
    assert "Declared purpose" not in prompt
    assert "Endpoints it exposes:" in prompt


def test_dependents_are_named():
    from mind1.enrich.enrich import _svc_ground
    from mind1.store.models import Relationship

    s = _store_with_ifaces()
    s.upsert_object(_svc("checkout"))
    s.commit()
    s.replace_edges("resolver", ["service:checkout"],
                    [Relationship("service:checkout", "calls", "service:shop",
                                  "resolver", {})])
    s.commit()
    prompt, _, _, _plan = _svc_ground(s.get("service:shop"), s, s)
    assert "Depended on by: checkout" in prompt


# --- libraries -----------------------------------------------------------------------


def _lib(slug, root=""):
    return KnowledgeObject("library", slug, slug, None, "unknown", "static", "index",
                           None, None, {"root": root})


def _store_with_libs():
    s = SqliteStore(":memory:")
    s.upsert_object(_lib("mailer"))
    s.upsert_object(_symbol("mailer", "mailer/email/send.py", "send_templated"))
    s.upsert_object(_lib("ledger"))
    s.upsert_object(_symbol("ledger", "ledger/billing/invoice.py", "Invoice", kind="class"))
    s.commit()
    return s


def test_a_library_is_grounded_in_its_readme_and_exported_code(tmp_path):
    from mind1.enrich.enrich import _lib_ground

    (tmp_path / "README.md").write_text("# retrylib\n\nRetries flaky network calls.\n")
    s = SqliteStore(":memory:")
    s.upsert_object(_lib("retrylib", str(tmp_path)))
    for name in ("CircuitBreaker", "retry_with_backoff", "_private_helper"):
        s.upsert_object(_symbol("retrylib", "retrylib/resilience.py", name))
    s.commit()
    prompt, _, vocab, _plan = _lib_ground(s.get("library:retrylib"), s)
    assert prompt.startswith("Library: retrylib")
    assert "Retries flaky network calls" in prompt and "Declared purpose" in prompt
    assert "CircuitBreaker" in prompt and "retry_with_backoff" in prompt
    assert prompt.index("CircuitBreaker") < prompt.index("_private_helper")
    assert "retrylib" in vocab


def test_adding_a_public_symbol_re_summarises_a_library():
    """The content hash must see the exported names, or a library that grows a new
    capability keeps describing itself without it."""
    from mind1.enrich.enrich import _lib_ground

    s = _store_with_libs()
    _, h1, _, _plan = _lib_ground(s.get("library:mailer"), s)
    s.upsert_object(_symbol("mailer", "mailer/email/sms.py", "send_sms"))
    s.commit()
    _, h2, _, _plan = _lib_ground(s.get("library:mailer"), s)
    assert h2 != h1


def test_renaming_a_public_symbol_re_summarises_a_service_without_routes():
    """Same rule for a routeless service, which is grounded in the same exported names.
    The names were split off an indented line, so the hash used to see one blank per
    symbol: a count, not the names. Renaming keeps the count, so only this catches it."""
    from mind1.enrich.enrich import _svc_ground

    s = SqliteStore(":memory:")
    s.upsert_object(_svc("worker"))
    s.upsert_object(_symbol("worker", "worker/jobs.py", "reconcile"))
    s.commit()
    _, h1, _, _plan = _svc_ground(s.get("service:worker"), s, s)
    s.delete_objects_by_id_prefix("code_symbol:worker:")
    s.upsert_object(_symbol("worker", "worker/jobs.py", "expire_carts"))
    s.commit()
    _, h2, _, _plan = _svc_ground(s.get("service:worker"), s, s)
    assert h2 != h1


def test_libraries_are_enriched_gated_and_found_by_meaning():
    s = _store_with_libs()
    llm = FakeLLM()
    r1 = enrich(s, llm, FakeEmbedder(), kinds=("library",))
    assert r1["generated"] == 2
    r2 = enrich(s, llm, FakeEmbedder(), kinds=("library",))
    assert r2["generated"] == 0 and r2["skipped"] == 2

    res = DiscoveryService(s, s, FakeEmbedder()).discover("email", "library", limit=2)
    assert res["status"] == "ok"
    assert res["results"][0]["id"] == "library:mailer"


def test_libraries_are_enriched_by_default_and_never_as_services():
    s = _store_with_libs()
    enrich(s, FakeLLM(), FakeEmbedder())
    assert set(s.enrichment_hashes("library", "fake-embed")) == {"library:mailer",
                                                                 "library:ledger"}
    assert s.enrichment_hashes("service", "fake-embed") == {}


def test_kinds_run_in_dependency_order_whatever_the_caller_wrote():
    """A service prompt reads its endpoints' summaries, so `service,interface` must still
    summarise the endpoints first."""
    class Recording(FakeLLM):
        def __init__(self):
            super().__init__()
            self.order = []

        def complete(self, prompt, *, system=None, max_tokens=64):
            self.order.append(prompt.splitlines()[0].split(":")[0])
            return super().complete(prompt, system=system, max_tokens=max_tokens)

    s = _store_with_ifaces()
    llm = Recording()
    enrich(s, llm, FakeEmbedder(), kinds=("service", "interface"))
    assert llm.order == ["Endpoint", "Endpoint", "Service"]


def test_an_unenriched_kind_does_not_report_a_successful_empty_search():
    """The defect behind #66: `ok` with no results reads as "the fleet has none of these".

    On one deployment the index held libraries and no library vectors, and the tool
    answered every query with `ok, count 0`. That was read as "shared libraries are not
    indexed", which is a conclusion about the fleet drawn from a fact about the index.
    """
    s = _store_with_libs()
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))   # libraries left out
    res = DiscoveryService(s, s, FakeEmbedder()).discover("email", "library")
    assert res["status"] == "unavailable"
    assert res["indexed"] == 0
    assert "mind1 enrich" in res["reason"]
    # It must say out loud that the empty result is not a fact about the fleet, which is
    # the inference the old `ok, count 0` invited.
    assert "not evidence" in res["reason"]
    assert "results" not in res


def test_a_kind_that_was_enriched_still_reports_a_real_miss_as_ok():
    s = _store_with_libs()
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("library",))
    res = DiscoveryService(s, s, FakeEmbedder()).discover("nothing like this", "library")
    assert res["status"] == "ok"
    assert res["indexed"] == 2


def test_a_hit_says_how_large_the_corpus_was():
    s = _store_with_ifaces()
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    res = DiscoveryService(s, s, FakeEmbedder()).discover("orders", "interface", limit=1)
    assert res["status"] == "ok" and res["count"] == 1
    assert res["indexed"] == 2        # scored against both, returned one


def test_enrichment_count_is_per_kind_and_model():
    s = _store_with_libs()
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("library",))
    assert s.enrichment_count("library", "fake-embed") == 2
    assert s.enrichment_count("interface", "fake-embed") == 0
    assert s.enrichment_count("library", "another-model") == 0


def test_a_librarys_exported_names_are_searchable(tmp_path):
    """The vector is built from the vocabulary, so a name that never reaches it cannot be
    matched however exactly it answers the query. A library exporting `BaseAPIClient` is
    the best answer in a fleet to a question about HTTP clients, and used to depend on
    whether its summary happened to use the asker's words."""
    from mind1.enrich.enrich import _lib_ground

    s = SqliteStore(":memory:")
    s.upsert_object(_lib("httplib", str(tmp_path)))
    s.upsert_object(_symbol("httplib", "httplib/api_clients/clients.py", "BaseAPIClient",
                            kind="class"))
    s.commit()
    _, _, vocab, _plan = _lib_ground(s.get("library:httplib"), s)
    assert "Base API Client" in vocab


def test_exported_names_are_split_into_words_not_passed_through():
    """An identifier is not what anyone types. Embedding `BaseAPIClient` whole puts a token
    in the vector that no query contains."""
    from mind1.enrich.enrich import _name_words

    words = _name_words(["  BaseAPIClient (class) in a.py",
                         "  retry_with_backoff (function) in b.py",
                         "  HTTPServer (class) in c.py"])
    assert words[:3] == ["Base", "API", "Client"]
    assert {"retry", "with", "backoff"} <= set(words)
    # The acronym stays together: HTTPServer is not "H T T P Server".
    assert "HTTP" in words and "Server" in words


def test_a_qualified_name_keeps_the_part_that_carries_meaning():
    """`ClusterClient.get` says what it is and `get` on its own says nothing, so the whole
    qualname is used rather than its last part."""
    from mind1.enrich.enrich import _name_words

    assert _name_words(["  ClusterClient.get (method) in r.py"]) == ["Cluster", "Client", "get"]


def test_a_private_name_is_not_searchable():
    """`_exported` ranks private names last rather than excluding them, so the filter has
    to be here or a leading underscore ends up in the vector."""
    from mind1.enrich.enrich import _name_words

    assert _name_words(["  _internal_cache (function) in a.py",
                        "  Public (class) in b.py"]) == ["Public"]


def test_exported_names_do_not_displace_the_module_vocabulary(tmp_path):
    """Both ride along in the embedded text. Adding names must not cost the module names
    that were already carrying a library's path vocabulary."""
    from mind1.enrich.enrich import _lib_ground

    s = SqliteStore(":memory:")
    s.upsert_object(_lib("httplib", str(tmp_path)))
    s.upsert_object(_symbol("httplib", "httplib/api_clients/clients.py", "BaseAPIClient",
                            kind="class"))
    s.commit()
    _, _, vocab, _plan = _lib_ground(s.get("library:httplib"), s)
    assert "api_clients" in vocab and "Base API Client" in vocab


def test_the_library_budget_is_large_enough_to_describe_a_library():
    """At 500 a large library's answer was cut off partway through its capabilities, and a
    truncated answer is trimmed back to a whole sentence, so the loss does not show in the
    stored text. The service budget was raised for the same reason."""
    from mind1.enrich.enrich import TOKENS

    assert TOKENS["library"] >= 900


def test_the_library_prompt_version_moved_with_the_budget():
    """The content hash covers the prompt version, the slug, the exported names and the
    README, but not the output budget. Raising the budget alone leaves every stored hash
    as it was, so every library is skipped and nothing regenerates."""
    from mind1.enrich.enrich import PROMPT_VERSION

    assert PROMPT_VERSION["library"] != "3"


def test_the_library_prompt_asks_for_capability_groups_and_disambiguation(tmp_path):
    """Walking the symbol list in order spends the answer on whatever sorts first. Naming
    the kind of thing each group is also gives an ambiguous query something to match: a
    summary saying "client classes" does not distinguish a Redis client from an HTTP one."""
    from mind1.enrich.enrich import _lib_ground

    s = SqliteStore(":memory:")
    s.upsert_object(_lib("httplib", str(tmp_path)))
    s.upsert_object(_symbol("httplib", "httplib/clients.py", "BaseAPIClient", kind="class"))
    s.commit()
    prompt, _, _vocab, _plan = _lib_ground(s.get("library:httplib"), s)
    assert "Group" in prompt and "every group" in prompt
    assert "in which direction" in prompt
    # Still prose: the headings were removed deliberately and cost budget to reinstate.
    assert "no headings" in prompt


def test_an_ambiguous_word_is_not_repeated_once_per_class():
    """A library exporting three clients used to put "Client" in the vector three times,
    weighting the one word that cannot tell a cache client from an HTTP one, and paying
    for it out of the room the summary needs."""
    from mind1.enrich.enrich import _name_words

    words = _name_words(["  BaseClient (class) in a.py",
                         "  ClusterClient (class) in b.py",
                         "  DirectClient (class) in c.py"])
    assert words.count("Client") == 1
    assert words == ["Base", "Client", "Cluster", "Direct"]


def test_the_embedded_window_covers_a_whole_library_summary():
    """Summaries run past 2500 characters and a summary states the general thing first and
    the specifics later, so a window that holds only the opening ranks every library by the
    part that reads the same across all of them."""
    from mind1.enrich.enrich import EMBED_CHARS, EMBED_VOCAB_CHARS

    assert EMBED_CHARS - EMBED_VOCAB_CHARS >= 2000


def test_the_library_prompt_does_not_hand_the_model_a_list_of_categories(tmp_path):
    """Naming the categories to choose from produced confident miscategorisation: a library
    of request and response schemas was described as an outbound HTTP client, because its
    classes are named for the calls they model. The model is asked what the code shows
    instead, and told not to assign a category when it does not show one."""
    from mind1.enrich.enrich import _lib_ground

    s = SqliteStore(":memory:")
    s.upsert_object(_lib("schemas", str(tmp_path)))
    s.upsert_object(_symbol("schemas", "schemas/apis/ads.py", "GetAdBrands", kind="class"))
    s.commit()
    prompt, _, _vocab, _plan = _lib_ground(s.get("library:schemas"), s)
    assert "do not assign it a category" in prompt
    assert "an HTTP server framework, a cache client" not in prompt


def test_the_library_prompt_asks_for_the_capabilities_first(tmp_path):
    """What is embedded is the beginning of the summary, so a capability named only at the
    end is not searchable however well it is described."""
    from mind1.enrich.enrich import _lib_ground

    s = SqliteStore(":memory:")
    s.upsert_object(_lib("schemas", str(tmp_path)))
    s.upsert_object(_symbol("schemas", "schemas/a.py", "Thing", kind="class"))
    s.commit()
    prompt, _, _vocab, _plan = _lib_ground(s.get("library:schemas"), s)
    assert "Open with one sentence naming every capability group" in prompt


def test_widening_the_window_re_embeds_without_paying_the_model_again(monkeypatch):
    """The whole point of keeping the two hashes apart. Changing how the embedded text is
    assembled must not cost an LLM call per object: on a real fleet that is tens of
    thousands of them, to widen a window by a few hundred characters."""
    import importlib

    # The package exports the `enrich` function under the same name as the module,
    # so `import mind1.enrich.enrich as E` binds the function, not the module.
    E = importlib.import_module("mind1.enrich.enrich")

    s = _store_with_ifaces()
    llm = FakeLLM()
    r1 = enrich(s, llm, FakeEmbedder(), kinds=("interface",))
    assert r1["generated"] == 2
    calls = llm.calls

    monkeypatch.setattr(E, "EMBED_CHARS", E.EMBED_CHARS + 500)
    r2 = enrich(s, llm, FakeEmbedder(), kinds=("interface",))
    assert r2["reembedded"] == 2
    assert r2["generated"] == 0 and r2["skipped"] == 0
    assert llm.calls == calls, "re-embedding must not call the model"


def test_a_re_embed_leaves_the_summary_alone(monkeypatch):
    """It reuses what is on disk, so the stored text must come back unchanged."""
    import importlib

    # The package exports the `enrich` function under the same name as the module,
    # so `import mind1.enrich.enrich as E` binds the function, not the module.
    E = importlib.import_module("mind1.enrich.enrich")

    s = _store_with_ifaces()
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    before = s.summary_of("interface:shop:get-orders")

    monkeypatch.setattr(E, "EMBED_CHARS", E.EMBED_CHARS + 500)
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    assert s.summary_of("interface:shop:get-orders") == before


def test_a_re_embedded_object_is_gated_on_the_next_run(monkeypatch):
    """Or every subsequent run re-embeds the whole fleet for nothing."""
    import importlib

    # The package exports the `enrich` function under the same name as the module,
    # so `import mind1.enrich.enrich as E` binds the function, not the module.
    E = importlib.import_module("mind1.enrich.enrich")

    s = _store_with_ifaces()
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    monkeypatch.setattr(E, "EMBED_CHARS", E.EMBED_CHARS + 500)
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    r3 = enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    assert r3["skipped"] == 2 and r3["reembedded"] == 0


def test_an_index_written_before_embed_hashes_existed_is_re_embedded_once():
    """An existing index has the column added by migration with an empty default, which
    reads as "built under an unknown configuration". Re-embedding once from the stored
    summary is the cheap, correct answer; skipping would leave vectors nobody can explain."""
    s = _store_with_ifaces()
    enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    s._conn.execute("UPDATE enrichments SET embed_hash='';")
    s.commit()
    r = enrich(s, FakeLLM(), FakeEmbedder(), kinds=("interface",))
    assert r["reembedded"] == 2 and r["generated"] == 0


def test_the_embed_hash_column_is_added_to_an_existing_index(tmp_path):
    """`CREATE TABLE IF NOT EXISTS` leaves an older table alone, so without the migration
    an index built by a previous version cannot be opened at all."""
    import sqlite3

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE enrichments (
            object_id TEXT NOT NULL, object_type TEXT NOT NULL, model TEXT NOT NULL,
            dim INTEGER NOT NULL, summary TEXT, content_hash TEXT NOT NULL,
            vector BLOB NOT NULL, updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (object_id, model));
    """)
    con.commit()
    con.close()

    s = SqliteStore(str(db))
    cols = {r[1] for r in s._conn.execute("PRAGMA table_info(enrichments);")}
    assert "embed_hash" in cols


def test_the_embed_version_follows_the_knobs_that_change_the_embedded_text(monkeypatch):
    import importlib

    # The package exports the `enrich` function under the same name as the module,
    # so `import mind1.enrich.enrich as E` binds the function, not the module.
    E = importlib.import_module("mind1.enrich.enrich")

    before = E._embed_version()
    monkeypatch.setattr(E, "EMBED_VOCAB_CHARS", E.EMBED_VOCAB_CHARS + 10)
    assert E._embed_version() != before


def _lib_with_summary(store, slug, summary, vec):
    """A library plus a stored enrichment, so discovery has something to rerank."""
    store.upsert_object(KnowledgeObject("library", slug, slug, None, "unknown", "static",
                                        "index", None, None, {}))
    store.upsert_enrichment(f"library:{slug}", "library", "fake-embed", len(vec),
                            summary, f"h-{slug}", vec, "e1")


def test_a_server_framework_does_not_outrank_a_client_for_a_client_query():
    """Cosine over summary-length text cannot separate "HTTP client" from "HTTP server":
    both are mostly the same words. The words themselves can, and a summary that never
    says "client" should not win a query asking for one."""
    from mind1.service.discovery import DiscoveryService

    s = SqliteStore(":memory:")
    # Identical vectors, so the embedding expresses no preference at all and the ordering
    # is decided entirely by what the summaries say.
    _lib_with_summary(s, "server_fw", "Hosts HTTP endpoints. An HTTP server framework.",
                      [1.0, 0.0, 0.0, 0.0, 0.0])
    _lib_with_summary(s, "caller", "An outbound HTTP client for calling other services.",
                      [1.0, 0.0, 0.0, 0.0, 0.0])
    s.commit()

    class Q:
        model = "fake-embed"

        def embed(self, texts):
            return [[1.0, 0.0, 0.0, 0.0, 0.0] for _ in texts]

    res = DiscoveryService(s, s, Q()).discover("http client", "library", limit=2)
    assert [r["id"] for r in res["results"]][0] == "library:caller"
    assert res["results"][0]["term_coverage"] > res["results"][1]["term_coverage"]


def test_a_result_says_how_much_came_from_meaning_and_how_much_from_words():
    """A blended score a caller cannot decompose is a number they have to trust. Both parts
    are reported so the order can be checked rather than believed."""
    from mind1.service.discovery import DiscoveryService

    s = SqliteStore(":memory:")
    _lib_with_summary(s, "caller", "An outbound HTTP client.", [1.0, 0.0, 0.0, 0.0, 0.0])
    s.commit()

    class Q:
        model = "fake-embed"

        def embed(self, texts):
            return [[1.0, 0.0, 0.0, 0.0, 0.0] for _ in texts]

    r = DiscoveryService(s, s, Q()).discover("http client", "library", limit=1)["results"][0]
    assert "similarity" in r and "term_coverage" in r
    assert r["score"] >= r["similarity"]


def test_coverage_counts_distinct_words_not_repetitions():
    """Rewarding frequency would promote a library exporting a dozen classes that share a
    word in their names, which is the problem this exists to solve."""
    from mind1.service.discovery import _coverage, _terms

    once = _coverage(_terms("http client"), "an outbound http client")
    many = _coverage(_terms("http client"), "client client client http client client")
    assert once == 1.0 and many == 1.0


def test_reranking_cannot_float_something_the_embedding_rejected():
    """The weight is small on purpose. Term coverage breaks ties cosine cannot; it does not
    overturn cosine, or a summary that happens to use the query's words beats one that is
    actually about them."""
    from mind1.service.discovery import RERANK_WEIGHT

    assert RERANK_WEIGHT <= 0.1
