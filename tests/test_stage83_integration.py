"""Stage 8.3 integration tests: scheduler, worker handler, CLI and monitor isolation."""

from __future__ import annotations

import json
import threading
from datetime import timedelta, timezone

import pytest
from sqlalchemy import func, select

import main as main_module
from discovery.database import Database
from discovery.database.migrations import upgrade_database
from discovery.database.models import PatternHypothesis, PatternRun
from discovery.patterns import (
    BUILTIN_JOB_TYPES,
    JOB_PATTERN_ANALYSIS,
    AnalysisJobStore,
    BudgetGuard,
    PatternAnalysisEngine,
    PatternAnalysisHandler,
    PatternAnalysisResult,
    Stage8Config,
    Stage8Scheduler,
    Stage8Worker,
    build_default_handlers,
)
from tests.conftest import MutableClock, sqlite_url
from tests.stage81_helpers import stage8_config
from tests.test_monitor_runtime import build_runtime
from tests.test_stage83_analysis import _balanced_specs, _seed

UTC = timezone.utc
T0 = __import__("datetime").datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
ANALYSIS_PARAMETERS: dict[str, object] = {
    "min_group_videos": 2,
    "min_group_channels": 2,
    "min_support_channels": 2,
    "bootstrap_iterations": 20,
    "holdout_fraction": 0.0,
    "min_data_confidence": 0.0,
    "random_seed": 42,
}


def _job_store(database, config: Stage8Config, clock) -> AnalysisJobStore:
    return AnalysisJobStore(
        database,
        clock=clock,
        lease_seconds=config.job_lease_seconds,
        max_attempts=config.job_max_attempts,
        retry_base_seconds=config.job_retry_base_seconds,
        retry_max_seconds=config.job_retry_max_seconds,
    )


def _db_count(database, model) -> int:
    with database.session() as session:
        return int(session.scalar(select(func.count()).select_from(model)) or 0)


def _configure_env(monkeypatch, tmp_path, **env):
    values = {
        "DATABASE_PATH": str(tmp_path / "stage83_cli.db"),
        "YOUTUBE_API_KEY": "",
        "S8_THUMBNAIL_STORAGE_DIR": str(tmp_path / "thumbs"),
        "S8_PATTERN_BOOTSTRAP_ITERATIONS": "20",
        "S8_PATTERN_MIN_GROUP_VIDEOS": "2",
        "S8_PATTERN_MIN_GROUP_CHANNELS": "2",
        "S8_PATTERN_RANDOM_SEED": "42",
    }
    values.update(env)
    for key, value in values.items():
        monkeypatch.setenv(key, str(value))


def test_public_exports_and_builtin_job_types_include_pattern_analysis():
    assert JOB_PATTERN_ANALYSIS == "pattern_analysis"
    assert JOB_PATTERN_ANALYSIS in BUILTIN_JOB_TYPES
    assert PatternAnalysisEngine is not None
    assert PatternAnalysisResult is not None
    assert PatternAnalysisHandler is not None


