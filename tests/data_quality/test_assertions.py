"""Unit tests for the data-quality assertion catalog + runner.

No live database: the runner takes injected query callables, so we
drive every code path with in-memory fakes.
"""
# Tests deliberately exercise module internals (DSN parsing, runner
# wiring) by name, and use stub callables with fixed signatures.
# pylint: disable=protected-access,unused-argument,too-many-lines
from __future__ import annotations

import json
import re
from datetime import date

import pytest

from src.data.graph.contract_twins import SOURCE_URLS
from src.data_quality.assertions import catalog
from src.data_quality.assertions.catalog import (
    ASSERTIONS, BLOCK, WARN, KEYS, REFS, VALUES, PIPELINE, FRESHNESS, GOLDEN,
    CONSISTENCY, LINGUISTICS, RESOLUTION, STATS,
    COVERAGE, ORACLE, GRAIN, Assertion, by_id, le_threshold, min_coverage,
    no_confident_pair, oracle_band, resolves_confidently, resolves_via_tier,
    zero_violations,
    zero_with_detail,
)
from src.data_quality.assertions import consistency
from src.data_quality.assertions.consistency import cellar_mirror_check
from src.data_quality.assertions.runner import (
    AssertionResult, ERROR, FAIL, PASS, evaluate_assertion, exit_code,
    format_report, run_catalog, summarise,
)
from src.data_quality.assertions import __main__ as cli


# --------------------------------------------------------------------------
# Catalog wellformedness
# --------------------------------------------------------------------------
def test_ids_unique():
    assert len(by_id()) == len(ASSERTIONS)


def test_currency_iso_assertion_is_blocking_value_check():
    a = by_id()["values.currency_iso"]
    assert a.family == VALUES
    assert a.severity == BLOCK
    assert a.engine == "cypher"


def test_currency_iso_allows_withdrawn_euro_predecessor_codes():
    # Regression: historical TED awards from later euro adopters are
    # denominated in the (now-withdrawn) national currency and are
    # FX-convertible via the fixed euro rate, so the allowlist must accept
    # them or their EUR-converted values falsely trip the BLOCK assertion.
    query = by_id()["values.currency_iso"].query
    for code in ("LTL", "LVL", "EEK", "SKK", "MTL", "CYP", "SIT"):
        assert f"'{code}'" in query, code


def test_currency_iso_still_rejects_ted_placeholders():
    # UNPUBLISHED / OP_DATPRO are TED non-currency placeholders, not ISO
    # codes; they must stay outside the allowlist (the loader nulls them,
    # and any historical rows must remain visible to the assertion).
    query = by_id()["values.currency_iso"].query
    assert "UNPUBLISHED" not in query
    assert "OP_DATPRO" not in query


def test_families_and_severities_valid():
    fams = {KEYS, REFS, VALUES, PIPELINE, FRESHNESS, GOLDEN, COVERAGE, ORACLE,
            CONSISTENCY, GRAIN, LINGUISTICS, RESOLUTION, STATS}
    for a in ASSERTIONS:
        assert a.family in fams, a.id
        assert a.severity in (BLOCK, WARN), a.id
        assert a.engine in ("cypher", "sql", "consistency", "prices",
                            "consolidator", "stats"), a.id
        assert a.query.strip(), a.id
        assert callable(a.evaluate), a.id


def test_two_tier_severity_mapping():
    # keys/refs always block; pipeline/freshness always warn.
    for a in ASSERTIONS:
        if a.family in (KEYS, REFS):
            assert a.severity == BLOCK, a.id
        if a.family in (PIPELINE, FRESHNESS):
            assert a.severity == WARN, a.id
        # linguistics is enrichment progress (red for weeks until the
        # pipeline first runs) — never a gate; resolution probes service
        # correctness — always a gate.
        if a.family == LINGUISTICS:
            assert a.severity == WARN, a.id
        if a.family == RESOLUTION:
            assert a.severity == BLOCK, a.id


def test_deadletter_empty_is_zero_tolerance_pipeline_warn():
    # Zero-tolerance dead-letter gate: any parked event across ANY
    # consumer trips it, with per-consumer detail. Distinct from
    # deadletter_total's soft <=100 triaged-history cap.
    a = by_id()["pipeline.deadletter_empty"]
    assert a.family == PIPELINE
    assert a.severity == WARN
    assert a.engine == "sql"
    assert "events.dead_letter" in a.query
    # surfaces violations + detail so zero_with_detail can name the
    # offending consumer(s).
    assert "AS violations" in a.query
    assert "AS detail" in a.query
    # empty queue passes; a non-empty one fails and echoes the detail.
    ok, obs = a.evaluate({"violations": 0, "detail": ""})
    assert ok, obs
    bad, obs = a.evaluate(
        {"violations": 34, "detail": "virtuoso_sink=34"})
    assert not bad
    assert "virtuoso_sink=34" in obs


