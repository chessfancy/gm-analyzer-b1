from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from chessgrandmaster.coordinator import (
    BundleValidationError,
    Coordinator,
    FilesystemBundleTransport,
    JobState,
    JobConflictError,
    LocalWorker,
    PROFILE_REGISTRY,
    ProviderProfile,
    write_checksums,
)
from chessgrandmaster.cli import build_parser


def make_job_bundle(root: Path, job_id: str = "job-a", *, config_hash: str = "cfg-a") -> Path:
    root.mkdir(parents=True)
    input_bytes = b"[Event \"fixture\"]\n\n1. e4 e5 *\n"
    (root / "input.pgn").write_bytes(input_bytes)
    job = {
        "schema_version": "cgm-job-1",
        "job_id": job_id,
        "tournament_id": "tournament-a",
        "tournament_revision": 1,
        "shard_index": 0,
        "input": {
            "key": f"tournaments/tournament-a/revisions/0001/shards/0000/input.pgn",
            "sha256": __import__("hashlib").sha256(input_bytes).hexdigest(),
            "games": 1,
            "plies": 2,
            "canonical_game_fingerprints": ["fingerprint-a"],
        },
        "analysis": {"pipeline_version": 3, "engine": "stockfish19", "depth": 19},
        "config_hash": config_hash,
    }
    manifest = {
        "schema_version": "cgm-tournament-1",
        "tournament_id": "tournament-a",
        "revision": 1,
        "shards": [{"job_id": job_id, "shard_index": 0}],
    }
    (root / "job.json").write_text(json.dumps(job, sort_keys=True), encoding="utf-8")
    (root / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True), encoding="utf-8"
    )
    write_checksums(root)
    return root


def make_result_bundle(
    root: Path,
    job_id: str = "job-a",
    *,
    config_hash: str = "cfg-a",
    input_sha256: str | None = None,
) -> Path:
    root.mkdir(parents=True)
    input_sha256 = input_sha256 or __import__("hashlib").sha256(
        b"[Event \"fixture\"]\n\n1. e4 e5 *\n"
    ).hexdigest()
    result = {
        "schema_version": "cgm-job-result-1",
        "job_id": job_id,
        "config_hash": config_hash,
        "input": {
            "sha256": input_sha256,
            "key": "tournaments/tournament-a/revisions/0001/shards/0000/input.pgn",
        },
        "shard_index": 0,
    }
    (root / "job-result.json").write_text(
        json.dumps(result, sort_keys=True), encoding="utf-8"
    )
    (root / "analysis.sqlite").write_bytes(b"SQLite fixture")
    (root / "Mistakes.pgn").write_text("", encoding="utf-8")
    (root / "Blunders.pgn").write_text("", encoding="utf-8")
    (root / "raw-uci").mkdir()
    (root / "raw-uci" / "game-0001.uci").write_text("bestmove e2e4\n", encoding="utf-8")
    write_checksums(root)
    return root


def make_coordinator(tmp_path: Path) -> Coordinator:
    return Coordinator(
        tmp_path / "coordinator.sqlite",
        archive_root=tmp_path / "archive",
        default_lease_seconds=300,
    )