def test_scheduler_enqueues_pattern_analysis_and_dedupes(database, clock, tmp_path):
    clock.set(T0)
    config = stage8_config(tmp_path)
    store = _job_store(database, config, clock)
    scheduler = Stage8Scheduler(database, config, job_store=store, clock=clock)

    first = scheduler.enqueue_pattern_analysis(
        as_of=T0, parameters=ANALYSIS_PARAMETERS, priority=2
    )
    assert first["kind"] == "pattern_analysis"
    assert first["created"] is True
    assert first["as_of"] == T0.isoformat()
    job = first["job"]
    assert job["job_type"] == JOB_PATTERN_ANALYSIS
    assert job["status"] == "pending"
    assert job["priority"] == 2
    assert len(job["dedupe_key"]) <= 128
    assert job["dedupe_key"].startswith("pattern_analysis:")
    assert job["payload"]["as_of"] == T0.isoformat()
    assert job["payload"]["parameters"] == ANALYSIS_PARAMETERS

    duplicate = scheduler.enqueue_pattern_analysis(
        as_of=T0, parameters=ANALYSIS_PARAMETERS, priority=9
    )
    assert duplicate["created"] is False
    assert duplicate["job"]["id"] == job["id"]
    assert duplicate["job"]["priority"] == 2
    assert store.status_counts()["pending"] == 1

    different_parameters = scheduler.enqueue_pattern_analysis(
        as_of=T0,
        parameters={**ANALYSIS_PARAMETERS, "random_seed": 7},
    )
    assert different_parameters["created"] is True
    assert different_parameters["job"]["id"] != job["id"]

    different_as_of = scheduler.enqueue_pattern_analysis(
        as_of=T0 - timedelta(hours=1), parameters=ANALYSIS_PARAMETERS
    )
    assert different_as_of["created"] is True
    assert different_as_of["job"]["id"] not in {
        job["id"],
        different_parameters["job"]["id"],
    }
    assert store.status_counts()["pending"] == 3

    # Without an explicit as_of the scheduler resolves its clock now.
    implicit_first = scheduler.enqueue_pattern_analysis(
        parameters={**ANALYSIS_PARAMETERS, "random_seed": 11}
    )
    implicit_second = scheduler.enqueue_pattern_analysis(
        parameters={**ANALYSIS_PARAMETERS, "random_seed": 11}
    )
    assert implicit_first["created"] is True
    assert implicit_first["as_of"] == T0.isoformat()
    assert implicit_second["created"] is False
    assert implicit_second["job"]["id"] == implicit_first["job"]["id"]

    with pytest.raises(ValueError, match="unknown pattern analysis parameters"):
        scheduler.enqueue_pattern_analysis(parameters={"not_a_field": 1})
    with pytest.raises(ValueError, match="invalid pattern analysis parameters"):
        scheduler.enqueue_pattern_analysis(parameters={"bootstrap_iterations": 0})


def test_scheduler_implicit_as_of_dedupes_while_clock_advances(
    database, clock, tmp_path
):
    clock.set(T0)
    config = stage8_config(tmp_path)
    store = _job_store(database, config, clock)
    scheduler = Stage8Scheduler(database, config, job_store=store, clock=clock)

    first = scheduler.enqueue_pattern_analysis(parameters=ANALYSIS_PARAMETERS)
    assert first["created"] is True
    assert first["as_of"] == T0.isoformat()
    first_job = first["job"]
    assert first_job["payload"]["as_of"] == T0.isoformat()

    # Advancing the scheduler clock must not change the implicit "latest"
    # request identity or the cutoff captured by the existing job.
    clock.advance(seconds=37)
    second = scheduler.enqueue_pattern_analysis(parameters=ANALYSIS_PARAMETERS)
    assert second["created"] is False
    assert second["job"]["id"] == first_job["id"]
    assert second["as_of"] == T0.isoformat()
    assert second["job"]["payload"] == first_job["payload"]

    # Different effective parameters still create a distinct task, and the
    # first call for those parameters captures the new clock value.
    different_parameters = scheduler.enqueue_pattern_analysis(
        parameters={**ANALYSIS_PARAMETERS, "random_seed": 7}
    )
    assert different_parameters["created"] is True
    assert different_parameters["job"]["id"] != first_job["id"]
    assert different_parameters["as_of"] == clock.current.isoformat()

    # Semantically identical overrides map to the same task.
    same_effective_parameters = scheduler.enqueue_pattern_analysis(
        parameters={
            **ANALYSIS_PARAMETERS,
            "random_seed": 7,
            "bootstrap_iterations": 20.0,
        }
    )
    assert same_effective_parameters["created"] is False
    assert (
        same_effective_parameters["job"]["id"]
        == different_parameters["job"]["id"]
    )

    # Implicit latest and explicit historical periods remain separate tasks;
    # explicit cutoffs keep their existing same/different dedupe semantics.
    clock.advance(seconds=13)
    explicit_one = scheduler.enqueue_pattern_analysis(
        as_of=T0 - timedelta(days=1), parameters=ANALYSIS_PARAMETERS
    )
    explicit_same = scheduler.enqueue_pattern_analysis(
        as_of=T0 - timedelta(days=1), parameters=ANALYSIS_PARAMETERS
    )
    explicit_other_period = scheduler.enqueue_pattern_analysis(
        as_of=T0 - timedelta(days=2), parameters=ANALYSIS_PARAMETERS
    )
    assert explicit_one["created"] is True
    assert explicit_one["job"]["id"] != first_job["id"]
    assert explicit_same["created"] is False
    assert explicit_same["job"]["id"] == explicit_one["job"]["id"]
    assert explicit_other_period["created"] is True
    assert explicit_other_period["job"]["id"] not in {
        first_job["id"],
        different_parameters["job"]["id"],
        explicit_one["job"]["id"],
    }
    assert store.status_counts()["pending"] == 4