def test_values_block_except_documented_warn():
    warn_values = {a.id for a in ASSERTIONS if a.family == VALUES and a.severity == WARN}
    # Value assertions block by default; every exception is deliberate and
    # named here, so adding one is a decision rather than a default.
    assert warn_values == {
        "values.accounting_identity",
        # Alpha-2 country codes on Company: a known backlog, not a new
        # regression. Two loaders wrote them until 2026-09-01 and were
        # fixed at source; 14,888 rows remain until the backfill runs, so
        # blocking would fail the job on data we already know about and
        # have a plan for. The Authority equivalent DOES block, because
        # that label has always been clean and any drift there is new.
        # Raise this to BLOCK once the backfill reaches zero.
        "values.company_country_is_alpha3",
        # A tripwire, not a defect: it measures how widely the name rules
        # fire, and the honest value of that is a judgement call about
        # the corpus, not a broken invariant. Blocking on it would stop a
        # release because a week's notices happened to be unusually full
        # of placeholders. It exists so the next over-broad rule is
        # noticed in a dashboard rather than by reading withheld names by
        # hand, which is how the 5.2% one was found.
        "values.supplier_withheld_rate_is_sane",
        # map_venues breaks a name tie between two operators (Xetra and
        # Frankfurt are both "Frankfurt" to Yahoo's FRA) by their samples'
        # votes; an exact tie still leaves both. Worth seeing, not a
        # release stopper.
        "values.yahoo_exchange_one_operator",
        # A band on a population, not an invariant: some share counts do
        # jump (reverse splits), and price ratios already skip the years
        # whose EPS is in another scale. It warns when that population
        # grows, which means a loader started mis-scaling.
        "values.eps_scale_consistent",
        # What a register itself mistypes: a year, or a holding put in as a person.
        "values.company_creation_date_is_a_date",
        "values.company_ended_after_it_began", "values.person_is_a_person",
        # An edge left behind when what names a filing's company changes; the
        # sink takes none away. A few to remove by hand, not a release stopper.
        "values.infofin_one_filer",
        # The register's entries moved under their registrants' own records
        # (2026-12): each environment holds old name matches until it has
        # replayed the register once. Raise to BLOCK when all are at zero.
        "values.lobbying_one_filer", "values.lobbying_organisation_has_record",
    }


def test_engine_matches_family():
    # Graph families use cypher; events families use sql.
    for a in ASSERTIONS:
        if a.family in (KEYS, REFS, VALUES, GOLDEN, COVERAGE, ORACLE, GRAIN):
            assert a.engine == "cypher", a.id
        elif a.family == CONSISTENCY:
            assert a.engine == "consistency", a.id
        elif a.family == LINGUISTICS:
            # graph-side coverage is cypher; search-store floors +
            # sink lag are sql — per assertion.
            assert a.engine in ("cypher", "sql"), a.id
        elif a.family == RESOLUTION:
            assert a.engine == "consolidator", a.id
        elif a.family == STATS:
            assert a.engine == "stats", a.id
        else:
            # events families are sql; the price-layer freshness pair
            # reads the NFS index via the dedicated prices engine.
            assert a.engine in ("sql", "prices"), a.id


def test_freshness_query_includes_known_cronjobs():
    q = catalog._cadence_freshness_query()
    assert "etl-gleif" in q
    assert "etl-ted-contracts" in q
    assert "events.etl_run" in q


# --------------------------------------------------------------------------
# Evaluator factories
# --------------------------------------------------------------------------
def test_zero_violations_pass_and_fail():
    ev = zero_violations("things", total_key="total")
    ok, obs = ev({"violations": 0, "total": 10})
    assert ok
    assert obs == "0 things of 10"
    ok, obs = ev({"violations": 3, "total": 10})
    assert not ok
    assert obs == "3 things of 10"


def test_zero_violations_handles_missing_keys():
    ok, obs = zero_violations()({})
    assert ok
    assert obs == "0 violations"


def test_le_threshold():
    ev = le_threshold("lag", 1000, "lag")
    assert ev({"lag": 0})[0] is True
    assert ev({"lag": 1000})[0] is True
    assert ev({"lag": 1001})[0] is False
    assert ev({"lag": 1001})[1] == "lag=1001 (limit 1000)"


def test_zero_with_detail():
    ev = zero_with_detail("stale sources")
    ok, obs = ev({"violations": 0, "detail": "ignored"})
    assert ok
    assert obs == "0 stale sources"
    ok, obs = ev({"violations": 2, "detail": "etl-gleif (500h/240h)"})
    assert not ok
    assert "2 stale sources: etl-gleif" in obs


# --------------------------------------------------------------------------
# evaluate_assertion — pass / fail / warn / error classification
# --------------------------------------------------------------------------
def _assertion(severity=BLOCK, engine="cypher", evaluate=None):
    return Assertion(
        "t.x", KEYS, "t", severity, engine,
        "RETURN 1 AS violations", evaluate or zero_violations(),
    )


def test_evaluate_pass():
    r = evaluate_assertion(_assertion(), lambda q: {"violations": 0}, lambda q: {})
    assert r.status == PASS
    assert r.ok


def test_evaluate_block_failure_is_fail():
    r = evaluate_assertion(_assertion(BLOCK), lambda q: {"violations": 5}, lambda q: {})
    assert r.status == FAIL


def test_evaluate_warn_failure_is_warn():
    r = evaluate_assertion(_assertion(WARN), lambda q: {"violations": 5}, lambda q: {})
    assert r.status == WARN


def test_evaluate_block_query_error_is_error():
    def boom(_q):
        raise ValueError("bad cypher")
    r = evaluate_assertion(_assertion(BLOCK), boom, lambda q: {})
    assert r.status == ERROR
    assert "ValueError" in r.observed


