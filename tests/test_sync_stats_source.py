"""The CronJob entry point for stats sources with a job of their own
(src.etl.sync_stats_source): registers and syncs that source's seeds only,
and fails the run when any dataset fails."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from src.etl import sync_stats_source
from src.stats_etl.loader import SyncResult
from src.stats_etl.taxobs_source import TAXOBS_DATASETS


def _run(argv, results):
    db = MagicMock()
    with patch.object(sync_stats_source, "StatsDatabase", return_value=db), \
            patch.object(sync_stats_source, "sync_many", return_value=results) as sync:
        rc = sync_stats_source.main(argv)
    return rc, db, sync


def test_registers_and_syncs_only_its_own_source():
    codes = sorted(TAXOBS_DATASETS)
    rc, db, sync = _run(["--source", "taxobs"],
                        [SyncResult(c, "success", 10) for c in codes])
    assert rc == 0
    assert sorted(c.args[0].code for c in db.upsert_dataset.call_args_list) == codes
    assert sorted(sync.call_args.args[0]) == codes
    assert sync.call_args.kwargs == {"force": False}
    assert "taxobs_offshore_wealth success 10 rows" in sync_stats_source.LAST_SUMMARY


def test_a_failed_dataset_fails_the_run():
    rc, _, _ = _run(["--source", "oecd", "--force"],
                    [SyncResult("oecd_tax_revenue", "failed", 0, "503")])
    assert rc == 1
    assert sync_stats_source.LAST_SUMMARY == "oecd_tax_revenue failed"


def test_an_unknown_source_is_refused():
    with pytest.raises(SystemExit):
        sync_stats_source.main(["--source", "eurostat"])
