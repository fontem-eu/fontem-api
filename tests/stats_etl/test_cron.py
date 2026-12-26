"""The stats sync CronJobs' entrypoint (src.stats_etl.cron).

It replaced a shell script the hardened image cannot run (gitops #543),
so what is pinned here is what that script promised: the steps and
their order, which failures stop the run, and what Uptime Kuma is told.
"""
# pylint: disable=redefined-outer-name,unused-argument
import signal
import urllib.parse

import pytest

from src.stats_etl import cron


class FakeStatsDatabase:
    """The housekeeping surface cron uses: one compression job (1000),
    scheduled unless a test says otherwise. Every call lands on the shared
    timeline, so tests can check what happened before and after the sync."""

    def __init__(self, timeline):
        self.timeline = timeline
        self.scheduled = {1000: True}
        self.abandoned = 0
        self.fail_on = set()

    def _record(self, *entry):
        if entry[0] in self.fail_on:
            raise RuntimeError(f"{entry[0]}: database unreachable")
        self.timeline.append(entry)

    def fail_abandoned_runs(self, older_than_seconds):
        self._record("fail_abandoned_runs", older_than_seconds)
        return self.abandoned

    def compression_jobs(self, *, scheduled):
        self._record("compression_jobs", scheduled)
        return [j for j, on in self.scheduled.items() if on == scheduled]

    def set_jobs_scheduled(self, job_ids, scheduled):
        self._record("set_jobs_scheduled", list(job_ids), scheduled)
        for job_id in job_ids:
            self.scheduled[job_id] = scheduled


@pytest.fixture
def harness(monkeypatch):
    """Records the CLI calls and the Kuma push; `rcs`/`prints` script the CLI.
    `db` is the stats database cron sees; `timeline` orders its calls and
    the CLI's."""
    state = {"calls": [], "pushed": [], "rcs": {}, "prints": {}, "raises": {},
             "timeline": []}
    state["db"] = FakeStatsDatabase(state["timeline"])

    def fake_cli(argv):
        state["calls"].append(list(argv))
        state["timeline"].append(("cli", argv[0]))
        if argv[0] in state["raises"]:
            raise state["raises"][argv[0]]
        if argv[0] in state["prints"]:
            print(state["prints"][argv[0]])
        return state["rcs"].get(argv[0], 0)

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(url, timeout=None):
        state["pushed"].append(url)
        return _Resp()

    monkeypatch.setattr(cron.cli, "main", fake_cli)
    monkeypatch.setattr(cron, "_database", lambda: state["db"])
    monkeypatch.setattr(cron.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("KUMA_PUSH_URL", "https://kuma/api/push/abc")
    monkeypatch.delenv("EVENTS_DATABASE_URL", raising=False)
    return state


class FakeRunLog:
    """fontem_events.RunLog, recording what cron asked of it."""

    runs: list = []
    fail_enter = False

    def __init__(self, name):
        self.row = {"name": name}
        FakeRunLog.runs.append(self.row)

    @classmethod
    def from_env(cls, cronjob_name):
        return cls(cronjob_name)

    def __enter__(self):
        if FakeRunLog.fail_enter:
            raise OSError("events store refused the connection")
        self.row["status"] = "running"
        return self

    def set_summary(self, summary):
        self.row["summary"] = summary

    def __exit__(self, exc_type, exc, tb):
        self.row["status"] = "success" if exc is None else "failed"
        self.row["error"] = None if exc is None else str(exc)


@pytest.fixture
def run_log(harness, monkeypatch):
    FakeRunLog.runs, FakeRunLog.fail_enter = [], False
    monkeypatch.setattr(cron, "RunLog", FakeRunLog)
    monkeypatch.setenv("EVENTS_DATABASE_URL", "postgresql://events")
    monkeypatch.setenv("CRONJOB_NAME", "fontem-stats-sync-weekly")
    return FakeRunLog.runs


def _query(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query,
                                       keep_blank_values=True))


def test_daily_runs_seed_polygons_then_a_stale_sync_and_reports_up(harness):
    harness["prints"]["sync"] = "summary: 3 synced, 1 skipped, 0 failed, 900 rows"
    assert cron.main(["daily", "--datasets-file", "/d.txt"]) == 0
    assert harness["calls"] == [
        ["register-seed", "--from-file", "/d.txt"],
        ["nuts-polygons", "--version", "2024"],
        ["sync", "--stale-after", "1d"],
    ]
    q = _query(harness["pushed"][0])
    assert harness["pushed"][0].startswith("https://kuma/api/push/abc?")
    assert q == {"status": "up", "msg": "3+synced+1+skipped+0+failed", "ping": ""}