def test_evaluate_warn_query_error_is_warn():
    def boom(_q):
        raise RuntimeError("no db")
    r = evaluate_assertion(_assertion(WARN, engine="sql"), lambda q: {}, boom)
    assert r.status == WARN


def test_evaluate_routes_engine():
    seen = {}
    def cy(q):
        seen["cypher"] = True
        return {"violations": 0}
    def sq(q):
        seen["sql"] = True
        return {"violations": 0}
    evaluate_assertion(_assertion(engine="sql"), cy, sq)
    assert seen == {"sql": True}


# --------------------------------------------------------------------------
# run_catalog / summarise / exit_code / report
# --------------------------------------------------------------------------
def _all_clean_cypher(_q):
    # Every catalog cypher query aliases its count to `violations`/`total`;
    # zero violations + a benign total/lag satisfies all evaluators.
    return {"violations": 0, "total": 0, "covered": 0, "lag": 0, "dl": 0,
            "detail": "", "found": 300000,
            # A total a publisher states is checked inside a band, so it
            # needs a value of its own: EU-27 crude from Russia, 2021, kt.
            "crude_kt": 114_356,
            "latest": date.today().strftime("%Y-%m"),
            # COW v6 has exactly 842 changes; UCDP's newest year and the
            # Sanctions Map read date are checked for age.
            "changes": 842, "newest_year": date.today().year,
            "retrieved": date.today().isoformat()}


def _all_clean_sql(_q):
    # `found` clears every sql at_least floor (largest: the 3M company
    # embedding-row floor).
    return {"violations": 0, "lag": 0, "dl": 0, "detail": "", "found": 3_500_000}


def _all_clean_consolidator(query):
    """Dispatch on the parsed JSON spec, the way the real runner does —
    the nonsense-name probe must NOT pair while the known-entity probes
    must, so a single static row cannot satisfy the family."""
    body = json.loads(query)["body"]
    if "Zzqx" in (body.get("name") or ""):
        return {"hint": "no_match", "match_found": 0, "n_candidates": 0,
                "top_confidence": 0.0, "top_tier": ""}
    if body.get("vat"):
        return {"hint": "matched", "match_found": 1, "n_candidates": 0,
                "top_confidence": 0.99, "top_tier": "vat"}
    return {"hint": "matched", "match_found": 1, "n_candidates": 0,
            "top_confidence": 0.95, "top_tier": "name_country"}


def test_run_catalog_all_pass():
    results = run_catalog(
        _all_clean_cypher, _all_clean_sql,
        consistency=lambda et: {"violations": 0, "total": 12, "detail": ""},
        prices=lambda q: {"index_present": True, "universe_present": True,
                          "fresh_ratio": 1.0, "fresh_7d": 1, "with_data": 1},
        consolidator=_all_clean_consolidator,
        stats=lambda q: {"violations": 0, "detail": ""})
    assert len(results) == len(ASSERTIONS)
    assert all(r.status == PASS for r in results)
    assert exit_code(results) == 0



def test_exit_code_fails_on_block_fail():
    results = [
        AssertionResult("a", KEYS, "a", BLOCK, FAIL, "1 bad"),
        AssertionResult("b", PIPELINE, "b", WARN, WARN, "lagging"),
    ]
    assert exit_code(results) == 1


def test_exit_code_zero_on_warn_only():
    results = [AssertionResult("b", PIPELINE, "b", WARN, WARN, "lagging")]
    assert exit_code(results) == 0


def test_summarise_counts():
    results = [
        AssertionResult("a", KEYS, "a", BLOCK, PASS, ""),
        AssertionResult("b", KEYS, "b", BLOCK, FAIL, ""),
        AssertionResult("c", PIPELINE, "c", WARN, WARN, ""),
    ]
    c = summarise(results)
    assert c[PASS] == 1
    assert c[FAIL] == 1
    assert c[WARN] == 1


def test_format_report_contains_verdict_and_families():
    results = run_catalog(_all_clean_cypher, _all_clean_sql,
                          consistency=lambda et: {"violations": 0, "total": 1, "detail": ""},
                          consolidator=_all_clean_consolidator,
                          stats=lambda q: {"violations": 0, "detail": ""})
    text = format_report(results, "staging")
    assert "staging" in text
    assert "[keys]" in text
    assert "[freshness]" in text
    assert "Gate: OK" in text


def test_format_report_failed_verdict():
    results = [AssertionResult("a", KEYS, "a", BLOCK, FAIL, "1 bad")]
    assert "Gate: FAILED" in format_report(results)


# --------------------------------------------------------------------------
# CLI helpers
# --------------------------------------------------------------------------
def test_normalise_dsn():
    assert cli._normalise_dsn(None) is None
    assert cli._normalise_dsn("postgresql+asyncpg://u:p@h/db") == "postgresql://u:p@h/db"
    assert cli._normalise_dsn("postgresql://u:$(PW)@h/db") is None
    assert cli._normalise_dsn("postgresql://u:p@h/db") == "postgresql://u:p@h/db"


def test_select_families():
    assert cli._select(None) == ASSERTIONS
    keys_only = cli._select("keys")
    assert keys_only
    assert all(a.family == KEYS for a in keys_only)
    two = cli._select("keys, refs")
    assert {a.family for a in two} == {KEYS, REFS}


