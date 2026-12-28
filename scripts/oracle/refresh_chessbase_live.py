#!/usr/bin/env python3
"""Discover ChessBase Live (live.chessbase.com) tournaments and feed finished
games into B1 as a supplemental live source next to Lichess Broadcast.

Flow (mirrors refresh_lichess_live.py):

1. Read https://live.chessbase.com/en/ and collect every tournament listed
   there (Replay/Watch links).
2. Open each tournament's public replay page and read the embedded
   ``data-url`` liveserver PGN URL, normalised to the cumulative
   ``/pgn/<slug>/all/0/.pgn`` file.
3. Download that cumulative PGN (it grows as rounds finish) and keep only
   finished games that contain moves (``Result`` 1-0 / 0-1 / 1/2-1/2).
4. Change tracking: the SHA256 of the raw download, the SHA256 of the
   finished-games subset, the game counts and the ETag are stored per
   tournament in a JSON state file.  An unchanged raw SHA256 (or unchanged
   finished subset) skips the tournament.
5. Cross-source dedupe: every finished game's B1 fingerprint
   (``game_fingerprint_v1``: variant + initial position + mainline moves) is
   compared with the fingerprints already registered in B1's coordinator
   queue (all jobs, any state, any source: Lichess, Chess-Results, earlier
   ChessBase runs) and with fingerprints this script already submitted.
   Only games that are new to B1 are kept.
6. The new games are written to a delta PGN and ingested through the normal
   B1 pipeline: AcquisitionService with ChessBaseLiveAdapter (registry
   identity + canonical revision) -> cgm-package -> coordinator
   register_job at --priority (default 650).

Why a delta PGN: canonicalization builds a revision from the downloaded
file, and cgm-package packages every game of that revision.  Acquiring the
full cumulative file again would therefore re-package every earlier round
and every game Lichess already queued.  Acquiring only the new games makes
each new revision contain just those games.

--dry-run performs discovery, downloads and the dedupe comparison read-only
and prints a JSON summary; it never writes the registry, coordinator, state
file or reports.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import html as html_lib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import sqlite3
import subprocess
import tempfile
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from chessgrandmaster.b2.identity import identify_game
from chessgrandmaster.b2.sources.chessbase_live import (
    PROVIDER,
    ChessBaseLiveAdapter,
    all_pgn_url,
    extract_pgn_url,
    extract_title,
    parse_chessbase_reference,
    split_finished_games,
)


SCRIPT_DIR = Path(__file__).resolve().parent
REPO = SCRIPT_DIR.parents[1]
CGM = Path(os.environ.get("CGM_DATA_ROOT", "/home/ubuntu/data/cgm"))
CORPUS = CGM / "corpus-2026"
REGISTRY = CORPUS / "registry.sqlite"
PACKAGES = CGM / "packages"
PACKAGE_WORK = CGM / ".packages.cgm-package-work"
COORDINATOR_DB = CGM / "coordinator.sqlite"
ARCHIVE = CGM / "archive"
REPORTS = CGM / "reports"
DEFAULT_STATE = CGM / "state/chessbase-live-state.json"

INDEX_URL = "https://live.chessbase.com/en/"
USER_AGENT = "ChessGrandmaster acquisition/1.0"

TARGET_PLIES = 1800
DEFAULT_PRIORITY = 650  # below Lichess tier 4 (700) / tier 5 (800), above backfill (500)
DEFAULT_DELAY_SEC = 1.0
MAX_RETRIES = 3

_LINK_RE = re.compile(
    r"""href\s*=\s*["']([^"']*(?:Replay|Watch)\?id=[^"']+)["']""", re.IGNORECASE
)
_TITLE_LINK_RE = re.compile(
    r"""<a[^>]*href\s*=\s*["'][^"']*(?:Replay|Watch)\?id=([^"'&]+)[^"']*["'][^>]*class\s*=\s*["'][^"']*cbTournTitleFont""",
    re.IGNORECASE,
)


class ChessBaseError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# HTTP with polite pacing
# --------------------------------------------------------------------------