def test_weekly_forces_every_dataset_and_skips_the_polygons(harness):
    assert cron.main(["weekly"]) == 0
    assert harness["calls"] == [
        ["register-seed", "--from-file", "/etc/fontem-stats/datasets.txt"],
        ["sync", "--all", "--force"],
    ]


def test_a_polygon_failure_is_a_warning_and_the_sync_still_runs(harness, capsys):
    harness["rcs"]["nuts-polygons"] = 1
    assert cron.main(["daily"]) == 0
    assert harness["calls"][-1][0] == "sync"
    assert "nuts-polygons failed" in capsys.readouterr().out
    assert _query(harness["pushed"][0])["status"] == "up"


def test_a_failed_sync_is_the_exit_code_and_kuma_hears_down(harness):
    harness["rcs"]["sync"] = 2
    harness["prints"]["sync"] = "summary: 1 synced, 0 skipped, 2 failed, 10 rows"
    assert cron.main(["daily"]) == 2
    q = _query(harness["pushed"][0])
    assert q["status"] == "down"
    assert q["msg"] == "1+synced+0+skipped+2+failed"


def test_a_failed_seed_stops_the_run_before_any_sync(harness):
    harness["rcs"]["register-seed"] = 1
    assert cron.main(["weekly"]) == 1
    assert [c[0] for c in harness["calls"]] == ["register-seed"]
    q = _query(harness["pushed"][0])
    assert q["status"] == "down"
    assert q["msg"] == "unknown"


def test_a_crash_inside_a_step_counts_as_its_failure(harness, capsys):
    harness["raises"]["sync"] = RuntimeError("connection refused")
    assert cron.main(["daily"]) == 1
    assert "RuntimeError: connection refused" in capsys.readouterr().err
    assert _query(harness["pushed"][0])["status"] == "down"


def test_a_deadline_kill_still_reports_down(harness, monkeypatch):
    """activeDeadlineSeconds ends the pod with SIGTERM — how these jobs
    have usually died. Kuma must hear about it rather than go silent."""
    def killed(argv):
        if argv[0] == "sync":
            signal.raise_signal(signal.SIGTERM)
        return 0

    monkeypatch.setattr(cron.cli, "main", killed)
    with pytest.raises(SystemExit) as exit_info:
        cron.main(["weekly"])
    assert exit_info.value.code == 128 + signal.SIGTERM
    assert _query(harness["pushed"][0])["status"] == "down"


def test_no_kuma_url_means_no_push(harness, monkeypatch):
    monkeypatch.delenv("KUMA_PUSH_URL")
    assert cron.main(["daily"]) == 0
    assert harness["pushed"] == []


def test_a_kuma_outage_never_fails_the_job(harness, monkeypatch, capsys):
    def down(url, timeout=None):
        raise OSError("kuma unreachable")

    monkeypatch.setattr(cron.urllib.request, "urlopen", down)
    assert cron.main(["daily"]) == 0
    assert "kuma push failed" in capsys.readouterr().err


def test_the_weekly_mirrors_its_output_to_the_log_dir(harness, tmp_path):
    harness["prints"]["sync"] = "summary: 42 synced, 0 skipped, 0 failed, 1 rows"
    assert cron.main(["weekly", "--log-dir", str(tmp_path)]) == 0
    (log,) = list(tmp_path.glob("weekly-*.log"))
    text = log.read_text()
    assert "run start" in text
    assert "42 synced" in text
    assert "rc=0" in text


def test_an_unwritable_log_dir_is_a_warning_not_a_failure(harness, tmp_path, capsys):
    """The hostPath directory is root-owned and the image runs as 65532."""
    missing = tmp_path / "does" / "not" / "exist"
    assert cron.main(["weekly", "--log-dir", str(missing)]) == 0
    assert "no run log" in capsys.readouterr().err
    assert harness["calls"][-1] == ["sync", "--all", "--force"]


# ── Housekeeping around the sync ──────────────────────────────

def test_the_weekly_pauses_compression_for_exactly_the_forced_sync(harness):
    """The forced sync and TimescaleDB's compression job deadlocked every
    Sunday (2026-10-25: a dataset waited 478 min, then failed)."""
    assert cron.main(["weekly"]) == 0
    timeline = harness["timeline"]
    pause = timeline.index(("set_jobs_scheduled", [1000], False))
    sync = timeline.index(("cli", "sync"))
    resume = timeline.index(("set_jobs_scheduled", [1000], True))
    assert pause < sync < resume
    assert harness["db"].scheduled == {1000: True}