def test_worker_runs_pattern_analysis_job_successfully(
    database, clock, tmp_path
):
    _seed(database, _balanced_specs())
    clock.set(T0)
    config = stage8_config(tmp_path)
    store = _job_store(database, config, clock)
    scheduler = Stage8Scheduler(database, config, job_store=store, clock=clock)
    queued = scheduler.enqueue_pattern_analysis(
        as_of=T0, parameters=ANALYSIS_PARAMETERS
    )
    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        clock=clock,
        worker_id="pattern-worker",
        heartbeat_interval=5.0,
        poll_interval=0.01,
    )

    result = worker.run_once()
    assert result is not None
    assert result.job_type == JOB_PATTERN_ANALYSIS
    assert result.status == "completed"
    assert result.retryable is None
    outcome = result.outcome
    assert outcome is not None
    assert outcome["status"] == "completed"
    assert outcome["reused_existing"] is False
    assert outcome["as_of"] == T0.isoformat()
    assert int(outcome["hypotheses_count"]) > 0
    assert int(outcome["counterexamples_count"]) > 0

    runs = PatternAnalysisEngine(database, config, clock=clock).list_runs(limit=10)
    assert len(runs) == 1
    assert runs[0]["id"] == outcome["run_id"]
    assert runs[0]["run_key"] == outcome["run_key"]
    assert runs[0]["status"] == "completed"
    assert _db_count(database, PatternRun) == 1
    assert _db_count(database, PatternHypothesis) == outcome["hypotheses_count"]

    job = store.get_job(int(queued["job"]["id"]))
    assert job is not None and job["status"] == "completed"
    assert job["attempts"] == 1
    assert job["finished_at"] is not None
    assert store.status_counts()["completed"] == 1
    budget = BudgetGuard(database, config, clock=clock).status(now=clock.current)
    assert budget["consumed"]["tasks"] == 1
    assert budget["active_reserved"]["tasks"] == 0