def test_cypher_runner_shapes_row():
    seen = []
    class _Rec(dict):
        pass
    class _Result:
        def single(self):
            return _Rec({"violations": 2})
    class _Session:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def run(self, q):
            seen.append(q)
            return _Result()
    class _Client:
        def session(self):
            return _Session()
    run = cli._build_cypher_runner(_Client())
    assert run("RETURN 1") == {"violations": 2}
    # Each check carries its own budget, past the server's 90 s default.
    assert seen[0].text == "RETURN 1"
    assert seen[0].timeout == cli.CYPHER_TIMEOUT_S > 90


def test_cypher_runner_empty_on_no_record():
    class _Result:
        def single(self):
            return None
    class _Session:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def run(self, _q):
            return _Result()
    class _Client:
        def session(self):
            return _Session()
    out = cli._build_cypher_runner(_Client())("RETURN 1")
    assert isinstance(out, dict)
    assert not out


def test_sql_runner_raises_without_dsn():
    run = cli._build_sql_runner(None)
    with pytest.raises(RuntimeError):
        run("SELECT 1")


def test_gdpr_and_coverage_assertions_present_and_blocking():
    cat = by_id()
    # Privacy guard + coverage check for the lobbying dereg invariant.
    for aid in ("values.deregistered_lobbyist_name_redacted",
                "values.active_lobbyist_has_name"):
        assert aid in cat, aid
        assert cat[aid].severity == BLOCK, aid
        assert cat[aid].engine == "cypher", aid
        assert cat[aid].family == VALUES, aid
    # The redaction guard must key off the deregistered marker + the
    # redaction sentinel so it actually catches a leaked name.
    q = cat["values.deregistered_lobbyist_name_redacted"].query
    assert "detail_active = false" in q
    assert "[deregistered]" in q


def test_min_coverage_evaluator():
    ev = min_coverage(0.80, "pt")
    assert ev({"total": 0, "covered": 0})[0] is True          # no rows → ok
    assert ev({"total": 10, "covered": 9})[0] is True          # 90% >= 80%
    assert ev({"total": 10, "covered": 5})[0] is False         # 50% < 80%


def test_oracle_band_in_range_passes():
    ev = oracle_band(0.20, 0.60, 100, "HU single-bidder")
    ok, obs = ev({"sample": 500, "rate": 0.42})
    assert ok
    assert "0.420" in obs


def test_oracle_band_out_of_range_fails():
    ev = oracle_band(0.20, 0.60, 100, "HU single-bidder")
    ok, obs = ev({"sample": 500, "rate": 0.05})
    assert not ok
    assert "0.050" in obs


def test_oracle_band_thin_sample_passes_with_note():
    # Too few rows to judge — we validate computation, not manufacture a verdict.
    ev = oracle_band(0.20, 0.60, 100, "HU single-bidder")
    ok, obs = ev({"sample": 12, "rate": 0.99})
    assert ok
    assert "too thin" in obs


def test_critical_indexes_count_matches_pairs():
    """The generalized index assertion uses `RETURN N - count(DISTINCT ...)`;
    N must equal the number of (label, key) pairs it lists, or a pair added
    without bumping N would be silently unchecked."""
    a = next(x for x in ASSERTIONS if x.id == "keys.critical_indexes_present")
    pairs = re.findall(r"\['[A-Za-z]+', ?'[A-Za-z_]+'\]", a.query)
    m = re.search(r"RETURN (\d+) - count\(DISTINCT", a.query)
    assert m, "expected `RETURN N - count(DISTINCT ...)` form"
    assert int(m.group(1)) == len(pairs) > 0, (
        f"index assertion lists {len(pairs)} pairs but subtracts {m.group(1)}"
    )


# ── consistency engine ────────────────────────────────────────────────────


def test_consistency_engine_dispatch_and_missing_runner():
    a = next(x for x in ASSERTIONS if x.engine == "consistency" and x.severity == WARN)
    # wired runner -> evaluates the returned row
    ok = evaluate_assertion(
        a, None, None,
        consistency=lambda et: {"violations": 0, "total": 12, "detail": ""})
    assert ok.status == PASS
    # no runner wired -> WARN (not a crash)
    miss = evaluate_assertion(a, None, None, consistency=None)
    assert miss.status == WARN


def test_fund_assertions_shapes():
    dual = by_id()["refs.no_dual_company_fund_label"]
    assert dual.severity == BLOCK
    ok, _ = dual.evaluate({"violations": 0})
    assert ok
    bad, _ = dual.evaluate({"violations": 3})
    assert not bad


# ── #270 acceptance criteria, encoded as catalog guarantees ──────────


def test_contract_awardee_assertion_accepts_investmentfund():
    """The aligned referential guard treats a relabeled fund awardee as a
    valid AWARDED_TO target (the 9 contracts that failed the gate)."""
    a = by_id()["refs.contract_has_company"]
    assert ":InvestmentFund" in a.query
    assert a.severity == BLOCK


