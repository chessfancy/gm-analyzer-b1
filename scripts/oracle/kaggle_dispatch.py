#!/usr/bin/env python3
"""Lease one coordinator job, run it on Kaggle, and import the verified result."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import time

from chessgrandmaster.coordinator import Coordinator
from chessgrandmaster.coordinator.legality import InvalidJobPgnError, check_job_bundle_pgn

HOME = Path.home()
CGM = HOME / "data/cgm"
COORD_DB = CGM / "coordinator.sqlite"
ARCHIVE = CGM / "archive"
EXPORTS = CGM / "exports/kaggle"
IMPORTS = CGM / "imports/kaggle"
TRANSPORT = CGM / "transports/kaggle"
REPO = HOME / "projects/gm-analyzer-b1"
KAGGLE = HOME / ".local/bin/kaggle"

# Kaggle stops CPU sessions at 12 h; leave room to fetch the result.
DEFAULT_TIMEOUT_SECONDS = 37800
# A throttled or briefly missing remote call is retried later without
# counting as a failed attempt for the job.
DEFAULT_DEFER_SECONDS = 900
# How long kernel status may keep failing transiently before deferring.
STATUS_GRACE_SECONDS = 1800

_RATE_LIMITED = re.compile(r"\b429\b|too many requests", re.IGNORECASE)
_TRANSIENT = re.compile(
    r"\b(?:404|429|500|502|503|504)\b|too many requests|not found"
    r"|service unavailable|bad gateway|timed? ?out|connection (?:reset|aborted|error)",
    re.IGNORECASE,
)


class KaggleDeferred(RuntimeError):
    """Kaggle throttled or briefly lost the request; retry the job later."""


def _run(args, *, timeout: int = 300, check: bool = True):
    proc = subprocess.run(
        [str(value) for value in args],
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"command failed rc={proc.returncode}: {' '.join(map(str, args))}\n"
            f"stdout={proc.stdout[-4000:]}\nstderr={proc.stderr[-4000:]}"
        )
    return proc


def _username() -> str:
    proc = _run([KAGGLE, "config", "view"], timeout=30)
    match = re.search(r"^- username:\s*(\S+)\s*$", proc.stdout, flags=re.MULTILINE)
    if not match:
        raise RuntimeError("Kaggle username not found in CLI config")
    return match.group(1)


def _output(proc) -> str:
    return f"{proc.stdout or ''}\n{proc.stderr or ''}"


def _run_remote(args, *, timeout: int, transient: re.Pattern = _RATE_LIMITED):
    """Run a Kaggle call; raise KaggleDeferred when it failed transiently."""

    try:
        proc = _run(args, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise KaggleDeferred(f"kaggle call timed out: {' '.join(map(str, args[1:3]))}") from exc
    if proc.returncode != 0 and transient.search(_output(proc)):
        raise KaggleDeferred(
            f"kaggle {' '.join(map(str, args[1:3]))} deferred: {_output(proc).strip()[-500:]}"
        )
    if proc.returncode != 0:
        raise RuntimeError(
            f"command failed rc={proc.returncode}: {' '.join(map(str, args))}\n"
            f"stdout={proc.stdout[-4000:]}\nstderr={proc.stderr[-4000:]}"
        )
    return proc


def _status(kernel_ref: str) -> str:
    proc = _run_remote(
        [KAGGLE, "kernels", "status", kernel_ref], timeout=30, transient=_TRANSIENT
    )
    match = re.search(r"KernelWorkerStatus\.([A-Z_]+)", proc.stdout)
    if not match:
        raise RuntimeError(f"could not parse Kaggle status: {proc.stdout!r}")
    return match.group(1)


def _wait_for_kernel(kernel_ref: str, *, poll_seconds: int, timeout_seconds: int) -> str:
    """Poll until the kernel ends; transient status errors only slow polling."""

    deadline = time.monotonic() + timeout_seconds
    last_ok = time.monotonic()
    delay = poll_seconds
    while True:
        time.sleep(delay)
        try:
            status = _status(kernel_ref)
        except KaggleDeferred as exc:
            print("STATUS_DEFERRED", str(exc)[:300], flush=True)
            if time.monotonic() - last_ok >= STATUS_GRACE_SECONDS:
                raise
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Kaggle kernel {kernel_ref} timed out") from exc
            delay = min(delay * 2, 600)
            continue
        last_ok = time.monotonic()
        delay = poll_seconds
        print("STATUS", status, flush=True)
        # Check the status before the deadline so a kernel that finished in
        # the last poll interval is still imported.
        if status in {"COMPLETE", "ERROR", "CANCELLED"}:
            return status
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Kaggle kernel {kernel_ref} timed out")


def _kernel_script(repo_sha: str) -> str:
    return f'''from pathlib import Path
import os, shutil, subprocess

INPUT_ROOT = Path("/kaggle/input")
WORKING = Path("/kaggle/working")
REPO = WORKING / "gm-analyzer-b1"
VENV = WORKING / ".venv"
RESULT = WORKING / "result-bundle"
SHA = {repo_sha!r}

def run(cmd, cwd=None, env=None):
    print("+", " ".join(map(str, cmd)), flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True)

jobs = sorted(INPUT_ROOT.rglob("job.json"))
if len(jobs) != 1:
    raise RuntimeError(f"expected one job.json under {{INPUT_ROOT}}, got {{jobs}}")
bundle = jobs[0].parent
print("JOB_BUNDLE", bundle, flush=True)

for path in (REPO, VENV, RESULT):
    if path.exists():
        shutil.rmtree(path)
run(["git", "clone", "https://github.com/chessfancy/gm-analyzer-b1.git", str(REPO)])
run(["git", "checkout", SHA], cwd=REPO)

env = os.environ.copy()
env["CGM_VENV"] = str(VENV)
run(["bash", "scripts/setup_platform.sh"], cwd=REPO, env=env)
run([
    str(VENV / "bin" / "python"),
    str(REPO / "scripts/workers/run_job_bundle.py"),
    "--bundle", str(bundle),
    "--result", str(RESULT),
    "--provider", "kaggle",
], cwd=REPO, env={{**env, "PYTHONPATH": str(REPO / "src")}})

# Only the portable result bundle should remain in /kaggle/working.
shutil.rmtree(REPO)
shutil.rmtree(VENV)
print("RESULT_READY", RESULT, flush=True)
'''


def _fail_for_retry(coordinator: Coordinator, job_id: str, reason: str) -> None:
    try:
        coordinator.fail_attempt(job_id, reason[:4000], retry=True)
    except Exception:
        # The job may already be terminal (for example after a successful import).
        pass


def _cleanup_remote(dataset_ref: str, kernel_ref: str) -> None:
    """Delete the kernel (which also stops a running session) and dataset.

    Idempotent and best effort: a missing resource or a failing call must
    never mask the dispatch outcome.  The CLI has no separate cancel command.
    """

    for args in (
        [KAGGLE, "kernels", "delete", "-y", kernel_ref],
        [KAGGLE, "datasets", "delete", "-y", dataset_ref],
    ):
        try:
            proc = _run(args, timeout=60, check=False)
        except Exception as exc:  # noqa: BLE001 - cleanup must not raise
            print("CLEANUP_FAILED", " ".join(map(str, args[1:3])), repr(exc), flush=True)
            continue
        if proc.returncode != 0:
            print(
                "CLEANUP_SKIPPED",
                " ".join(map(str, args[1:3])),
                _output(proc).strip()[-300:],
                flush=True,
            )


def dispatch_one(
    *,
    poll_seconds: int = 30,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    keep_remote: bool = False,
    min_priority: int | None = None,
    defer_seconds: int = DEFAULT_DEFER_SECONDS,
) -> int:
    username = _username()
    repo_sha = _run(["git", "-C", REPO, "rev-parse", "HEAD"], timeout=30).stdout.strip()
    coordinator = Coordinator(COORD_DB, archive_root=ARCHIVE)
    lease = coordinator.lease_next(
        "kaggle-api",
        "kaggle",
        lease_seconds=timeout_seconds + 1800,
        min_priority=min_priority,
    )
    if lease is None:
        print(json.dumps({"ok": True, "message": "no pending job"}))
        return 0

    token = hashlib.sha256(
        f"{lease.job_id}:{lease.attempt_number}".encode()
    ).hexdigest()[:12]
    dataset_slug = f"cgm-job-{token}"
    kernel_slug = f"cgm-worker-{token}"
    dataset_ref = f"{username}/{dataset_slug}"
    kernel_ref = f"{username}/{kernel_slug}"
    export_dir = EXPORTS / token
    dataset_dir = TRANSPORT / f"dataset-{token}"
    kernel_dir = TRANSPORT / f"kernel-{token}"
    output_dir = IMPORTS / token
    remote_created = False
    imported = False

    try:
        if export_dir.exists():
            shutil.rmtree(export_dir)
        coordinator.export_job(lease.job_id, export_dir)

        try:
            legality = check_job_bundle_pgn(export_dir)
        except InvalidJobPgnError as exc:
            # Never dispatch a job that cannot be replayed; retrying cannot fix it.
            coordinator.fail_attempt(
                lease.job_id, f"invalid job PGN: {exc}"[:4000], retry=False
            )
            print(
                json.dumps(
                    {
                        "ok": False,
                        "provider": "kaggle",
                        "job_id": lease.job_id,
                        "error": f"invalid job PGN: {exc}",
                    },
                    sort_keys=True,
                )
            )
            return 1
        if legality.get("skipped_empty_games"):
            print(
                json.dumps(
                    {
                        "warning": "skipped games without moves",
                        "provider": "kaggle",
                        "job_id": lease.job_id,
                        "skipped_empty_games": legality["skipped_empty_games"],
                        "analyzed_games": legality["analyzed_games"],
                    },
                    sort_keys=True,
                ),
                flush=True,
            )

        for path in (dataset_dir, kernel_dir):
            if path.exists():
                shutil.rmtree(path)
            path.mkdir(parents=True)

        for source in sorted(export_dir.iterdir()):
            if source.is_file():
                shutil.copy2(source, dataset_dir / source.name)
        (dataset_dir / "dataset-metadata.json").write_text(
            json.dumps(
                {
                    "title": dataset_slug,
                    "id": dataset_ref,
                    "licenses": [{"name": "CC0-1.0"}],
                },
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        remote_created = True
        _run_remote(
            [KAGGLE, "datasets", "create", "-p", dataset_dir, "-q", "-r", "zip"],
            timeout=180,
        )

        ready_deadline = time.monotonic() + 180
        while True:
            probe = _run(
                [KAGGLE, "datasets", "files", dataset_ref],
                timeout=30,
                check=False,
            )
            if probe.returncode == 0 and "job.json" in probe.stdout:
                break
            if time.monotonic() >= ready_deadline:
                raise KaggleDeferred("Kaggle dataset did not become ready")
            time.sleep(5)

        (kernel_dir / "worker.py").write_text(
            _kernel_script(repo_sha),
            encoding="utf-8",
        )
        (kernel_dir / "kernel-metadata.json").write_text(
            json.dumps(
                {
                    "id": kernel_ref,
                    "title": kernel_slug,
                    "code_file": "worker.py",
                    "language": "python",
                    "kernel_type": "script",
                    "is_private": True,
                    "enable_gpu": False,
                    "enable_internet": True,
                    "dataset_sources": [dataset_ref],
                    "competition_sources": [],
                    "kernel_sources": [],
                },
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )

        _run_remote(
            [KAGGLE, "kernels", "push", "-p", kernel_dir],
            timeout=180,
            transient=_TRANSIENT,
        )
        coordinator.mark_running(lease.job_id)

        status = _wait_for_kernel(
            kernel_ref,
            poll_seconds=poll_seconds,
            timeout_seconds=timeout_seconds,
        )

        if status != "COMPLETE":
            logs = _run(
                [KAGGLE, "kernels", "logs", kernel_ref],
                timeout=60,
                check=False,
            )
            raise RuntimeError(
                f"Kaggle kernel ended {status}: "
                f"{(logs.stdout + logs.stderr)[-2000:]}"
            )

        if output_dir.exists():
            shutil.rmtree(output_dir)
        output_dir.mkdir(parents=True)
        _run(
            [
                KAGGLE,
                "kernels",
                "output",
                kernel_ref,
                "-p",
                output_dir,
                "--force",
                "--file-pattern",
                "^result-bundle/.*",
            ],
            timeout=300,
        )
        candidates = list(output_dir.rglob("job-result.json"))
        if len(candidates) != 1:
            raise RuntimeError(
                f"expected one Kaggle job-result.json, got {candidates}"
            )
        receipt = coordinator.import_result(candidates[0].parent)
        imported = True
    except KaggleDeferred as exc:
        # Throttling (429) or a transient 404 is Kaggle's problem, not the
        # job's: release the lease without counting an attempt.
        try:
            coordinator.fail_attempt(
                lease.job_id,
                f"Kaggle deferred: {exc}"[:4000],
                retry=True,
                count_attempt=False,
                delay_seconds=defer_seconds,
            )
        except Exception:
            pass
        print(
            json.dumps(
                {
                    "ok": False,
                    "deferred": True,
                    "provider": "kaggle",
                    "job_id": lease.job_id,
                    "error": str(exc)[:500],
                },
                sort_keys=True,
            )
        )
        return 0
    except Exception as exc:
        _fail_for_retry(coordinator, lease.job_id, f"Kaggle dispatch: {exc}")
        raise
    finally:
        shutil.rmtree(dataset_dir, ignore_errors=True)
        shutil.rmtree(kernel_dir, ignore_errors=True)
        # A failed or timed-out kernel would otherwise keep running on Kaggle
        # and hold a session; delete it (and the dataset) on every exit path.
        if remote_created and not (imported and keep_remote):
            _cleanup_remote(dataset_ref, kernel_ref)
        if imported:
            # The coordinator archived its own verified copy of the result.
            shutil.rmtree(output_dir, ignore_errors=True)

    print(
        json.dumps(
            {
                "ok": True,
                "provider": "kaggle",
                "job_id": receipt.job_id,
                "attempt": receipt.attempt_number,
                "state": receipt.state.value,
                "dataset": dataset_ref,
                "kernel": kernel_ref,
            },
            sort_keys=True,
        )
    )
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--poll-seconds", type=int, default=30)
    parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--min-priority", type=int, default=None)
    parser.add_argument(
        "--defer-seconds",
        type=int,
        default=DEFAULT_DEFER_SECONDS,
        help="delay before retrying a job after a Kaggle 429 or transient 404",
    )
    parser.add_argument(
        "--keep-remote",
        action="store_true",
        help="keep Kaggle dataset/kernel after a successful import",
    )
    args = parser.parse_args(argv)
    return dispatch_one(
        poll_seconds=args.poll_seconds,
        timeout_seconds=args.timeout_seconds,
        keep_remote=args.keep_remote,
        min_priority=args.min_priority,
        defer_seconds=args.defer_seconds,
    )


if __name__ == "__main__":
    raise SystemExit(main())