def test_worker_retries_pattern_analysis_failure_and_rejects_invalid_payload(
    database, clock, tmp_path
):
    _seed(database, _balanced_specs())
    clock.set(T0)
    config = stage8_config(
        tmp_path,
        job_retry_base_seconds=10.0,
        job_retry_max_seconds=60.0,
        job_max_attempts=3,
    )
    store = _job_store(database, config, clock)
    scheduler = Stage8Scheduler(database, config, job_store=store, clock=clock)
    queued = scheduler.enqueue_pattern_analysis(
        as_of=T0, parameters=ANALYSIS_PARAMETERS
    )

    attempts = {"calls": 0}

    def flaky_factory(database_arg, config_arg, clock_arg):
        attempts["calls"] += 1
        if attempts["calls"] == 1:
            raise RuntimeError("transient pattern engine failure")
        return PatternAnalysisEngine(database_arg, config_arg, clock=clock_arg)

    handlers = build_default_handlers(
        database,
        config,
        job_store=store,
        clock=clock,
        pattern_engine_factory=flaky_factory,
    )
    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers=handlers,
        clock=clock,
        worker_id="retry-worker",
        heartbeat_interval=5.0,
        poll_interval=0.01,
    )

    first = worker.run_once()
    assert first is not None
    assert first.status == "pending"
    assert first.retryable is True
    assert "transient pattern engine failure" in (first.error or "")
    job_after_failure = store.get_job(int(queued["job"]["id"]))
    assert job_after_failure is not None
    assert job_after_failure["status"] == "pending"
    assert job_after_failure["attempts"] == 1
    assert job_after_failure["next_attempt_at"] is not None
    assert job_after_failure["finished_at"] is None
    assert _db_count(database, PatternRun) == 0

    # Backoff prevents an immediate retry before next_attempt_at.
    assert worker.run_once() is None
    clock.advance(seconds=11)
    second = worker.run_once()
    assert second is not None
    assert second.status == "completed"
    assert attempts["calls"] == 2
    assert second.outcome is not None
    assert second.outcome["reused_existing"] is False
    job_after_success = store.get_job(int(queued["job"]["id"]))
    assert job_after_success is not None
    assert job_after_success["attempts"] == 2
    assert _db_count(database, PatternRun) == 1

    # Validation errors are permanent failures, not endless retries.
    invalid = store.enqueue(
        job_type=JOB_PATTERN_ANALYSIS,
        dedupe_key="pattern_analysis:invalid-payload",
        payload={"as_of": "not-a-timestamp"},
    )
    failed = worker.run_once()
    assert failed is not None
    assert failed.job_id == int(invalid["job"]["id"])
    assert failed.status == "failed"
    assert failed.retryable is False
    assert "as_of" in (failed.error or "")
    invalid_after = store.get_job(int(invalid["job"]["id"]))
    assert invalid_after is not None
    assert invalid_after["status"] == "failed"
    assert invalid_after["attempts"] == 1
    assert store.status_counts()["failed"] == 1


def test_repeated_pattern_analysis_run_key_reuses_persisted_run(
    database, clock, tmp_path
):
    _seed(database, _balanced_specs())
    clock.set(T0)
    config = stage8_config(tmp_path)
    store = _job_store(database, config, clock)
    scheduler = Stage8Scheduler(database, config, job_store=store, clock=clock)
    first_job = scheduler.enqueue_pattern_analysis(
        as_of=T0, parameters=ANALYSIS_PARAMETERS
    )
    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        clock=clock,
        worker_id="repeat-worker",
        heartbeat_interval=5.0,
        poll_interval=0.01,
    )
    first = worker.run_once()
    assert first is not None and first.status == "completed"
    assert first.outcome is not None
    assert first.outcome["reused_existing"] is False

    # A differently-keyed job with the exact same as_of/parameters must reuse
    # the persisted PatternRun by run_key instead of duplicating rows.
    second_job = store.enqueue(
        job_type=JOB_PATTERN_ANALYSIS,
        dedupe_key="pattern_analysis:manual-repeat",
        payload=dict(first_job["job"]["payload"]),
    )
    assert second_job["created"] is True
    second = worker.run_once()
    assert second is not None and second.status == "completed"
    assert second.outcome is not None
    assert second.outcome["reused_existing"] is True
    assert second.outcome["run_id"] == first.outcome["run_id"]
    assert second.outcome["run_key"] == first.outcome["run_key"]
    assert second.outcome["hypotheses_count"] == first.outcome["hypotheses_count"]
    assert _db_count(database, PatternRun) == 1
    assert (
        _db_count(database, PatternHypothesis)
        == first.outcome["hypotheses_count"]
    )
    assert store.status_counts()["completed"] == 2


