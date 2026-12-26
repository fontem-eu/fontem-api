"""Official numbers that contradict each other (src/data_quality/company_identity.py)."""
import pytest

from src.data_quality import company_identity as ci
from src.data_quality.assertions.catalog import by_id
from src.data_quality.assertions.runner import ERROR, evaluate_assertion

AMARANTE, OTHER = "831133772", "788678720"


@pytest.mark.parametrize("country,vat,register,numbers", [
    ("FRA", "FR32831133772", None, {("FR", AMARANTE)}),
    ("FRA", None, "831 133 772", {("FR", AMARANTE)}),
    ("FRA", None, "83113377200012", {("FR", AMARANTE)}),       # a SIRET
    ("FRA", "FR32831133773", "831133771", set()),              # neither passes its check
    ("FRA", None, "356000000", {("FR", "356000000")}),         # La Poste fails it, rightly
    ("BEL", "BE0403.170.701", "403170701", {("BE", "0403170701")}),
    ("FIN", "FI01120389", "0112038-9", {("FI", "01120389")}),
    ("SWE", "SE556012579001", "556012-5790", {("SE", "5560125790")}),
    ("PRT", "PT500697256", None, {("PT", "500697256")}),
    ("CZE", "CZ45274649", "45274649", {("CZ", "45274649")}),
    ("LVA", "LV40003032949", "40003032949", {("LV", "40003032949")}),
    ("DNK", "DK24256790", "24256790", set()),                  # may have several, rightly
    ("ITA", "IT00905811006", "00484960588", set()),            # tax code and VAT differ
    ("DEU", None, "HRB 12345", set()), (None, None, None, set()),
])
def test_the_numbers_that_surely_name_a_company(country, vat, register, numbers):
    assert ci.official_numbers(country, vat, register) == numbers


def test_two_numbers_contradict_unless_one_is_a_slip_of_the_keys():
    assert ci.contradiction({("FR", AMARANTE), ("FR", OTHER)}) == ("FR", OTHER, AMARANTE)
    # Dräger, Olympus and ITEN in Portugal; all of them pass the check.
    for slip in (("508771323", "508713323"), ("980047471", "980474710"),
                 ("510728189", "510772889")):
        assert ci.contradiction({("PT", number) for number in slip}) is None
    assert ci.contradiction({("FR", AMARANTE), ("BE", "0403170701")}) is None
    assert ci.contradiction([]) is None


def _row(name, vat=None, register=None, country="FRA", **more):
    return {"name": name, "country": country, "vat": vat, "registered_as": register, **more}


def test_a_class_is_judged_whole():
    """A is like B and B like C: A and C were never compared."""
    result = ci.judge_classes([
        _row("Amarante Académie", vat="FR32831133772", **{"class": 1}),
        _row("AMARANTE", **{"class": 1}),
        _row("AMARANTE SARL", register=OTHER, **{"class": 1}),
        _row("LVMH", register="775670417", **{"class": 2}),
        _row("LVMH SE", vat="FR40775670417", **{"class": 2}),
        _row("Alone", register=OTHER, **{"class": 3})])
    assert (result["total"], result["hits"]) == (2, 1)
    assert "AMARANTE SARL (FR 788678720) = Amarante Académie (831133772)" in result["detail"]


def test_a_record_is_judged_by_its_two_numbers():
    assert ci.judge_nodes([
        _row("AMARANTE SARL", vat="FR32831133772", register=OTHER),
        _row("LVMH", vat="FR40775670417", register="775670417"),
        _row("KILOUTOU", vat="FR31768605166", register="317686061"),   # a mistyped VAT
        _row("A Belgian branch", vat="BE0403170701", register=OTHER),
    ]) == {"total": 2, "hits": 1, "detail": "AMARANTE SARL"}


class _Session:
    """Answers by what the query is; remembers the order."""

    def __init__(self, asked, fail=False):
        self.asked, self.fail = asked, fail

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, query, **_):
        kind = next(k for k in ("drop", "project", "stream", "STARTS WITH") if k in str(query))
        self.asked.append(kind)
        if self.fail and kind == "stream":
            raise RuntimeError("timed out")
        return _Rows([_row("LVMH", register="775670417", **{"class": 1}),
                      _row("X", register=OTHER, **{"class": 1})] if kind == "stream" else [])


class _Rows(list):
    def consume(self):
        return None


class _Client:
    def __init__(self, fail=False):
        self.asked, self.fail = [], fail

    def session(self):
        return _Session(self.asked, self.fail)


def test_the_classes_are_found_in_memory_and_the_memory_is_given_back():
    client = _Client()
    assert ci.same_as_classes(client, str)["hits"] == 1
    assert client.asked == ["drop", "project", "stream", "drop"]
    failing = _Client(fail=True)
    with pytest.raises(RuntimeError):
        ci.same_as_classes(failing, str)
    assert failing.asked[-1] == "drop"


def test_the_records_are_read_a_country_at_a_time():
    client = _Client()
    assert ci.company_nodes(client, str)["total"] == 0
    assert client.asked == ["STARTS WITH"] * 7


def test_a_small_share_passes_and_a_larger_one_names_an_example():
    check = by_id()["consistency.same_as_class_is_one_company"]
    assert check.evaluate({"total": 1000, "hits": 1, "detail": "a"})[0]
    held, said = check.evaluate({"total": 1000, "hits": 2, "detail": "A = B"})
    assert not held
    assert said.endswith("(0.20%, max 0.1%): A = B")
    assert check.evaluate({})[0]


def test_a_check_that_could_not_run_does_not_pass_for_one_that_held():
    for name in ("same_as_class", "company_node"):
        check = by_id()[f"consistency.{name}_is_one_company"]
        assert evaluate_assertion(check, None, None, consistency=None).status == ERROR


def test_the_register_links_check_reads_an_old_belgian_vat():
    """BE447050630 is register number 0447050630 as written until 2005."""
    query = by_id()["refs.register_sameas_numbers_agree"].query
    assert "x =~ 'BE[1-9][0-9]{8}' THEN 'BE0' + substring(x, 2)" in query
    assert "'\u00a0'" in query, "GLEIF writes 806\u00a0520 649"