class ChessBaseClient:
    def __init__(
        self,
        *,
        delay_sec: float = DEFAULT_DELAY_SEC,
        timeout: float = 60.0,
        opener: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.delay_sec = max(0.0, float(delay_sec))
        self.timeout = timeout
        self._opener = opener or urllib.request.urlopen
        self._sleep = sleep
        self._clock = clock
        self._last: float | None = None
        self.requests = 0

    def _pace(self) -> None:
        if self._last is not None and self.delay_sec > 0:
            wait = self.delay_sec - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()

    def get(self, url: str) -> tuple[bytes, dict[str, str]]:
        host = (urllib.parse.urlparse(url).hostname or "").casefold()
        if host not in {"live.chessbase.com", "liveserver.chessbase.com"}:
            raise ChessBaseError(f"refusing non-ChessBase URL: {url}")
        last_error: Exception | None = None
        for attempt in range(1, MAX_RETRIES + 1):
            self._pace()
            self.requests += 1
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            try:
                with self._opener(req, timeout=self.timeout) as response:
                    headers = {
                        str(k).casefold(): str(v)
                        for k, v in dict(getattr(response, "headers", {}) or {}).items()
                    }
                    return response.read(), headers
            except urllib.error.HTTPError as exc:
                last_error = ChessBaseError(f"HTTP {exc.code} for {url}")
                if exc.code == 404 or (exc.code < 500 and exc.code != 429):
                    break
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = ChessBaseError(f"request failed for {url}: {exc}")
            if attempt < MAX_RETRIES:
                self._sleep(3.0 * attempt)
        assert last_error is not None
        raise last_error

    def get_text(self, url: str) -> str:
        body, _headers = self.get(url)
        return body.decode("utf-8", "replace")


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------


def parse_index(page_html: str) -> list[dict]:
    """Return tournaments listed on the ChessBase Live index page."""
    titles: dict[str, str] = {}
    for match in re.finditer(
        r"""<a[^>]*class\s*=\s*["'][^"']*cbTournTitleFont[^"']*["'][^>]*>([^<]*)</a>""",
        page_html,
        re.IGNORECASE,
    ):
        href = re.search(r"""id=([^&"']+)""", match.group(0))
        if href:
            titles.setdefault(href.group(1).casefold(), html_lib.unescape(match.group(1)).strip())
    tournaments: list[dict] = []
    seen: set[str] = set()
    for href in _LINK_RE.findall(page_html):
        url = urllib.parse.urljoin(INDEX_URL, html_lib.unescape(href))
        ref = parse_chessbase_reference(url)
        if ref is None or ref.slug in seen:
            continue
        seen.add(ref.slug)
        tournaments.append(
            {
                "slug": ref.slug,
                "index_title": titles.get(ref.slug),
                "replay_url": f"https://live.chessbase.com/en/Replay?id={ref.slug}",
            }
        )
    return tournaments


def cumulative_pgn_url(embedded: str | None, slug: str) -> str:
    """Normalise an embedded liveserver URL to the cumulative all-rounds file."""
    if embedded:
        ref = parse_chessbase_reference(embedded)
        if ref is not None and ref.kind == "pgn" and ref.slug == slug:
            if ref.round == "all":
                return embedded
            return all_pgn_url(slug)
    return all_pgn_url(slug)


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


def load_state(path: Path) -> dict:
    state: dict = {"version": 1, "tournaments": {}}
    if not path.exists():
        return state
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return state
    if isinstance(value, dict) and isinstance(value.get("tournaments"), dict):
        state["tournaments"] = value["tournaments"]
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)


# --------------------------------------------------------------------------
# Fingerprints already known to B1
# --------------------------------------------------------------------------


def _collect_fingerprints(value: Any, out: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"canonical_game_fingerprints", "fingerprints"} and isinstance(item, list):
                out.update(str(fp) for fp in item)
            else:
                _collect_fingerprints(item, out)
    elif isinstance(value, list):
        for item in value:
            _collect_fingerprints(item, out)


def coordinator_fingerprints(db_path: Path) -> set[str]:
    """Fingerprints of every game in every registered coordinator job (read-only)."""
    found: set[str] = set()
    if not db_path.exists():
        return found
    uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        for (job_json,) in connection.execute("SELECT job_json FROM jobs"):
            try:
                _collect_fingerprints(json.loads(job_json), found)
            except (TypeError, json.JSONDecodeError):
                continue
    finally:
        connection.close()
    return found


def state_fingerprints(state: dict) -> set[str]:
    found: set[str] = set()
    for meta in state.get("tournaments", {}).values():
        if isinstance(meta, dict):
            found.update(str(fp) for fp in meta.get("submitted_fingerprints") or [])
    return found