def test_contract_awardee_assertion_exempts_no_awarded_value():
    """A notice that published no awardee (named tenderers only / no
    resolvable winner) legitimately has no AWARDED_TO edge and is marked
    value_quality_flag='no_awarded_value' by the loader. The guard must
    exempt those, or it blocks the gate on correct upstream data (181
    winner-less contracts). A genuinely awardee-less contract with no such
    flag stays a violation (coalesce keeps null-flag rows counted)."""
    a = by_id()["refs.contract_has_company"]
    assert "no_awarded_value" in a.query
    assert "coalesce(c.value_quality_flag" in a.query
    # the assertion still fires when there IS a real violation
    bad, _ = a.evaluate({"violations": 3})
    assert not bad
    ok, _ = a.evaluate({"violations": 0})
    assert ok


def test_270_label_authority_assertions_present():
    """GLEIF entity.category is the sole label authority — both
    directions are BLOCK guards, plus a WARN coverage for unsourced
    fund labels."""
    cat = by_id()
    assert cat["refs.company_not_gleif_fund"].severity == BLOCK
    assert cat["refs.fund_matches_gleif_category"].severity == BLOCK
    assert cat["coverage.fund_label_sourced"].severity == WARN
    # the fund guard keys on GLEIF's entity_kind, not on any FIGI signal
    assert "entity_kind" in cat["refs.fund_matches_gleif_category"].query


def test_270_edge_provenance_validity_assertions_present():
    """match_tier/confidence on the AWARDED_TO edge are domain-checked."""
    cat = by_id()
    assert cat["values.awarded_to_match_confidence_range"].severity == BLOCK
    tier = cat["values.awarded_to_match_tier_known"]
    assert tier.severity == BLOCK
    for expected in ("lei", "name_country", "fuzzy", "registered_as"):
        assert expected in tier.query


def test_270_label_alignment_covers_disclosures_and_financialyears():
    """All entity-referencing assertions accept a relabeled
    :InvestmentFund — the EssilorLuxottica class: node + edge exist,
    only the label moved (#270 follow-up)."""
    cat = by_id()
    for aid in ("refs.disclosure_company_resolves",
                "refs.lobbying_filedby_when_matched",
                "refs.financialyear_has_company"):
        assert "InvestmentFund" in cat[aid].query, aid


def test_stub_visibility_assertion_present():
    """Sink stub-creation is observable, not silent: WARN when the stub
    population grows past the transient level."""
    a = by_id()["coverage.graph_stub_nodes"]
    assert a.severity == WARN
    assert "_stub" in a.query


def test_cellar_mirror_parity_assertion_present():
    a = by_id()["consistency.cellar_mirror_parity"]
    assert a.engine == "consistency"
    assert a.query == "CellarMirror"
    assert a.severity == WARN


def test_cellar_mirror_check_flags_missing_terms():
    """A work whose closure or term-set differs from CELLAR is a
    violation; identical stores pass."""
    work = "http://publications.europa.eu/resource/cellar/w1"
    expr = "http://publications.europa.eu/resource/cellar/w1.0001"
    cdm = "http://publications.europa.eu/ontology/cdm#"

    def bindings(rows):
        return {"results": {"bindings": rows}}

    def make_get(mirror_terms):
        def _get(url, params):
            q = params["query"]
            if "work_date_document" in q and "ORDER BY RAND()" in q:
                return bindings([{"w": {"type": "uri", "value": work}}])
            if "SELECT DISTINCT ?s" in q:
                return bindings([{"s": {"type": "uri", "value": work}},
                                 {"s": {"type": "uri", "value": expr}}])
            # per-subject terms: mirror queries carry FROM <...mirror...>
            terms = mirror_terms if "mirror/cellar" in q else [
                {"p": {"value": cdm + "work_date_document"},
                 "o": {"type": "literal", "value": "2024-05-14",
                       "datatype": "http://www.w3.org/2001/XMLSchema#date"}}]
            return bindings(terms)
        return _get

    # mirror side uses Virtuoso-7 "typed-literal"; CELLAR side (the
    # make_get fallback) uses SPARQL-1.1 "literal" — must compare equal.
    full = [{"p": {"value": cdm + "work_date_document"},
             "o": {"type": "typed-literal", "value": "2024-05-14",
                   "datatype": "http://www.w3.org/2001/XMLSchema#date"}}]
    ok = cellar_mirror_check("http://ours/sparql?mirror/cellar", make_get(full))
    assert ok == {"violations": 0, "total": 1, "detail": ""}

    lossy = cellar_mirror_check("http://ours/sparql?mirror/cellar", make_get([]))
    assert lossy["violations"] == 1
    assert "missing" in lossy["detail"]


def test_every_assertion_has_a_description():
    """The assertion monitor renders rationale as the user-facing
    description — every assertion must carry one."""
    empty = [a.id for a in ASSERTIONS if not a.rationale.strip()]
    assert not empty, f"assertions without a description: {empty}"


# ── petitions + legislative spine checks (2026-07-15) ──────────────────


class _PetFakeSession:
    def __init__(self, n):
        self._n = n

    def run(self, _query, **_params):
        n = self._n

        class _R:
            def single(self):
                return {"n": n}
        return _R()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _PetFakeNeo4j:
    def __init__(self, n):
        self._n = n

    def session(self):
        return _PetFakeSession(self._n)


class _PetFakeVirtuoso:
    def __init__(self, n):
        self._n = n

    def query(self, _q):
        return [{"n": str(self._n)}]