def test_stage8_config_prints_pattern_settings(monkeypatch, tmp_path, capsys):
    _configure_env(
        monkeypatch,
        tmp_path,
        S8_PATTERN_BOOTSTRAP_ITERATIONS="300",
        S8_PATTERN_MIN_GROUP_VIDEOS="4",
        S8_PATTERN_MIN_GROUP_CHANNELS="3",
    )
    for key in (
        "S8_PATTERN_MAX_VIDEOS",
        "S8_PATTERN_MAX_ANALYSIS_SECONDS",
        "S8_PATTERN_RANDOM_SEED",
        "S8_PATTERN_SUCCESS_MIN_VIEWS_PER_DAY",
    ):
        monkeypatch.delenv(key, raising=False)
    assert main_module.main(["stage8", "config"]) == 0
    output = capsys.readouterr().out
    assert "pattern_max_videos: 1000" in output
    assert "pattern_max_analysis_seconds: 30.0" in output
    assert "pattern_bootstrap_iterations: 300" in output
    assert "pattern_random_seed: 42" in output
    assert "pattern_min_group_videos: 4" in output
    assert "pattern_min_group_channels: 3" in output
    assert "pattern_success_min_views_per_day: 1000.0" in output
    assert not (tmp_path / "stage83_cli.db").exists()


