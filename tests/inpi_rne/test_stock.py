"""INPI's stock file and its index."""
# pylint: disable=redefined-outer-name
import pytest

from src.inpi_rne.stock import Stock
from tests.inpi_rne.samples import ALPHA, BETA, DELTA, GAMMA, record, write_stock


@pytest.fixture
def stock(tmp_path):
    write_stock(tmp_path, [record(BETA), record(ALPHA)], [record(GAMMA, hidden=True)],
                [record(ALPHA, updated="2026-02-01")])
    return Stock.newest(tmp_path)


def test_the_index_says_which_files_hold_a_siren(stock):
    where = stock.locate(int(s) for s in (ALPHA, BETA, DELTA))
    assert where == {int(ALPHA): [0, 2], int(BETA): [0]}  # DELTA is not in the register


def test_what_may_not_be_republished_is_known_without_reading_it(stock):
    assert stock.hidden(int(s) for s in (ALPHA, GAMMA, DELTA)) == {int(GAMMA)}


def test_a_file_is_read_once_and_a_siren_given_whole(stock, monkeypatch):
    stock.locate([1])  # builds the index
    read, files = stock.read, []
    monkeypatch.setattr(stock, "read", lambda n: files.append(n) or read(n))
    found = dict(stock.records(stock.locate(int(s) for s in (ALPHA, BETA))))
    assert files == [0, 2]
    assert [len(found[int(s)]) for s in (ALPHA, BETA)] == [2, 1]


def test_the_newest_stock_is_used_with_an_index_of_its_own(stock, tmp_path):
    stock.locate([1])
    write_stock(tmp_path, [record(DELTA)], edition="20260901_0900")
    later = Stock.newest(tmp_path)
    assert later.edition == "20260901_0900"
    assert list(later.locate([int(ALPHA), int(DELTA)])) == [int(DELTA)]


def test_without_a_stock_the_run_says_so(tmp_path):
    with pytest.raises(FileNotFoundError):
        Stock.newest(tmp_path)