def test_legal_act_spine_check_tolerates_5pct_lag():
    # graph trails the mirror by <5% — daily sweep hasn't run yet: OK
    lag = consistency.legal_act_spine_check(_PetFakeNeo4j(9700), _PetFakeVirtuoso(10000))
    assert lag["violations"] == 0
    # >5% shortfall — materializer broken
    broken = consistency.legal_act_spine_check(_PetFakeNeo4j(5000), _PetFakeVirtuoso(10000))
    assert broken["violations"] > 0
    # graph excess is never tolerated (spine outlived a mirror wipe)
    excess = consistency.legal_act_spine_check(_PetFakeNeo4j(10100), _PetFakeVirtuoso(10000))
    assert excess["violations"] == 100


def test_cellar_ft_index_check():
    built = consistency.cellar_ft_index_check(_PetFakeVirtuoso(48000))
    assert built["violations"] == 0
    # a sliver of matches means the build is in progress, not done
    sliver = consistency.cellar_ft_index_check(_PetFakeVirtuoso(1))
    assert sliver["violations"] == 1
    unbuilt = consistency.cellar_ft_index_check(_PetFakeVirtuoso(0))
    assert unbuilt["violations"] == 1
    assert "canary" in unbuilt["detail"]


# ── linguistics + resolution families (embeddings/translations/consolidator) ──


def test_linguistics_assertions_present_and_warn():
    cat = by_id()
    for aid in ("linguistics.authority_embedding_coverage",
                "linguistics.authority_translation_coverage"):
        assert aid in cat, aid
        assert cat[aid].family == LINGUISTICS, aid
        assert cat[aid].severity == WARN, aid


def test_authority_translation_query_lists_all_24_langs():
    """The coverage query must enumerate every EU official language —
    a dropped property silently shrinks the natural-full count."""
    q = by_id()["linguistics.authority_translation_coverage"].query
    langs = ("bg", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr",
             "ga", "hr", "hu", "it", "lt", "lv", "mt", "nl", "pl", "pt",
             "ro", "sk", "sl", "sv")
    assert len(langs) == 24
    for code in langs:
        assert f"a.name_{code}" in q, code
    assert ">= 20" in q


def test_authority_embedding_query_requires_768d():
    q = by_id()["linguistics.authority_embedding_coverage"].query
    assert "name_embedding_dim = 768" in q


def test_resolution_assertions_present_and_blocking():
    cat = by_id()
    for aid in ("resolution.known_company_resolves",
                "resolution.nonsense_name_no_pair",
                "resolution.vat_exact_wins",
                "resolution.known_authority_resolves"):
        assert aid in cat, aid
        assert cat[aid].family == RESOLUTION, aid
        assert cat[aid].severity == BLOCK, aid
        assert cat[aid].engine == "consolidator", aid


def test_resolution_query_specs_are_valid_json():
    """Every consolidator query is a JSON spec the runner can POST."""
    for a in ASSERTIONS:
        if a.engine != "consolidator":
            continue
        spec = json.loads(a.query)
        assert spec["path"] == "/resolve", a.id
        assert spec["body"]["entity_type"] in ("Company", "Authority"), a.id
        assert spec["body"].get("name") or spec["body"].get("vat"), a.id


def test_resolves_confidently_accepts_match_or_candidates():
    ev = resolves_confidently(0.9, "probe")
    # today's ambiguous-duplicate state: candidates only
    ok, obs = ev({"hint": "ambiguous", "match_found": 0, "n_candidates": 2,
                  "top_confidence": 0.95, "top_tier": "name_country"})
    assert ok
    assert "candidates=2" in obs
    # future post-merge state: direct match
    assert ev({"hint": "matched", "match_found": 1, "n_candidates": 0,
               "top_confidence": 0.95, "top_tier": "name_country"})[0] is True
    # broken: nothing came back
    assert ev({"hint": "no_match", "match_found": 0, "n_candidates": 0,
               "top_confidence": 0.0, "top_tier": ""})[0] is False
    # broken: only low-confidence fuzz
    assert ev({"hint": "ambiguous", "match_found": 0, "n_candidates": 3,
               "top_confidence": 0.4, "top_tier": "fuzzy"})[0] is False


def test_no_confident_pair_evaluator():
    ev = no_confident_pair(0.9, "nonsense")
    assert ev({"hint": "no_match", "match_found": 0, "n_candidates": 0,
               "top_confidence": 0.0, "top_tier": ""})[0] is True
    # low-confidence fuzzy chatter is fine — it is not a pairing
    assert ev({"hint": "ambiguous", "match_found": 0, "n_candidates": 2,
               "top_confidence": 0.5, "top_tier": "fuzzy"})[0] is True
    # a direct match on garbage is the failure mode
    assert ev({"hint": "matched", "match_found": 1, "n_candidates": 0,
               "top_confidence": 0.95, "top_tier": "name_country"})[0] is False
    # so is a near-certain candidate
    assert ev({"hint": "ambiguous", "match_found": 0, "n_candidates": 1,
               "top_confidence": 0.94, "top_tier": "fuzzy"})[0] is False