def test_cli_analyze_worker_and_report(monkeypatch, tmp_path, capsys):
    _configure_env(monkeypatch, tmp_path, S8_WORKER_ENABLED="true")
    url = sqlite_url(tmp_path / "stage83_cli.db")
    upgrade_database(url)
    with Database(url) as db:
        _seed(db, _balanced_specs())

    assert main_module.main(["stage8", "report"]) == 1
    assert "No completed pattern analysis found" in capsys.readouterr().err

    as_of_text = T0.isoformat()
    assert main_module.main(["stage8", "analyze", "--as-of", as_of_text]) == 0
    analyze_out = capsys.readouterr().out
    assert "pattern_analysis job #" in analyze_out
    assert "created" in analyze_out
    assert "status=pending" in analyze_out
    assert as_of_text in analyze_out

    # Repeating the same analyze request is idempotent.
    assert main_module.main(["stage8", "analyze", "--as-of", as_of_text]) == 0
    again_out = capsys.readouterr().out
    assert "already exists" in again_out
    assert "status=pending" in again_out

    with Database(url) as db:
        store = _job_store(db, Stage8Config(_env_file=None), MutableClock(T0))
        jobs = store.list_jobs(job_type=JOB_PATTERN_ANALYSIS)
        assert len(jobs) == 1
        assert jobs[0]["status"] == "pending"
        assert jobs[0]["payload"]["as_of"] == as_of_text
        job_id = int(jobs[0]["id"])

    assert main_module.main(["stage8", "worker", "--once"]) == 0
    worker_out = capsys.readouterr().out
    worker_payload = json.loads(worker_out)
    assert worker_payload["job_id"] == job_id
    assert worker_payload["job_type"] == JOB_PATTERN_ANALYSIS
    assert worker_payload["status"] == "completed"

    assert main_module.main(["stage8", "report"]) == 0
    report_out = capsys.readouterr().out
    assert "PATTERN ANALYSIS REPORT" in report_out
    assert "hypotheses=" in report_out
    assert "feature=title_has_question" in report_out
    feature_line = next(
        line
        for line in report_out.splitlines()
        if "feature=title_has_question" in line
    )
    assert "direction=negative" in feature_line
    assert "sample: videos=" in report_out
    assert "supporting: videos=" in report_out
    assert "confidence: data=" in report_out
    assert "limitations:" in report_out
    assert "counterexamples" in report_out
    assert "not the probability of success" in report_out

    assert main_module.main(["stage8", "report", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run"]["status"] == "completed"
    assert payload["hypotheses_count"] > 0
    assert "not the probability of success" in payload["confidence_note"]
    title_entry = next(
        entry
        for entry in payload["hypotheses"]
        if entry["hypothesis"]["definition"].get("feature_name")
        == "title_has_question"
    )
    assert title_entry["hypothesis"]["definition"]["direction"] == "negative"
    assert isinstance(title_entry["counterexamples"], list)


def test_report_finds_completed_run_beyond_100_newer_non_completed(
    monkeypatch, tmp_path, capsys
):
    _configure_env(monkeypatch, tmp_path)
    url = sqlite_url(tmp_path / "stage83_cli.db")
    upgrade_database(url)

    def add_run(session, run_key, status, timestamp):
        run = PatternRun(
            run_key=run_key,
            calculated_at=timestamp,
            as_of=timestamp,
            algorithm_version="stage83-pattern-v1",
            input_fingerprint=f"fingerprint-{run_key}",
            parameters={},
            status=status,
            dataset_summary={},
            limitations=[],
            created_at=timestamp,
        )
        session.add(run)
        session.flush()
        return int(run.id)

    with Database(url) as db:
        with db.session() as session:
            completed_id = add_run(session, "completed-old", "completed", T0)
            for index in range(101):
                add_run(
                    session,
                    f"newer-{index:03d}",
                    "partial" if index % 2 == 0 else "insufficient_data",
                    T0 + timedelta(minutes=index + 1),
                )

    assert main_module.main(["stage8", "report"]) == 0
    captured = capsys.readouterr()
    assert f"run #{completed_id}" in captured.out
    assert "hypotheses=0" in captured.out
    assert "No hypotheses were produced" in captured.out
    assert "No completed pattern analysis found" not in captured.err

    assert main_module.main(["stage8", "report", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run"]["id"] == completed_id
    assert payload["run"]["status"] == "completed"

    with Database(url) as db:
        with db.session() as session:
            newer_completed_id = add_run(
                session,
                "completed-newer",
                "completed",
                T0 + timedelta(minutes=200),
            )

    assert main_module.main(["stage8", "report", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run"]["id"] == newer_completed_id


def test_pattern_analysis_worker_does_not_block_monitor_runtime(
    database, repository, clock, tmp_path
):
    _seed(database, _balanced_specs())
    clock.set(T0)
    config = stage8_config(tmp_path)
    store = _job_store(database, config, clock)
    scheduler = Stage8Scheduler(database, config, job_store=store, clock=clock)
    queued = scheduler.enqueue_pattern_analysis(
        as_of=T0, parameters=ANALYSIS_PARAMETERS
    )

    entered = threading.Event()
    release = threading.Event()

    def slow_factory(database_arg, config_arg, clock_arg):
        entered.set()
        assert release.wait(timeout=10.0)
        return PatternAnalysisEngine(database_arg, config_arg, clock=clock_arg)

    handlers = build_default_handlers(
        database,
        config,
        job_store=store,
        clock=clock,
        pattern_engine_factory=slow_factory,
    )
    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers=handlers,
        clock=clock,
        worker_id="slow-pattern-worker",
        heartbeat_interval=5.0,
        poll_interval=0.01,
    )
    results: dict[str, object] = {}

    def run_worker() -> None:
        try:
            results["result"] = worker.run_once()
        except BaseException as exc:  # pragma: no cover - defensive
            results["error"] = exc

    thread = threading.Thread(target=run_worker, daemon=True)
    thread.start()
    assert entered.wait(timeout=5.0)
    leased = store.get_job(int(queued["job"]["id"]))
    assert leased is not None and leased["status"] == "leased"

    runtime = build_runtime(repository, clock)
    try:
        runtime.initialize()
        runtime.activate()
        cycle = runtime.run_cycle()
        assert cycle is not None
        assert cycle["status"] in {"completed", "partial"}
        # The monitor cycle and job status queries completed while the pattern
        # engine call is still blocked in the separate worker thread.
        assert not release.is_set()
        assert store.status_counts()["leased"] == 1
    finally:
        runtime.close()
        release.set()
        thread.join(timeout=10.0)

    assert not thread.is_alive()
    assert "error" not in results
    result = results.get("result")
    assert result is not None
    assert result.status == "completed"
    assert result.outcome is not None
    assert int(result.outcome["hypotheses_count"]) > 0
    assert _db_count(database, PatternRun) == 1


def test_expired_lease_recovery_releases_stale_reservation_for_retry(
    database, clock, tmp_path
):
    _seed(database, _balanced_specs())
    clock.set(T0)
    config = stage8_config(
        tmp_path,
        job_lease_seconds=10,
        budget_reservation_ttl_seconds=600,
        budget_max_tasks_per_day=1,
        job_retry_base_seconds=10.0,
        job_max_attempts=3,
    )
    store = _job_store(database, config, clock)
    scheduler = Stage8Scheduler(database, config, job_store=store, clock=clock)
    queued = scheduler.enqueue_pattern_analysis(
        as_of=T0, parameters=ANALYSIS_PARAMETERS
    )
    job_id = int(queued["job"]["id"])

    # Simulate a Worker that claimed the job and reserved budget, then died.
    claimed = store.claim("dead-worker", now=T0, lease_seconds=10)
    assert claimed is not None
    assert int(claimed["id"]) == job_id
    stale_token = str(claimed["lease_token"])
    stale_key = f"job:{job_id}:{stale_token}"
    budget = BudgetGuard(database, config, clock=clock)
    budget.reserve(
        stale_key,
        {"tasks": 1},
        job_id=job_id,
        lease_token=stale_token,
        ttl_seconds=config.budget_reservation_ttl_seconds,
        now=T0,
    )
    before = budget.status(now=T0)
    assert before["active_reserved"]["tasks"] == 1
    assert before["available"]["tasks"] == 0

    # Lease expires at +10s while the reservation TTL is still valid until +600s.
    clock.advance(seconds=20)
    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        clock=clock,
        worker_id="recovery-worker",
        heartbeat_interval=60.0,
        poll_interval=0.01,
    )
    result = worker.run_once()
    assert result is not None
    assert result.job_id == job_id
    assert result.status == "completed"
    assert result.outcome is not None
    assert int(result.outcome["hypotheses_count"]) > 0

    job = store.get_job(job_id)
    assert job is not None
    assert job["status"] == "completed"
    assert job["attempts"] == 2
    stale_reservation = budget.get_reservation(stale_key)
    assert stale_reservation is not None
    assert stale_reservation["status"] == "released"
    assert stale_reservation["reason"] == "lease expired; budget reservation recovered"

    after = budget.status(now=clock.current)
    assert after["consumed"]["tasks"] == 1
    assert after["active_reserved"]["tasks"] == 0
    assert after["available"]["tasks"] == 0
    assert after["reservation_counts"]["released"] == 1
    assert after["reservation_counts"]["committed"] == 1
    released_events = budget.list_events(
        event_type="released", reservation_key=stale_key
    )
    assert len(released_events) == 1
    assert released_events[0]["details"]["recovery"] == "expired_lease"


def test_expired_lease_recovery_preserves_live_other_job_and_is_idempotent(
    database, clock, tmp_path
):
    clock.set(T0)
    config = stage8_config(
        tmp_path,
        job_lease_seconds=10,
        budget_reservation_ttl_seconds=600,
        budget_max_tasks_per_day=5,
        job_max_attempts=3,
    )
    store = _job_store(database, config, clock)
    expired_job = store.enqueue(
        job_type="test_job", dedupe_key="expired-a"
    )["job"]
    direct_claim = store.claim("dead-worker", now=T0, lease_seconds=10)
    assert direct_claim is not None
    assert int(direct_claim["id"]) == int(expired_job["id"])
    live_job = store.enqueue(
        job_type="test_job", dedupe_key="live-b"
    )["job"]
    live_claim = store.claim("live-worker", now=T0, lease_seconds=100)
    assert live_claim is not None
    assert int(live_claim["id"]) == int(live_job["id"])
    expired_token = str(direct_claim["lease_token"])
    live_token = str(live_claim["lease_token"])
    expired_key = f"job:{direct_claim['id']}:{expired_token}"
    live_key = f"job:{live_claim['id']}:{live_token}"
    budget = BudgetGuard(database, config, clock=clock)
    budget.reserve(
        expired_key,
        {"tasks": 1},
        job_id=int(direct_claim["id"]),
        lease_token=expired_token,
        ttl_seconds=600,
        now=T0,
    )
    budget.reserve(
        live_key,
        {"tasks": 1},
        job_id=int(live_claim["id"]),
        lease_token=live_token,
        ttl_seconds=600,
        now=T0,
    )

    clock.advance(seconds=20)
    assert store.recover_expired_leases(now=clock.current) == 1

    recovered_job = store.get_job(int(direct_claim["id"]))
    assert recovered_job is not None
    assert recovered_job["status"] == "pending"
    assert recovered_job["lease_token"] is None
    live_row = store.get_job(int(live_claim["id"]))
    assert live_row is not None
    assert live_row["status"] == "leased"
    assert live_row["lease_token"] == live_token
    assert live_row["lease_expires_at"] > clock.current

    assert budget.get_reservation(expired_key)["status"] == "released"
    assert budget.get_reservation(live_key)["status"] == "active"

    # A second recovery is a no-op and does not duplicate release journal rows.
    assert store.recover_expired_leases(now=clock.current) == 0
    assert budget.get_reservation(expired_key)["status"] == "released"
    assert budget.get_reservation(live_key)["status"] == "active"
    assert len(
        budget.list_events(event_type="released", reservation_key=expired_key)
    ) == 1
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 0
    assert status["active_reserved"]["tasks"] == 1
    assert status["reservation_counts"]["released"] == 1
    assert status["reservation_counts"]["active"] == 1


def test_expired_lease_recovery_releases_only_exact_stale_lease(
    database, clock, tmp_path
):
    clock.set(T0)
    config = stage8_config(
        tmp_path,
        job_lease_seconds=10,
        budget_reservation_ttl_seconds=600,
        budget_max_tasks_per_day=10,
        job_max_attempts=3,
    )
    store = _job_store(database, config, clock)
    job_a = store.enqueue(job_type="test_job", dedupe_key="job-a")["job"]
    claimed = store.claim("dead-worker", now=T0, lease_seconds=10)
    assert claimed is not None
    assert int(claimed["id"]) == int(job_a["id"])
    token = str(claimed["lease_token"])
    job_b = store.enqueue(job_type="test_job", dedupe_key="job-b")["job"]

    budget = BudgetGuard(database, config, clock=clock)
    exact_key = f"job:{claimed['id']}:{token}"
    older_run_token = "older-run-token"
    older_run_key = f"job:{claimed['id']}:{older_run_token}"
    same_token_other_job_key = f"job:{job_b['id']}:{token}"
    committed_token = "committed-token"
    committed_key = f"job:{claimed['id']}:{committed_token}"

    budget.reserve(
        exact_key,
        {"tasks": 1},
        job_id=int(claimed["id"]),
        lease_token=token,
        ttl_seconds=600,
        now=T0,
    )
    budget.reserve(
        older_run_key,
        {"tasks": 1},
        job_id=int(claimed["id"]),
        lease_token=older_run_token,
        ttl_seconds=600,
        now=T0,
    )
    budget.reserve(
        same_token_other_job_key,
        {"tasks": 1},
        job_id=int(job_b["id"]),
        lease_token=token,
        ttl_seconds=600,
        now=T0,
    )
    budget.reserve(
        committed_key,
        {"tasks": 1},
        job_id=int(claimed["id"]),
        lease_token=committed_token,
        ttl_seconds=600,
        now=T0,
    )
    budget.commit(committed_key, lease_token=committed_token, now=T0)

    clock.advance(seconds=20)
    assert store.recover_expired_leases(now=clock.current) == 1

    assert budget.get_reservation(exact_key)["status"] == "released"
    assert budget.get_reservation(older_run_key)["status"] == "active"
    assert budget.get_reservation(same_token_other_job_key)["status"] == "active"
    committed = budget.get_reservation(committed_key)
    assert committed is not None
    assert committed["status"] == "committed"
    assert committed["actual_resources"] == {"tasks": 1}

    assert len(
        budget.list_events(event_type="released", reservation_key=exact_key)
    ) == 1
    assert budget.list_events(
        event_type="released", reservation_key=older_run_key
    ) == []
    assert budget.list_events(
        event_type="released", reservation_key=same_token_other_job_key
    ) == []

    assert store.recover_expired_leases(now=clock.current) == 0
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 1
    assert status["active_reserved"]["tasks"] == 2
    assert status["reservation_counts"] == {
        "active": 2,
        "committed": 1,
        "released": 1,
        "expired": 0,
    }