def test_the_weekly_schedules_compression_again_after_a_failed_sync(harness):
    harness["rcs"]["sync"] = 2
    assert cron.main(["weekly"]) == 2
    assert harness["db"].scheduled == {1000: True}


def test_the_weekly_schedules_compression_again_when_its_deadline_kills_it(
        harness, monkeypatch):
    """SIGTERM from activeDeadlineSeconds unwinds through the finally."""
    def killed(argv):
        if argv[0] == "sync":
            assert harness["db"].scheduled == {1000: False}
            signal.raise_signal(signal.SIGTERM)
        return 0

    monkeypatch.setattr(cron.cli, "main", killed)
    with pytest.raises(SystemExit):
        cron.main(["weekly"])
    assert harness["db"].scheduled == {1000: True}


def test_the_weekly_does_not_schedule_a_job_it_did_not_pause(harness):
    """A job someone else unscheduled stays as they left it."""
    harness["db"].scheduled = {1000: False}
    assert cron.main(["weekly"]) == 0
    assert harness["db"].scheduled == {1000: False}
    assert not [e for e in harness["timeline"] if e[0] == "set_jobs_scheduled" and e[1]]


def test_the_daily_pauses_nothing(harness):
    assert cron.main(["daily"]) == 0
    assert ("set_jobs_scheduled", [1000], False) not in harness["timeline"]
    assert harness["db"].scheduled == {1000: True}


def test_the_daily_schedules_a_job_a_killed_weekly_left_paused(harness, capsys):
    """SIGKILL gives the weekly no finally; the next daily puts it back."""
    harness["db"].scheduled = {1000: False}
    assert cron.main(["daily"]) == 0
    assert harness["db"].scheduled == {1000: True}
    assert "were unscheduled" in capsys.readouterr().out


def test_every_run_first_closes_runs_left_running_past_any_deadline(harness, capsys):
    harness["db"].abandoned = 18
    assert cron.main(["daily"]) == 0
    first = harness["timeline"][0]
    assert first[0] == "fail_abandoned_runs"
    assert first[1] > 12 * 3600  # longer than the weekly's activeDeadlineSeconds
    assert "closed 18 abandoned" in capsys.readouterr().out


def test_housekeeping_that_cannot_reach_the_database_does_not_stop_the_sync(
        harness, capsys):
    harness["db"].fail_on = {"fail_abandoned_runs"}
    assert cron.main(["weekly"]) == 0
    assert harness["calls"][-1] == ["sync", "--all", "--force"]
    assert "sync housekeeping failed" in capsys.readouterr().err


def test_a_compression_job_that_cannot_be_rescheduled_is_an_error(harness, capsys):
    """Loud, but it does not turn a good sync into a failed run."""
    def pause_only(job_ids, scheduled):
        if scheduled:
            raise RuntimeError("database unreachable")
        harness["db"].scheduled.update({j: scheduled for j in job_ids})

    harness["db"].set_jobs_scheduled = pause_only
    assert cron.main(["weekly"]) == 0
    assert "::error:: could not schedule compression job(s) [1000] again" in \
        capsys.readouterr().err


def test_a_run_is_recorded_in_the_etl_run_log(harness, run_log):
    """Prod had no Kuma push secret; its weekly failed three Sundays
    unnoticed. events.etl_run is what the freshness monitors read."""
    harness["prints"]["sync"] = "summary: 40 synced, 2 skipped, 0 failed, 900 rows"
    assert cron.main(["weekly"]) == 0
    assert run_log == [{"name": "fontem-stats-sync-weekly", "status": "success",
                        "summary": "40 synced 2 skipped 0 failed", "error": None}]


def test_a_failed_or_killed_run_is_recorded_as_failed(harness, run_log, monkeypatch):
    harness["rcs"]["sync"] = 2
    assert cron.main(["daily"]) == 2
    assert run_log[-1]["status"] == "failed"
    assert "exit code 2" in run_log[-1]["error"]

    def killed(argv):
        if argv[0] == "sync":
            signal.raise_signal(signal.SIGTERM)
        return 0
    monkeypatch.setattr(cron.cli, "main", killed)
    with pytest.raises(SystemExit):
        cron.main(["weekly"])
    assert run_log[-1]["status"] == "failed"


def test_an_unreachable_run_log_never_stops_the_sync(harness, run_log, capsys, monkeypatch):
    monkeypatch.setattr(FakeRunLog, "fail_enter", True)
    assert cron.main(["daily"]) == 0
    assert ["sync", "--stale-after", "1d"] in harness["calls"]
    assert "no run log" in capsys.readouterr().err
