from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from chessgrandmaster.coordinator import Coordinator, JobState, write_checksums


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "oracle" / "kaggle_dispatch.py"

_spec = importlib.util.spec_from_file_location("cgm_kaggle_dispatch", SCRIPT)
assert _spec is not None and _spec.loader is not None
kaggle_dispatch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kaggle_dispatch)

VALID_PGN = b'[Event "fixture"]\n\n1. e4 e5 *\n'


def make_job_bundle(root: Path, input_bytes: bytes = VALID_PGN, *, plies: int = 2) -> Path:
    root.mkdir(parents=True)
    (root / "input.pgn").write_bytes(input_bytes)
    job = {
        "schema_version": "cgm-job-1",
        "job_id": "job-a",
        "tournament_id": "tournament-a",
        "tournament_revision": 1,
        "shard_index": 0,
        "input": {
            "key": "tournaments/tournament-a/revisions/0001/shards/0000/input.pgn",
            "sha256": hashlib.sha256(input_bytes).hexdigest(),
            "games": 1,
            "plies": plies,
            "canonical_game_fingerprints": ["fingerprint-a"],
        },
        "analysis": {"pipeline_version": 3, "engine": "stockfish19", "depth": 19},
        "config_hash": "cfg-a",
    }
    manifest = {
        "schema_version": "cgm-tournament-1",
        "tournament_id": "tournament-a",
        "revision": 1,
        "shards": [{"job_id": "job-a", "shard_index": 0}],
    }
    (root / "job.json").write_text(json.dumps(job, sort_keys=True), encoding="utf-8")
    (root / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    write_checksums(root)
    return root


class FakeKaggle:
    """Scripted stand-in for the kaggle CLI and git calls of the dispatcher."""

    def __init__(self, *, push=(0, "Kernel version 1 successfully pushed"), statuses=()):
        self.calls: list[list[str]] = []
        self.push = push
        self.statuses = list(statuses)

    def __call__(self, args, *, timeout=300, check=True):
        args = [str(value) for value in args]
        self.calls.append(args)
        rc, out = 0, ""
        if args[:2] == ["git", "-C"]:
            out = "a" * 40 + "\n"
        elif args[1:3] == ["config", "view"]:
            out = "- username: tester\n"
        elif args[1:3] == ["datasets", "files"]:
            out = "job.json\n"
        elif args[1:3] == ["kernels", "push"]:
            rc, out = self.push
        elif args[1:3] == ["kernels", "status"]:
            rc, out = self.statuses.pop(0) if self.statuses else (0, 'has status "KernelWorkerStatus.RUNNING"')
        elif args[1:3] == ["kernels", "logs"]:
            out = "log tail"
        proc = subprocess.CompletedProcess(args, rc, stdout=out, stderr="")
        if check and rc != 0:
            raise RuntimeError(f"command failed rc={rc}: {' '.join(args)}")
        return proc

    def deleted(self):
        return [call[1:3] for call in self.calls if len(call) > 3 and call[2] == "delete"]

    def ran(self, *command):
        return any(call[1:1 + len(command)] == list(command) for call in self.calls)


@pytest.fixture
def dispatcher(tmp_path, monkeypatch):
    data = tmp_path / "cgm"
    monkeypatch.setattr(kaggle_dispatch, "COORD_DB", data / "coordinator.sqlite")
    monkeypatch.setattr(kaggle_dispatch, "ARCHIVE", data / "archive")
    monkeypatch.setattr(kaggle_dispatch, "EXPORTS", data / "exports/kaggle")
    monkeypatch.setattr(kaggle_dispatch, "IMPORTS", data / "imports/kaggle")
    monkeypatch.setattr(kaggle_dispatch, "TRANSPORT", data / "transports/kaggle")
    monkeypatch.setattr(kaggle_dispatch.time, "sleep", lambda seconds: None)

    def setup(fake: FakeKaggle, input_bytes: bytes = VALID_PGN, **bundle_kwargs):
        monkeypatch.setattr(kaggle_dispatch, "_run", fake)
        coordinator = Coordinator(data / "coordinator.sqlite", archive_root=data / "archive")
        coordinator.register_job(
            make_job_bundle(tmp_path / "bundle", input_bytes, **bundle_kwargs)
        )
        return coordinator

    return setup


def _attempt_counts(coordinator: Coordinator) -> list[int]:
    with sqlite3.connect(coordinator.db_path) as connection:
        return [row[0] for row in connection.execute("SELECT counts_toward_cap FROM attempts")]


def test_push_rate_limit_defers_without_counting_an_attempt(dispatcher):
    fake = FakeKaggle(push=(1, "429 Client Error: Too Many Requests for url"))
    coordinator = dispatcher(fake)

    assert kaggle_dispatch.dispatch_one(defer_seconds=900) == 0

    job = coordinator.get_job("job-a")
    assert job.state is JobState.RETRY_PENDING
    assert job.next_eligible_at is not None
    assert _attempt_counts(coordinator) == [0]
    assert coordinator.lease_next("worker", "kaggle") is None
    # The dataset that was already uploaded is removed again.
    assert ["kernels", "delete"] in fake.deleted() and ["datasets", "delete"] in fake.deleted()


def test_status_polling_tolerates_429_and_transient_404(monkeypatch):
    fake = FakeKaggle(statuses=[
        (1, "404 Client Error: Not Found"),
        (1, "429 Client Error: Too Many Requests"),
        (0, 'has status "KernelWorkerStatus.RUNNING"'),
        (0, 'has status "KernelWorkerStatus.COMPLETE"'),
    ])
    monkeypatch.setattr(kaggle_dispatch, "_run", fake)
    monkeypatch.setattr(kaggle_dispatch.time, "sleep", lambda seconds: None)

    status = kaggle_dispatch._wait_for_kernel("tester/k", poll_seconds=1, timeout_seconds=3600)

    assert status == "COMPLETE"


def test_status_hard_error_is_not_treated_as_transient(monkeypatch):
    fake = FakeKaggle(statuses=[(1, "403 Forbidden: permission denied")])
    monkeypatch.setattr(kaggle_dispatch, "_run", fake)

    with pytest.raises(RuntimeError) as excinfo:
        kaggle_dispatch._status("tester/k")

    assert not isinstance(excinfo.value, kaggle_dispatch.KaggleDeferred)


def test_timeout_counts_attempt_and_deletes_remote_kernel(dispatcher):
    fake = FakeKaggle()
    coordinator = dispatcher(fake)

    with pytest.raises(TimeoutError):
        kaggle_dispatch.dispatch_one(poll_seconds=0, timeout_seconds=0)

    job = coordinator.get_job("job-a")
    assert job.state is JobState.RETRY_PENDING
    assert _attempt_counts(coordinator) == [1]
    assert ["kernels", "delete"] in fake.deleted()
    assert ["datasets", "delete"] in fake.deleted()


def test_cleanup_failures_do_not_mask_the_dispatch_error(dispatcher):
    fake = FakeKaggle()

    def flaky(args, *, timeout=300, check=True):
        if len(args) > 3 and str(args[2]) == "delete":
            raise subprocess.TimeoutExpired(args, timeout)
        return fake(args, timeout=timeout, check=check)

    dispatcher(fake)
    kaggle_dispatch._run = flaky  # restored by the fixture's monkeypatch

    with pytest.raises(TimeoutError):
        kaggle_dispatch.dispatch_one(poll_seconds=0, timeout_seconds=0)


def test_illegal_pgn_fails_job_before_any_upload(dispatcher):
    bad = b'[Event "fixture"]\n\n1. e4 e5 2. Ke3 *\n'
    fake = FakeKaggle()
    coordinator = dispatcher(fake, bad, plies=3)

    assert kaggle_dispatch.dispatch_one() == 1

    job = coordinator.get_job("job-a")
    assert job.state is JobState.FAILED
    assert job.failure_reason.startswith("invalid job PGN: game 1")
    assert not fake.ran("datasets", "create")
    assert not fake.ran("kernels", "push")