def test_resolves_via_tier_evaluator():
    ev = resolves_via_tier("vat", 0.99, "vat probe")
    ok, obs = ev({"hint": "matched", "match_found": 1, "n_candidates": 0,
                  "top_confidence": 0.99, "top_tier": "vat"})
    assert ok
    assert "tier=vat" in obs
    # hard IDs must not come back through a name tier...
    assert ev({"hint": "matched", "match_found": 1, "n_candidates": 0,
               "top_confidence": 0.99, "top_tier": "name_country"})[0] is False
    # ...nor as an ambiguous candidate list
    assert ev({"hint": "ambiguous", "match_found": 0, "n_candidates": 2,
               "top_confidence": 0.99, "top_tier": "vat"})[0] is False


def test_consolidator_engine_unwired_blocks_error_not_crash():
    """No consolidator runner wired -> the BLOCK resolution assertions
    surface as ERROR (the existing no-runner path), never a crash."""
    for a in ASSERTIONS:
        if a.engine != "consolidator":
            continue
        res = evaluate_assertion(a, cypher=lambda q: {}, sql=lambda q: {})
        assert res.status == ERROR, (a.id, res.status)
        assert "no runner" in res.observed


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.raised = False

    def raise_for_status(self):
        self.raised = True

    def json(self):
        return self._payload


def test_consolidator_runner_flattens_match(monkeypatch):
    import httpx  # pylint: disable=import-outside-toplevel
    seen = {}

    def fake_post(url, **kwargs):
        seen["url"] = url
        seen["json"] = kwargs.get("json")
        return _FakeResponse({
            "hint": "matched",
            "match": {"gmr_id": "x", "name": "Pink Aviation", "country": "AUT",
                      "lei": None, "tier": "vat", "confidence": 0.99},
            "candidates": [], "normalised_country": None,
        })
    monkeypatch.setenv("CONSOLIDATOR_URL", "http://consolidator.test")
    monkeypatch.setattr(httpx, "post", fake_post)
    run = cli._build_consolidator_runner()
    row = run(json.dumps({"path": "/resolve",
                          "body": {"entity_type": "Company", "vat": "ATU13722300"}}))
    assert seen["url"] == "http://consolidator.test/resolve"
    assert seen["json"] == {"entity_type": "Company", "vat": "ATU13722300"}
    assert row == {"hint": "matched", "match_found": 1, "n_candidates": 0,
                   "top_confidence": 0.99, "top_tier": "vat"}


def test_consolidator_runner_flattens_candidates_taking_top(monkeypatch):
    import httpx  # pylint: disable=import-outside-toplevel

    def fake_post(url, **kwargs):
        return _FakeResponse({
            "hint": "ambiguous", "match": None,
            "candidates": [
                {"gmr_id": "a", "tier": "fuzzy", "confidence": 0.61},
                {"gmr_id": "b", "tier": "name_country", "confidence": 0.95},
            ],
            "normalised_country": "AUT",
        })
    monkeypatch.setattr(httpx, "post", fake_post)
    run = cli._build_consolidator_runner()
    row = run(json.dumps({"path": "/resolve",
                          "body": {"entity_type": "Company",
                                   "name": "STRABAG AG", "country": "AUT"}}))
    assert row == {"hint": "ambiguous", "match_found": 0, "n_candidates": 2,
                   "top_confidence": 0.95, "top_tier": "name_country"}


def test_consolidator_runner_unwired_when_url_emptied(monkeypatch):
    monkeypatch.setenv("CONSOLIDATOR_URL", "")
    assert cli._build_consolidator_runner() is None


def test_bidder_anomaly_evaluators():
    d = by_id()
    bound = d["coverage.bidder_count_within_sane_bound"]
    ok, obs = bound.evaluate({"violations": 0, "detail": ""})
    assert ok, obs
    bad, obs = bound.evaluate({"violations": 5, "detail": "2416436"})
    assert not bad
    assert "2416436" in obs
    infl = d["coverage.bidder_mean_not_outlier_inflated"]
    ok, _ = infl.evaluate({"violations": 0, "detail": ""})
    assert ok
    bad, obs = infl.evaluate({"violations": 3, "detail": "2026-03 2026-04 2025-11 "})
    assert not bad
    assert "2026-03" in obs


# --------------------------------------------------------------------------
# Ingest cleaning stage (data-backlog Part 5)
# --------------------------------------------------------------------------
_NOTICE_TEXT_NAME = ("Gara aggiudicata come da determina n. 543 del 2013 "
                     "pubblicata sul sito www.csc.sanita.fvg.it alla sezione "
                     "delibere e decreti.")


def _cypher_regex(query: str) -> str:
    """The regex inside `=~ '...'`, with Cypher's string escaping undone."""
    body = query.split("=~ '", 1)[1].split("' RETURN", 1)[0]
    return body.replace("\\\\", "\\")


def test_company_name_is_not_notice_text_is_the_c1_gate():
    a = by_id()["values.company_name_is_not_notice_text"]
    assert a.family == VALUES
    assert a.severity == BLOCK
    assert a.engine == "cypher"
    # Index-backed on purpose: the bare `MATCH (c:Company) WHERE name =~`
    # form scanned 3.6M nodes and the runner reported ERR instead of a
    # count, so the gate did not exist.
    assert "db.index.fulltext.queryNodes('company_name_ft'" in a.query
    assert "MATCH (c:Company) WHERE" not in a.query
    ok, obs = a.evaluate({"violations": 1307})
    assert not ok
    assert "1307" in obs
    assert a.evaluate({"violations": 0})[0]