def game_fingerprints(games: list) -> list[tuple[str, Any]]:
    rows = []
    seen: set[str] = set()
    for game in games:
        try:
            fp = identify_game(game).fingerprint
        except (KeyError, TypeError, ValueError):
            continue
        if fp in seen:
            continue
        seen.add(fp)
        rows.append((fp, game))
    return rows


def export_games(games: list) -> bytes:
    import chess.pgn

    texts = [
        game.accept(
            chess.pgn.StringExporter(
                headers=True, variations=False, comments=False, columns=None
            )
        ).strip()
        for game in games
    ]
    return (("\n\n".join(texts) + "\n") if texts else "").encode("utf-8")


# --------------------------------------------------------------------------
# B1 pipeline
# --------------------------------------------------------------------------


def _tool(name: str) -> list[str]:
    """Return the command prefix for a B1 CLI, falling back to python -m."""
    candidate = REPO / ".venv" / "bin" / name
    if candidate.exists():
        return [str(candidate)]
    found = shutil.which(name)
    if found:
        return [found]
    module = {"cgm-package": "chessgrandmaster.b2.cli_package"}[name]
    return [sys.executable, "-m", module]


def run_json(command: list[str], *, timeout: int = 240, attempts: int = 3) -> dict:
    last_error: Exception | None = None
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src") + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    for attempt in range(1, attempts + 1):
        proc = subprocess.run(
            command, cwd=REPO, env=env, text=True, capture_output=True,
            timeout=timeout, check=False,
        )
        if proc.returncode == 0:
            try:
                return json.loads(proc.stdout)
            except json.JSONDecodeError:
                last_error = RuntimeError(
                    f"command returned non-JSON output: {proc.stdout[-4000:]}"
                )
        else:
            last_error = RuntimeError(
                f"command failed rc={proc.returncode}: {' '.join(command)}\n"
                f"stdout={proc.stdout[-4000:]}\nstderr={proc.stderr[-4000:]}"
            )
        if attempt < attempts:
            time.sleep(2 * attempt)
    assert last_error is not None
    raise last_error


class _PreparedPgnAdapter:
    """ChessBaseLiveAdapter whose download is an already prepared delta PGN."""

    def __init__(self, base: ChessBaseLiveAdapter, pgn_bytes: bytes) -> None:
        self.base = base
        self.pgn_bytes = pgn_bytes

    def discover(self, query: str):
        return self.base.discover(query)

    def describe(self, ref):
        descriptor = self.base.describe(ref)
        return descriptor

    def download_pgn(self, ref, destination: Path) -> Path:
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.pgn_bytes)
        self.last_download_status = 200
        self.last_download_filename = f"{ref.external_id.replace('/', '_')}.delta.pgn"
        self.last_download_content_type = "application/x-chess-pgn"
        return destination


def acquire_delta(source_url: str, delta_pgn: bytes, *, registry_path: Path, root: Path) -> dict:
    """Register a prepared delta PGN through the normal acquisition service."""
    from chessgrandmaster.b2.acquisition import AcquisitionService
    from chessgrandmaster.b2.registry import Registry
    from chessgrandmaster.b2.storage import LocalObjectStore

    registry = Registry(registry_path)
    store = LocalObjectStore(root / "objects")
    adapter = _PreparedPgnAdapter(ChessBaseLiveAdapter(), delta_pgn)
    service = AcquisitionService(
        registry=registry,
        store=store,
        workspace=root / "workspace",
        adapters={PROVIDER: adapter},
    )
    result = service.acquire(source_url)
    with sqlite3.connect(registry_path) as connection:
        slug = connection.execute(
            "SELECT slug FROM tournaments WHERE id = ?", (result.tournament_id,)
        ).fetchone()[0]
    return {
        "registry_tournament_id": int(result.tournament_id),
        "tournament_id": str(slug),
        "revision": int(result.revision_number),
        "games": int(result.canonical_game_count),
        "plies": int(result.canonical_ply_count),
    }