def test_durable_state_machine_reaches_completed(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    job_bundle = make_job_bundle(tmp_path / "job")

    registered = coordinator.register_job(job_bundle)
    assert registered == "job-a"
    assert coordinator.get_job("job-a").state is JobState.PENDING

    lease = coordinator.lease_next("worker-1", "kaggle")
    assert lease is not None
    assert lease.job_id == "job-a"
    assert coordinator.get_job("job-a").state is JobState.LEASED

    exported = coordinator.export_job("job-a", tmp_path / "exported")
    assert exported == tmp_path / "exported"
    assert (exported / "job.json").is_file()
    assert coordinator.get_job("job-a").state is JobState.EXPORTED

    coordinator.mark_running("job-a")
    assert coordinator.get_job("job-a").state is JobState.RUNNING

    result = make_result_bundle(tmp_path / "result")
    receipt = coordinator.import_result(result)
    assert receipt.job_id == "job-a"
    assert coordinator.get_job("job-a").state is JobState.COMPLETED
    assert coordinator.get_attempts("job-a")[0].state is JobState.COMPLETED
    assert Path(receipt.archive_path, "job-result.json").is_file()
    assert Path(receipt.archive_path, "metadata.json").is_file()


def test_duplicate_registration_is_idempotent(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    original = make_job_bundle(tmp_path / "job-original")
    duplicate = tmp_path / "job-duplicate"
    __import__("shutil").copytree(original, duplicate)

    first = coordinator.register_job(original)
    second = coordinator.register_job(duplicate)

    assert first == second == "job-a"
    assert len(coordinator.list_jobs()) == 1


def test_registration_rejects_immutable_job_conflict(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    original = make_job_bundle(tmp_path / "job-original")
    changed = make_job_bundle(tmp_path / "job-changed", config_hash="different")
    coordinator.register_job(original)

    with pytest.raises(JobConflictError):
        coordinator.register_job(changed)


def test_sqlite_state_reopens_without_losing_queue_or_attempts(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")
    coordinator.lease_next("worker-1", "kaggle")

    reopened = Coordinator(
        tmp_path / "coordinator.sqlite",
        archive_root=tmp_path / "archive",
        default_lease_seconds=300,
    )

    assert reopened.get_job("job-a").state is JobState.LEASED
    assert len(reopened.get_attempts("job-a")) == 1


def test_lease_filters_by_min_priority_and_max_plies(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)

    big = make_job_bundle(tmp_path / "big", "job-big")
    small = make_job_bundle(tmp_path / "small", "job-small")
    low = make_job_bundle(tmp_path / "low", "job-low")

    for bundle, plies in ((big, 2500), (small, 1800), (low, 1000)):
        job_path = bundle / "job.json"
        job = json.loads(job_path.read_text(encoding="utf-8"))
        job["input"]["plies"] = plies
        job_path.write_text(json.dumps(job, sort_keys=True), encoding="utf-8")
        write_checksums(bundle)

    coordinator.register_job(big, priority=700)
    coordinator.register_job(small, priority=650)
    coordinator.register_job(low, priority=100)

    deepnote = coordinator.lease_next(
        "deepnote-worker",
        "deepnote",
        min_priority=500,
        max_plies=2000,
    )
    assert deepnote is not None
    assert deepnote.job_id == "job-small"

    kaggle = coordinator.lease_next(
        "kaggle-worker",
        "kaggle",
        min_priority=500,
    )
    assert kaggle is not None
    assert kaggle.job_id == "job-big"

    assert coordinator.get_job("job-low").state is JobState.PENDING


def test_filesystem_transport_validates_and_copies_job_bundle(tmp_path: Path):
    job = make_job_bundle(tmp_path / "job")
    transport = FilesystemBundleTransport()

    exported = transport.export_job(job, tmp_path / "transport-export")

    assert (exported / "job.json").read_bytes() == (job / "job.json").read_bytes()



def test_lease_order_is_deterministic_by_priority_then_registration_age(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    make_job_bundle(tmp_path / "job-z", "job-z")
    make_job_bundle(tmp_path / "job-a", "job-a")
    coordinator.register_job(tmp_path / "job-z")
    coordinator.register_job(tmp_path / "job-a")

    first = coordinator.lease_next("worker-1", "kaggle")
    second = coordinator.lease_next("worker-2", "kaggle")

    assert first is not None and second is not None
    # Equal-priority jobs are FIFO by registration time, not lexical ID.
    assert [first.job_id, second.job_id] == ["job-z", "job-a"]


def test_expired_lease_becomes_stale_and_retry_pending(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")
    coordinator.lease_next("worker-1", "deepnote", lease_seconds=-1)

    recovered = coordinator.recover_stale_attempts()

    assert recovered == 1
    assert coordinator.get_job("job-a").state is JobState.RETRY_PENDING
    assert coordinator.get_job("job-a").next_eligible_at is not None
    assert coordinator.get_attempts("job-a")[0].state is JobState.STALE

    # An expired lease counts as a failed attempt and waits out the backoff.
    assert coordinator.lease_next("worker-2", "deepnote") is None
    coordinator.retry_job("job-a")
    retry = coordinator.lease_next("worker-2", "deepnote")
    assert retry is not None
    assert retry.attempt_number == 2
    assert coordinator.get_job("job-a").state is JobState.LEASED


def test_result_checksum_failure_is_rejected_and_preserved(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")
    coordinator.lease_next("worker-1", "kaggle")
    coordinator.export_job("job-a", tmp_path / "exported")

    result = make_result_bundle(tmp_path / "bad-result")
    (result / "analysis.sqlite").write_bytes(b"tampered")

    with pytest.raises(BundleValidationError):
        coordinator.import_result(result)

    assert coordinator.get_job("job-a").state is JobState.EXPORTED
    rejected = list((tmp_path / "archive" / "rejected").iterdir())
    assert rejected
    assert (rejected[0] / "analysis.sqlite").read_bytes() == b"tampered"


def test_result_identity_mismatch_never_completes_job(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")
    coordinator.lease_next("worker-1", "kaggle")
    coordinator.export_job("job-a", tmp_path / "exported")

    result = make_result_bundle(tmp_path / "wrong-result", config_hash="wrong")
    with pytest.raises(BundleValidationError):
        coordinator.import_result(result)

    assert coordinator.get_job("job-a").state is JobState.EXPORTED
    assert coordinator.get_attempts("job-a")[0].state is JobState.EXPORTED
    assert not list((tmp_path / "archive" / "accepted").rglob("metadata.json"))

def test_result_input_identity_mismatch_is_rejected(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")
    coordinator.lease_next("worker-1", "kaggle")
    coordinator.export_job("job-a", tmp_path / "exported")

    result = make_result_bundle(tmp_path / "wrong-input", input_sha256="0" * 64)
    with pytest.raises(BundleValidationError):
        coordinator.import_result(result)

    assert coordinator.get_job("job-a").state is JobState.EXPORTED
    assert list((tmp_path / "archive" / "rejected").iterdir())


def test_checksums_use_the_canonical_nested_envelope(tmp_path: Path):
    job = make_job_bundle(tmp_path / "job")

    checksums = json.loads((job / "checksums.json").read_text(encoding="utf-8"))

    assert checksums["schema_version"] == "cgm-checksums-1"
    assert set(checksums) == {"schema_version", "files"}
    assert set(checksums["files"]) == {"input.pgn", "job.json", "manifest.json"}
    assert "input.pgn" not in checksums


def test_registered_result_requires_input_sha256(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")
    coordinator.lease_next("worker-1", "kaggle")
    coordinator.export_job("job-a", tmp_path / "exported")

    result = make_result_bundle(tmp_path / "missing-input-sha")
    payload = json.loads((result / "job-result.json").read_text(encoding="utf-8"))
    del payload["input"]["sha256"]
    (result / "job-result.json").write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    write_checksums(result)

    with pytest.raises(BundleValidationError, match="input_sha256"):
        coordinator.import_result(result)

    assert coordinator.get_job("job-a").state is JobState.EXPORTED


def test_registered_result_compares_carried_tournament_identity(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")
    coordinator.lease_next("worker-1", "kaggle")
    coordinator.export_job("job-a", tmp_path / "exported")

    result = make_result_bundle(tmp_path / "wrong-tournament")
    payload = json.loads((result / "job-result.json").read_text(encoding="utf-8"))
    payload["tournament_id"] = "different-tournament"
    (result / "job-result.json").write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    write_checksums(result)

    with pytest.raises(BundleValidationError, match="tournament_id"):
        coordinator.import_result(result)

    assert coordinator.get_job("job-a").state is JobState.EXPORTED


def test_profiles_stay_outside_job_spec_and_oracle_is_secondary(tmp_path: Path):
    expected = {
        "kaggle": (4, 1, 1536),
        "deepnote": (2, 1, 768),
        "molab-marimo": (4, 1, 1536),
        "codespaces": (2, 1, 1024),
        "oracle-urgent": (2, 1, 1536),
    }
    for name, resources in expected.items():
        profile = PROFILE_REGISTRY[name]
        assert (profile.workers, profile.threads, profile.hash_mb) == resources
        assert isinstance(profile, ProviderProfile)
    assert PROFILE_REGISTRY["oracle-urgent"].role == "secondary-urgent"
    assert PROFILE_REGISTRY["oracle-urgent"].max_concurrent_jobs == 1

    job = make_job_bundle(tmp_path / "job")
    job_payload = json.loads((job / "job.json").read_text(encoding="utf-8"))
    forbidden = {"provider", "workers", "threads", "hash_mb", "hash_mb", "binary"}
    assert forbidden.isdisjoint(job_payload)
    assert "oracle-urgent" not in (job / "job.json").read_text(encoding="utf-8")


def test_oracle_profile_is_one_job_at_a_time(tmp_path: Path):
    coordinator = make_coordinator(tmp_path)
    make_job_bundle(tmp_path / "job-a", "job-a")
    make_job_bundle(tmp_path / "job-b", "job-b")
    coordinator.register_job(tmp_path / "job-a")
    coordinator.register_job(tmp_path / "job-b")

    first = coordinator.lease_next("oracle", "oracle-urgent")
    second = coordinator.lease_next("oracle", "oracle-urgent")

    assert first is not None
    assert second is None


def test_local_worker_materializes_without_invoking_provider(tmp_path: Path):
    job = make_job_bundle(tmp_path / "job")
    worker = LocalWorker("oracle-urgent", work_root=tmp_path / "worker")

    command = worker.prepare(job)

    assert command.profile == "oracle-urgent"
    assert command.workdir.is_dir()
    assert (command.workdir / "input.pgn").read_bytes() == (job / "input.pgn").read_bytes()
    assert "--workers" in command.command
    assert "2" in command.command
    assert "--hash-mb" in command.command
    assert "1536" in command.command
    assert "--platform-profile" not in command.command
    assert command.environment == {"CGM_HOME": str(command.workdir / "cgm-home")}
    assert command.invoked is False


def test_all_profile_commands_parse_with_the_current_cgm_analyze_cli(tmp_path: Path):
    parser = build_parser()

    for profile_name in ("kaggle", "deepnote", "molab-marimo", "codespaces", "oracle-urgent"):
        safe_name = profile_name.replace("/", "-")
        job = make_job_bundle(tmp_path / f"job-{safe_name}", job_id=f"job-{safe_name}")
        command = LocalWorker(profile_name, work_root=tmp_path / "workers").prepare(job)

        parser.parse_args(command.command[1:])
        assert "--platform-profile" not in command.command


def test_accepted_result_archive_does_not_write_canonical_registry(tmp_path: Path):
    canonical = tmp_path / "canonical.sqlite"
    with sqlite3.connect(canonical) as connection:
        connection.execute("CREATE TABLE marker (value TEXT NOT NULL)")
        connection.execute("INSERT INTO marker VALUES ('unchanged')")

    coordinator = make_coordinator(tmp_path)
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")
    coordinator.lease_next("worker-1", "codespaces")
    coordinator.export_job("job-a", tmp_path / "exported")
    coordinator.import_result(make_result_bundle(tmp_path / "result"))

    with sqlite3.connect(canonical) as connection:
        assert connection.execute("SELECT value FROM marker").fetchone() == ("unchanged",)
    assert not coordinator.canonical_registry_path



class _Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 16, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


def make_clocked_coordinator(tmp_path: Path, **kwargs) -> tuple[Coordinator, _Clock]:
    clock = _Clock()
    coordinator = Coordinator(
        tmp_path / "coordinator.sqlite",
        archive_root=tmp_path / "archive",
        default_lease_seconds=300,
        clock=clock,
        **kwargs,
    )
    return coordinator, clock


def _fail_once(coordinator: Coordinator, job_id: str = "job-a", **kwargs):
    lease = coordinator.lease_next("worker", "kaggle")
    assert lease is not None and lease.job_id == job_id
    coordinator.fail_attempt(job_id, "kernel timed out", retry=True, **kwargs)
    return lease


def test_failed_retry_waits_exponential_backoff(tmp_path: Path):
    coordinator, clock = make_clocked_coordinator(
        tmp_path, retry_backoff_seconds=600, retry_backoff_max_seconds=3600
    )
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")

    _fail_once(coordinator)
    assert coordinator.get_job("job-a").state is JobState.RETRY_PENDING
    clock.advance(seconds=599)
    assert coordinator.lease_next("worker", "kaggle") is None
    clock.advance(seconds=1)
    _fail_once(coordinator)

    # Second counted failure waits 3x the base delay.
    clock.advance(seconds=1799)
    assert coordinator.lease_next("worker", "kaggle") is None
    clock.advance(seconds=1)
    _fail_once(coordinator)

    # Third failure would wait 5400 s but is capped at the maximum.
    clock.advance(seconds=3600)
    assert coordinator.lease_next("worker", "kaggle") is not None


def test_job_in_backoff_does_not_starve_other_jobs(tmp_path: Path):
    coordinator, clock = make_clocked_coordinator(tmp_path)
    make_job_bundle(tmp_path / "old", "job-old")
    coordinator.register_job(tmp_path / "old", priority=500)
    clock.advance(seconds=1)
    make_job_bundle(tmp_path / "new", "job-new")
    coordinator.register_job(tmp_path / "new", priority=500)

    _fail_once(coordinator, "job-old")
    lease = coordinator.lease_next("worker", "kaggle")

    assert lease is not None and lease.job_id == "job-new"


def test_attempt_cap_quarantines_job_with_reason(tmp_path: Path):
    coordinator, clock = make_clocked_coordinator(tmp_path, max_attempts=3)
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")

    for _ in range(3):
        _fail_once(coordinator)
        clock.advance(hours=7)

    job = coordinator.get_job("job-a")
    assert job.state is JobState.FAILED
    assert job.failure_reason.startswith("quarantined after 3 failed attempts")
    assert "kernel timed out" in job.failure_reason
    assert coordinator.lease_next("worker", "kaggle") is None


def test_deferred_failure_does_not_count_toward_cap(tmp_path: Path):
    coordinator, clock = make_clocked_coordinator(tmp_path, max_attempts=1)
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")

    _fail_once(coordinator, count_attempt=False, delay_seconds=120)
    job = coordinator.get_job("job-a")
    assert job.state is JobState.RETRY_PENDING
    assert coordinator.lease_next("worker", "kaggle") is None
    clock.advance(seconds=120)
    _fail_once(coordinator)

    assert coordinator.get_job("job-a").state is JobState.FAILED


def test_exhausted_legacy_job_is_quarantined_before_lease(tmp_path: Path):
    coordinator, _ = make_clocked_coordinator(tmp_path, max_attempts=2)
    make_job_bundle(tmp_path / "bad", "job-bad")
    coordinator.register_job(tmp_path / "bad", priority=500)
    make_job_bundle(tmp_path / "good", "job-good")
    coordinator.register_job(tmp_path / "good", priority=100)
    # Simulate a pre-cap database: two failures and no backoff recorded.
    with sqlite3.connect(tmp_path / "coordinator.sqlite") as connection:
        for number in (1, 2):
            connection.execute(
                """
                INSERT INTO attempts (job_id, attempt_number, provider, worker, state,
                    lease_token, created_at)
                VALUES ('job-bad', ?, 'kaggle', 'w', 'FAILED', ?, 'x')
                """,
                (number, f"token-{number}"),
            )
        connection.execute("UPDATE jobs SET state = 'RETRY_PENDING' WHERE job_id = 'job-bad'")

    lease = coordinator.lease_next("worker", "kaggle")

    assert lease is not None and lease.job_id == "job-good"
    bad = coordinator.get_job("job-bad")
    assert bad.state is JobState.FAILED
    assert bad.failure_reason == "quarantined after 2 failed attempts (max_attempts=2)"


def test_manual_retry_resets_attempt_budget(tmp_path: Path):
    coordinator, clock = make_clocked_coordinator(tmp_path, max_attempts=1)
    make_job_bundle(tmp_path / "job")
    coordinator.register_job(tmp_path / "job")
    _fail_once(coordinator)
    assert coordinator.get_job("job-a").state is JobState.FAILED

    job = coordinator.retry_job("job-a")

    assert job.state is JobState.RETRY_PENDING
    assert job.next_eligible_at is None and job.failure_reason is None
    lease = coordinator.lease_next("worker", "kaggle")
    assert lease is not None and lease.attempt_number == 2


def test_legacy_coordinator_schema_is_migrated_in_place(tmp_path: Path):
    db_path = tmp_path / "coordinator.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY, job_json TEXT NOT NULL,
                manifest_json TEXT NOT NULL, input_sha256 TEXT NOT NULL,
                config_hash TEXT NOT NULL, identity_json TEXT NOT NULL,
                bundle_path TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL, registered_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE attempts (
                attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                attempt_number INTEGER NOT NULL, provider TEXT NOT NULL,
                worker TEXT NOT NULL, state TEXT NOT NULL,
                lease_token TEXT NOT NULL UNIQUE, leased_at TEXT,
                lease_expires_at TEXT, exported_at TEXT, started_at TEXT,
                result_received_at TEXT, verified_at TEXT, completed_at TEXT,
                finished_at TEXT, export_path TEXT, result_path TEXT,
                archive_path TEXT, failure_reason TEXT, created_at TEXT NOT NULL,
                UNIQUE(job_id, attempt_number)
            );
            """
        )

    Coordinator(db_path, archive_root=tmp_path / "archive")

    with sqlite3.connect(db_path) as connection:
        jobs = {row[1] for row in connection.execute("PRAGMA table_info(jobs)")}
        attempts = {row[1] for row in connection.execute("PRAGMA table_info(attempts)")}
    assert {"next_eligible_at", "failure_reason"} <= jobs
    assert "counts_toward_cap" in attempts