@pytest.mark.parametrize("name", [
    _NOTICE_TEXT_NAME,
    "GARA AGGIUDICATA a seguito di procedura aperta",
    "Fornitura come da determina dirigenziale 12/2020",
    "Aggiudicazione pubblicata sul sito istituzionale",
    "https://example.org",
    "DIFERENTES ADJUDICATARIOS (https://contractaciopublica.cat/x/300670279)",
])
def test_notice_text_regex_matches_the_junk_families(name):
    assert re.fullmatch(_cypher_regex(by_id()["values.company_name_is_not_notice_text"].query),
                        name)


@pytest.mark.parametrize("name", [
    "Visualforma - Tecnologias de Informação, S.A.",
    "Determinazione Servizi S.r.l.",
    "Gara S.p.A.",
    "Siemens Aktiengesellschaft",
    # Real companies trading under their domain: the gate must not count
    # them, or the C1 cleanup could never make it pass.
    "WWW.KOTVA.CZ, a.s.",
    "www.heymountain.com GmbH",
    "HTTPS OU",
])
def test_notice_text_regex_leaves_real_names_alone(name):
    assert not re.fullmatch(
        _cypher_regex(by_id()["values.company_name_is_not_notice_text"].query), name)


def test_contract_cleaning_rules_present_is_a_warn_coverage_bar():
    a = by_id()["coverage.contract_cleaning_rules_present"]
    assert a.family == COVERAGE
    assert a.severity == WARN
    assert a.engine == "cypher"
    assert "c.publication_date >= toString(date() - duration({days: 7}))" in a.query
    assert "count(c.cleaning_rules) AS covered" in a.query
    assert a.evaluate({"total": 100, "covered": 95})[0]
    ok, obs = a.evaluate({"total": 100, "covered": 50})
    assert not ok
    assert "50/100" in obs
    assert a.evaluate({"total": 0, "covered": 0})[0]


def test_contract_awardee_assertion_exempts_withheld_winners():
    """The cleaning stage withholds a winner whose name is not a name
    (notice text, a URL, "see the annex"); the contract keeps its value and
    names no awardee by design. All 726 prod violations on 2026-09-29 were
    that."""
    a = by_id()["refs.contract_has_company"]
    assert "coalesce(c.suppliers_withheld_count, 0) = 0" in a.query


def test_present_counts_read_the_count_store_not_the_label():
    """"All minus present" used to scan every node (44-90 s on prod); the
    label count comes from the count store and the present count from an
    index."""
    for aid in ("keys.contract_id_present", "grain.contract_has_key",
                "keys.company_gmr_id_present", "grain.no_contract_is_a_modification"):
        q = by_id()[aid].query
        assert q.startswith("CALL () { MATCH (c:"), aid
        assert "RETURN count(c) AS total }" in q, aid
        assert "count(*) - count(" not in q, aid
    q = by_id()["refs.sameas_confidence_range"].query
    assert "[r:SAME_AS]" in q
    assert "[r:SAME_AS_CANDIDATE]" in q
    assert "|" not in q


def test_hard_flag_and_confidence_checks_seek_their_indexes():
    """Both timed out (90 s) as label scans under load; hinted onto the
    DQ indexes they take 0.2 s and 22 s on prod."""
    assert "USING INDEX ct:Contract(value_quality_flag)" in by_id()[
        "values.hard_flags_are_quarantined"].query
    assert "USING INDEX c:Contract(value_confidence)" in by_id()[
        "values.confidence_formula"].query


def test_a_registers_contracts_are_keyed_without_a_notice():
    """Portugal's BASE contracts have no ted_notice_id: all 474,867 on shared
    failed keys.contract_id_present. They are counted by their key's prefix,
    one per register the contract page knows."""
    assert catalog.REGISTER_KEY_PREFIXES == repr([f"{s}:" for s in sorted(SOURCE_URLS)])
    q = by_id()["keys.contract_id_present"].query
    assert "c.contract_key STARTS WITH p" in q
    assert "total - have - registered" in q


def test_late_commits_read_fails_on_an_unread_late_commit():
    """fontem-events 0.8.0 records each seq a consumer passed in dead_letter
    ('gap: ...') and replays it if it commits later. One still there, and
    committed, after half an hour is a write the graph does not have."""
    a = by_id()["pipeline.late_commits_read"]
    assert (a.family, a.severity, a.engine) == (PIPELINE, WARN, "sql")
    assert "gap: %" in a.query
    assert "events.entity_events" in a.query
    assert "30 minutes" in a.query
    assert a.evaluate({"violations": 0, "detail": ""})[0]
    ok, obs = a.evaluate({"violations": 11424, "detail": "neo4j_sink"})
    assert not ok
    assert "neo4j_sink" in obs


def test_dead_letter_checks_leave_passed_seqs_to_the_late_commit_check():
    """A passed seq that was rolled back stays in dead_letter for a day;
    it is not a failed event."""
    for aid in ("pipeline.neo4j_deadletter", "pipeline.deadletter_total",
                "pipeline.deadletter_empty"):
        assert "NOT LIKE 'gap: %'" in by_id()[aid].query, aid