def coordinator_has_revision(db_path: Path, tournament_id: str, revision: int) -> bool:
    if not db_path.exists():
        return False
    with sqlite3.connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT 1 FROM jobs
            WHERE json_extract(job_json, '$.tournament_id') = ?
              AND CAST(json_extract(job_json, '$.tournament_revision') AS INTEGER) = ?
            LIMIT 1
            """,
            (tournament_id, revision),
        ).fetchone()
    return row is not None


def register_revision(package: dict, *, priority: int, coordinator_db: Path) -> list[str]:
    from chessgrandmaster.coordinator import Coordinator

    tournament_id = str(package["tournament_id"])
    revision = int(package["revision"])
    shard_root = PACKAGE_WORK / tournament_id / f"{revision:04d}" / "shards"
    if not shard_root.is_dir():
        raise RuntimeError(f"missing package shard directory: {shard_root}")
    coordinator = Coordinator(coordinator_db, archive_root=ARCHIVE)
    registered: list[str] = []
    for bundle in sorted(path for path in shard_root.iterdir() if path.is_dir()):
        if not (bundle / "job.json").is_file():
            continue
        handle = coordinator.register_job(bundle, priority=priority)
        registered.append(handle.job_id)
    if not registered:
        raise RuntimeError(f"no job bundles under {shard_root}")
    return registered


def ingest_delta(source_url: str, delta_pgn: bytes, *, priority: int) -> dict:
    acquired = acquire_delta(source_url, delta_pgn, registry_path=REGISTRY, root=CORPUS)
    if acquired["plies"] <= 0:
        raise RuntimeError(f"delta PGN has no moves: {source_url}")
    if coordinator_has_revision(COORDINATOR_DB, acquired["tournament_id"], acquired["revision"]):
        registered: list[str] = []
        status = "already_registered"
    else:
        packaged = run_json(
            [
                *_tool("cgm-package"),
                str(acquired["registry_tournament_id"]),
                "--registry",
                str(REGISTRY),
                "--root",
                str(PACKAGES),
                "--target-plies",
                str(TARGET_PLIES),
            ]
        )
        registered = register_revision(
            packaged, priority=priority, coordinator_db=COORDINATOR_DB
        )
        status = "registered"
    return {"status": status, **acquired, "registered_jobs": registered}


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="discover, download and compare read-only; print JSON summary, write nothing",
    )
    parser.add_argument("--priority", type=int, default=DEFAULT_PRIORITY,
                        help=f"coordinator priority for new jobs (default {DEFAULT_PRIORITY})")
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE,
                        help=f"JSON change-tracking state (default {DEFAULT_STATE})")
    parser.add_argument("--max-tournaments-per-run", type=int, default=0,
                        help="cap on tournaments ingested per run (0 = unlimited)")
    parser.add_argument("--request-delay", type=float, default=DEFAULT_DELAY_SEC,
                        help=f"minimum seconds between ChessBase requests (default {DEFAULT_DELAY_SEC})")
    parser.add_argument("--coordinator-db", type=Path, default=COORDINATOR_DB,
                        help="coordinator DB read for cross-source dedupe")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    client: ChessBaseClient | None = None,
    ingest: Callable[..., dict] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    now = datetime.now(timezone.utc)
    if client is None:
        client = ChessBaseClient(delay_sec=args.request_delay)
    if ingest is None:
        ingest = ingest_delta

    state = load_state(args.state_file)
    tournaments_state: dict = state.setdefault("tournaments", {})
    errors: list[dict] = []

    try:
        listed = parse_index(client.get_text(INDEX_URL))
    except ChessBaseError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1

    coordinator_known = coordinator_fingerprints(args.coordinator_db)
    known = coordinator_known | state_fingerprints(state)
    known_at_start = len(known)

    rows: list[dict] = []
    candidates: list[dict] = []
    for item in listed:
        row: dict[str, Any] = dict(item)
        slug = item["slug"]
        try:
            page = client.get_text(item["replay_url"])
            embedded = extract_pgn_url(page)
            row["title"] = extract_title(page) or item.get("index_title")
            row["embedded_pgn_url"] = embedded
            pgn_url = cumulative_pgn_url(embedded, slug)
            row["pgn_url"] = pgn_url
            raw, headers = client.get(pgn_url)
        except ChessBaseError as exc:
            row["status"] = "error"
            row["error"] = str(exc)
            errors.append({"slug": slug, "error": str(exc)})
            rows.append(row)
            continue
        raw_sha = hashlib.sha256(raw).hexdigest()
        filtered = split_finished_games(raw)
        finished_bytes = export_games(filtered.games)
        finished_sha = hashlib.sha256(finished_bytes).hexdigest()
        previous = tournaments_state.get(slug) or {}
        row.update(
            {
                "etag": headers.get("etag"),
                "last_modified": headers.get("last-modified"),
                "raw_sha256": raw_sha,
                "finished_sha256": finished_sha,
                "source_games": filtered.source_games,
                "finished_games": filtered.finished_games,
                "unfinished_games": filtered.unfinished_games,
                "empty_games": filtered.empty_games,
                "invalid_games": filtered.invalid_games,
            }
        )
        if previous.get("raw_sha256") == raw_sha:
            row["status"] = "unchanged_raw"
            rows.append(row)
            continue
        if previous.get("finished_sha256") == finished_sha:
            row["status"] = "unchanged_finished_games"
            row["_state_update"] = True
            rows.append(row)
            continue
        fps = game_fingerprints(filtered.games)
        new_games = [(fp, game) for fp, game in fps if fp not in known]
        row["unique_finished_games"] = len(fps)
        row["already_in_b1"] = len(fps) - len(new_games)
        row["new_games"] = len(new_games)
        if not new_games:
            row["status"] = "no_new_games"
            row["_state_update"] = True
            rows.append(row)
            continue
        row["status"] = "pending"
        row["_delta"] = export_games([game for _fp, game in new_games])
        row["_fps"] = [fp for fp, _game in new_games]
        # Games selected in this run must not be selected again for another
        # ChessBase tournament listed on the same index page.
        known.update(fp for fp, _game in new_games)
        candidates.append(row)
        rows.append(row)

    cap = max(0, int(args.max_tournaments_per_run))
    selected = candidates if cap == 0 else candidates[:cap]
    deferred = candidates[len(selected):]
    for row in deferred:
        row["status"] = "deferred_by_cap"

    ingest_errors: list[dict] = []
    if not args.dry_run:
        for row in selected:
            try:
                outcome = ingest(row["replay_url"], row["_delta"], priority=args.priority)
            except Exception as exc:  # keep going with other tournaments
                row["status"] = "ingest_error"
                row["error"] = str(exc)
                ingest_errors.append({"slug": row["slug"], "error": str(exc)})
                continue
            row["status"] = outcome.get("status", "registered")
            row["ingest"] = outcome
            meta = tournaments_state.setdefault(row["slug"], {})
            submitted = set(meta.get("submitted_fingerprints") or [])
            submitted.update(row["_fps"])
            meta["submitted_fingerprints"] = sorted(submitted)
            row["_state_update"] = True
        stamp = now.isoformat()
        for row in rows:
            if row.get("_state_update"):
                meta = tournaments_state.setdefault(row["slug"], {})
                for key in (
                    "pgn_url", "etag", "last_modified", "raw_sha256",
                    "finished_sha256", "source_games", "finished_games",
                ):
                    meta[key] = row.get(key)
                meta["title"] = row.get("title")
                meta["checked_at"] = stamp
        save_state(args.state_file, state)

    for row in rows:
        row.pop("_delta", None)
        row.pop("_fps", None)
        row.pop("_state_update", None)

    summary = {
        "ok": not errors and not ingest_errors,
        "dry_run": bool(args.dry_run),
        "run_at_utc": now.isoformat(),
        "priority": args.priority,
        "tournaments_listed": len(listed),
        "pgn_urls_resolved": sum(1 for row in rows if row.get("pgn_url")),
        "known_fingerprints_before": known_at_start,
        "coordinator_db": str(args.coordinator_db),
        "coordinator_db_found": args.coordinator_db.exists(),
        "coordinator_fingerprints": len(coordinator_known),
        "tournaments_with_new_games": len(candidates),
        "selected_for_ingest": len(selected),
        "deferred_by_cap": len(deferred),
        "new_games_total": sum(int(row.get("new_games") or 0) for row in selected),
        "errors": errors,
        "ingest_errors": ingest_errors,
        "http_requests": client.requests,
        "tournaments": rows,
    }
    if not args.dry_run:
        REPORTS.mkdir(parents=True, exist_ok=True)
        path = REPORTS / f"chessbase-live-{now.strftime('%Y%m%dT%H%M%SZ')}.json"
        path.write_text(
            json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        summary_out = {k: summary[k] for k in (
            "ok", "tournaments_listed", "tournaments_with_new_games",
            "selected_for_ingest", "deferred_by_cap", "new_games_total")}
        summary_out["report"] = str(path)
        summary_out["errors"] = len(errors) + len(ingest_errors)
        print(json.dumps(summary_out, sort_keys=True))
    else:
        print(json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
