#!/usr/bin/env python3
"""Discover live Lichess Broadcast events and feed finished rounds into B1.

Unlike refresh_lichess_olympiad.py (hard-wired to one broadcast), this
script asks https://lichess.org/api/broadcast/top which broadcasts are
active, keeps every broadcast with tier >= --min-tier (default 4, all time
controls: standard, rapid, blitz, ...), expands each match to every
sub-tournament of its Lichess broadcast group, and adds any broadcast listed in
the optional pinned file regardless of tier.

Only rounds with finished == true are acquired.  Each finished round goes
through exactly the same pipeline as the Olympiad refresh:
cgm-acquire -> registry identity -> cgm-package -> coordinator
register_job.  Processed round ids are remembered in a JSON state file so a
round is ingested once.

--dry-run performs discovery only and prints a JSON summary; it never
touches the registry, coordinator, state file, reports or the B1 CLIs.

Tour details (rounds, group membership, tier) are read from the public
broadcast page HTML, which embeds the same JSON as
/api/broadcast/{tourId}.  Lichess documents that unauthenticated broadcast
API endpoints are heavily rate-limited; on this box the JSON tour and round
endpoints started returning HTTP 429 after fewer than ten requests, while the
HTML pages tolerated 30 requests at 1.2 s spacing without a single 429.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import email.utils
import json
import os
from pathlib import Path
import html as html_lib
import re
import shutil
import sqlite3
import subprocess
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request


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
DEFAULT_STATE = CGM / "state/lichess-live-state.json"
DEFAULT_PINNED = CGM / "config/pinned_broadcasts.json"

LICHESS = "https://lichess.org"
TOP_URL = f"{LICHESS}/api/broadcast/top"
USER_AGENT = "ChessGrandmaster acquisition/1.0"

TARGET_PLIES = 1800
PRIORITY_TOP_TIER = 800  # tier >= 5
PRIORITY_STANDARD = 700  # tier 4, pinned, group siblings, VIE players
PRODUCTION_MIN_PRIORITY = 500  # B1 production queue floor
TOP_TIER = 5
DEFAULT_MIN_TIER = 4
DEFAULT_DELAY_SEC = 1.2
DEFAULT_PAST_HOURS = 48.0
DEFAULT_TRACK_DAYS = 7.0
MAX_429_RETRIES = 5
MAX_BACKOFF_SEC = 300.0

ID_RE = re.compile(r"^[A-Za-z0-9_-]{8}$")


# --------------------------------------------------------------------------
# HTTP with pacing and bounded 429 backoff
# --------------------------------------------------------------------------


class LichessError(RuntimeError):
    pass


class LichessClient:
    """Small JSON client that paces requests and backs off on HTTP 429."""

    def __init__(
        self,
        *,
        delay_sec: float = DEFAULT_DELAY_SEC,
        max_429_retries: int = MAX_429_RETRIES,
        timeout: float = 30.0,
        opener: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.delay_sec = max(0.0, float(delay_sec))
        self.max_429_retries = max(0, int(max_429_retries))
        self.timeout = timeout
        self._opener = opener or urllib.request.urlopen
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self.requests = 0
        self.http_429 = 0
        self.http_429_exhausted = 0

    def _pace(self) -> None:
        if self._last_request is not None and self.delay_sec > 0:
            wait = self.delay_sec - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    @staticmethod
    def _retry_after(exc: urllib.error.HTTPError, attempt: int) -> float:
        header = None
        if exc.headers is not None:
            header = exc.headers.get("Retry-After")
        if header:
            header = header.strip()
            try:
                return min(MAX_BACKOFF_SEC, max(1.0, float(header)))
            except ValueError:
                try:
                    when = email.utils.parsedate_to_datetime(header)
                    delta = (when - datetime.now(timezone.utc)).total_seconds()
                    return min(MAX_BACKOFF_SEC, max(1.0, delta))
                except (TypeError, ValueError):
                    pass
        # Lichess asks clients to wait a minute after a 429; back off
        # exponentially but stay bounded.
        return min(MAX_BACKOFF_SEC, 60.0 * (2 ** (attempt - 1)))

    def get_text(self, url: str, *, accept: str = "application/json") -> str:
        attempt_429 = 0
        transient = 0
        while True:
            self._pace()
            self.requests += 1
            req = urllib.request.Request(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": accept},
            )
            try:
                with self._opener(req, timeout=self.timeout) as response:
                    return response.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    self.http_429 += 1
                    attempt_429 += 1
                    if attempt_429 > self.max_429_retries:
                        self.http_429_exhausted += 1
                        raise LichessError(
                            f"HTTP 429 persisted after {self.max_429_retries} retries: {url}"
                        ) from exc
                    self._sleep(self._retry_after(exc, attempt_429))
                    continue
                if exc.code >= 500 and transient < 2:
                    transient += 1
                    self._sleep(2.0 * transient)
                    continue
                raise LichessError(f"HTTP {exc.code} for {url}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if transient < 2:
                    transient += 1
                    self._sleep(2.0 * transient)
                    continue
                raise LichessError(f"request failed for {url}: {exc}") from exc
            except json.JSONDecodeError as exc:
                raise LichessError(f"non-JSON response from {url}") from exc

    def get_json(self, url: str) -> Any:
        text = self.get_text(url)
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise LichessError(f"non-JSON response from {url}") from exc

    def get_tour_page(self, tour_id: str) -> dict:
        """Return the tour detail (tour, rounds, group) from the public HTML page."""
        url = f"{LICHESS}/broadcast/-/{urllib.parse.quote(tour_id)}"
        return extract_relay(self.get_text(url, accept="text/html"), url)

    def get_round_page(self, round_id: str) -> dict:
        """Return the relay payload of the public page of one round."""
        url = f"{LICHESS}/broadcast/-/-/{urllib.parse.quote(round_id)}"
        return extract_relay(self.get_text(url, accept="text/html"), url)


_EMBEDDED_JSON_RE = re.compile(
    r'<script type="application/json"[^>]*>(.*?)</script>', re.S
)


def extract_relay(page_html: str, url: str = "") -> dict:
    """Extract the embedded relay payload (tour, rounds, group) from a broadcast page."""
    for match in _EMBEDDED_JSON_RE.finditer(page_html):
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            try:
                data = json.loads(html_lib.unescape(match.group(1)))
            except json.JSONDecodeError:
                continue
        relay = data.get("relay") if isinstance(data, dict) else None
        if isinstance(relay, dict) and isinstance(relay.get("tour"), dict):
            return relay
    raise LichessError(f"broadcast page contains no relay payload: {url}")


# --------------------------------------------------------------------------
# Pinned broadcasts
# --------------------------------------------------------------------------


def parse_broadcast_reference(value: str) -> tuple[str, str] | None:
    """Return ("tour", tour_id) or ("round", round_id) for an id or URL."""
    value = value.strip()
    if not value:
        return None
    if ID_RE.fullmatch(value):
        return ("tour", value)
    parsed = urllib.parse.urlparse(value if "://" in value else "https://" + value)
    host = (parsed.hostname or "").casefold()
    if host not in {"lichess.org", "www.lichess.org"}:
        return None
    parts = [urllib.parse.unquote(p) for p in parsed.path.split("/") if p]
    if parts and parts[-1].endswith(".pgn"):
        parts[-1] = parts[-1][: -len(".pgn")]
    if len(parts) >= 3 and parts[0] == "api" and parts[1] == "broadcast":
        if parts[2] == "round" and len(parts) >= 4 and ID_RE.fullmatch(parts[3]):
            return ("round", parts[3])
        if ID_RE.fullmatch(parts[2]):
            return ("tour", parts[2])
        return None
    if parts and parts[0] == "broadcast":
        rest = parts[1:]
        if len(rest) >= 4:
            # /broadcast/{tour-slug}/{round-slug}/{round-id}/{game-id}
            rest = rest[:3]
        if len(rest) == 3 and ID_RE.fullmatch(rest[2]):
            return ("round", rest[2])
        if len(rest) == 2 and ID_RE.fullmatch(rest[1]):
            return ("tour", rest[1])
    return None


def load_pinned(path: Path) -> tuple[list[str], list[dict]]:
    """Load pinned references.  A missing file is not an error."""
    errors: list[dict] = []
    if not path.exists():
        return [], errors
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], [{"pinned_file": str(path), "error": f"unreadable: {exc}"}]
    if isinstance(data, dict):
        for key in ("broadcasts", "pinned", "tours"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            return [], [{"pinned_file": str(path), "error": "expected a list of broadcasts"}]
    if not isinstance(data, list):
        return [], [{"pinned_file": str(path), "error": "expected a list of broadcasts"}]
    refs: list[str] = []
    for item in data:
        if isinstance(item, dict):
            item = item.get("url") or item.get("id") or item.get("tour_id")
        if isinstance(item, str) and item.strip():
            refs.append(item.strip())
        else:
            errors.append({"pinned_file": str(path), "error": f"ignored entry: {item!r}"})
    return refs, errors


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


def load_state(path: Path) -> dict:
    state: dict = {"version": 1, "processed": {}, "tours": {}}
    if not path.exists():
        return state
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return state
    if not isinstance(value, dict):
        return state
    for key in ("processed", "tours"):
        if isinstance(value.get(key), dict):
            state[key] = value[key]
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------


def _tier(tour: dict) -> int | None:
    value = tour.get("tier")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return None


def _ms_to_iso(value: object) -> str | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value / 1000.0, timezone.utc).isoformat()
    return None


def collect_candidates(
    top: dict,
    *,
    min_tier: int,
    past_hours: float,
    now_ms: float,
) -> list[dict]:
    """Pick tier-matching broadcasts from active and recently finished past."""
    candidates: dict[str, dict] = {}
    for item in top.get("active") or []:
        tour = item.get("tour") if isinstance(item, dict) else None
        if not isinstance(tour, dict) or not isinstance(tour.get("id"), str):
            continue
        tier = _tier(tour)
        if tier is None or tier < min_tier:
            continue
        candidates[tour["id"]] = {
            "tour_id": tour["id"],
            "name": tour.get("name"),
            "tier": tier,
            "listed_in": "active",
        }
    if past_hours > 0:
        past = top.get("past") or {}
        results = past.get("currentPageResults") if isinstance(past, dict) else None
        for item in results or []:
            tour = item.get("tour") if isinstance(item, dict) else None
            if not isinstance(tour, dict) or not isinstance(tour.get("id"), str):
                continue
            if tour["id"] in candidates:
                continue
            tier = _tier(tour)
            if tier is None or tier < min_tier:
                continue
            rnd = item.get("round") if isinstance(item.get("round"), dict) else {}
            finished_at = rnd.get("finishedAt")
            if not isinstance(finished_at, (int, float)):
                dates = tour.get("dates")
                finished_at = dates[-1] if isinstance(dates, list) and dates else None
            if not isinstance(finished_at, (int, float)):
                continue
            if now_ms - finished_at > past_hours * 3600_000:
                continue
            candidates[tour["id"]] = {
                "tour_id": tour["id"],
                "name": tour.get("name"),
                "tier": tier,
                "listed_in": "past",
            }
    return list(candidates.values())


def discover(
    client: LichessClient,
    *,
    min_tier: int,
    pinned_refs: list[str],
    state: dict,
    past_hours: float,
    track_days: float,
    now: datetime,
) -> tuple[list[dict], list[dict]]:
    """Return (tours, errors).  Each tour carries its rounds and selection reason."""
    errors: list[dict] = []
    now_ms = now.timestamp() * 1000.0
    top = client.get_json(TOP_URL)
    if not isinstance(top, dict):
        raise LichessError("unexpected /api/broadcast/top payload")

    seeds: dict[str, dict] = {}
    for cand in collect_candidates(
        top, min_tier=min_tier, past_hours=past_hours, now_ms=now_ms
    ):
        seeds[cand["tour_id"]] = {**cand, "pinned": False}

    for ref in pinned_refs:
        parsed = parse_broadcast_reference(ref)
        if parsed is None:
            errors.append({"pinned": ref, "error": "unrecognised broadcast id or URL"})
            continue
        kind, ident = parsed
        tour_id = ident
        if kind == "round":
            try:
                detail = client.get_round_page(ident)
                tour_id = str((detail.get("tour") or {}).get("id") or "")
            except LichessError as exc:
                errors.append({"pinned": ref, "error": str(exc)})
                continue
            if not tour_id:
                errors.append({"pinned": ref, "error": "round has no tour id"})
                continue
        if tour_id in seeds:
            seeds[tour_id]["pinned"] = True
        else:
            seeds[tour_id] = {
                "tour_id": tour_id,
                "name": None,
                "tier": None,
                "listed_in": "pinned",
                "pinned": True,
            }

    # Keep following tours discovered earlier (for track_days) so rounds that
    # finish after a broadcast leaves the "active" list are still picked up.
    tracked = state.get("tours") or {}
    for tour_id, meta in tracked.items():
        if tour_id in seeds or not isinstance(meta, dict):
            continue
        try:
            seen = datetime.fromisoformat(str(meta.get("last_seen_at")))
        except ValueError:
            continue
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        if (now - seen).total_seconds() > track_days * 86400:
            continue
        seeds[tour_id] = {
            "tour_id": tour_id,
            "name": meta.get("name"),
            "tier": meta.get("tier"),
            "listed_in": "tracked",
            "pinned": bool(meta.get("pinned")),
            "group_tier": meta.get("group_tier"),
        }

    tours: dict[str, dict] = {}
    details: dict[str, dict] = {}

    def fetch_tour(tour_id: str) -> dict | None:
        if tour_id in details:
            return details[tour_id]
        try:
            detail = client.get_tour_page(tour_id)
        except LichessError as exc:
            errors.append({"tour_id": tour_id, "error": str(exc)})
            return None
        if not isinstance(detail, dict) or not isinstance(detail.get("tour"), dict):
            errors.append({"tour_id": tour_id, "error": "unexpected tour payload"})
            return None
        details[tour_id] = detail
        return detail

    for seed in seeds.values():
        detail = fetch_tour(seed["tour_id"])
        if detail is None:
            continue
        tour = detail["tour"]
        tier = _tier(tour)
        listed = seed["listed_in"]
        group = detail.get("group") if isinstance(detail.get("group"), dict) else None
        group_tours = [
            g
            for g in (group or {}).get("tours") or []
            if isinstance(g, dict) and isinstance(g.get("id"), str)
        ]
        if listed == "pinned":
            qualifies = True
        elif listed == "tracked":
            # A tracked tour stays only if it still qualifies on its own, via
            # its pin, or as a member of a group that qualified earlier.
            qualifies = (
                seed["pinned"]
                or (tier is not None and tier >= min_tier)
                or (
                    bool(group_tours)
                    and isinstance(seed.get("group_tier"), int)
                    and seed["group_tier"] >= min_tier
                )
            )
        else:
            qualifies = tier is not None and tier >= min_tier
        if not qualifies:
            continue

        group_tier = tier
        if isinstance(seed.get("group_tier"), int):
            group_tier = max(group_tier or 0, seed["group_tier"])
        members = [(seed["tour_id"], detail, "self")]
        for g in group_tours:
            if g["id"] == seed["tour_id"]:
                continue
            sibling = fetch_tour(g["id"])
            if sibling is None:
                continue
            members.append((g["id"], sibling, "group"))
            st = _tier(sibling["tour"])
            if st is not None:
                group_tier = max(group_tier or 0, st)

        for tour_id, member_detail, relation in members:
            mtour = member_detail["tour"]
            entry = tours.get(tour_id)
            if entry is None:
                info = mtour.get("info") if isinstance(mtour.get("info"), dict) else {}
                entry = {
                    "tour_id": tour_id,
                    "name": mtour.get("name"),
                    "slug": mtour.get("slug"),
                    "url": mtour.get("url"),
                    "tier": _tier(mtour),
                    "fide_tc": info.get("fideTC"),
                    "time_control": info.get("tc"),
                    "group_id": (group or {}).get("id") if group else None,
                    "group_name": (group or {}).get("name") if group else None,
                    "group_size": len(group_tours) if group_tours else 1,
                    "selected_via": set(),
                    "pinned": False,
                    "group_tier": None,
                    "rounds": member_detail.get("rounds") or [],
                }
                tours[tour_id] = entry
            elif entry.get("group_id") is None and group:
                entry["group_id"] = group.get("id")
                entry["group_name"] = group.get("name")
            entry["selected_via"].add(
                listed if relation == "self" else f"group:{seed['tour_id']}"
            )
            if relation == "self" and seed["pinned"]:
                entry["pinned"] = True
            if group_tier is not None:
                entry["group_tier"] = max(entry["group_tier"] or 0, group_tier)

    # A pinned seed pins its whole group as well (the user asked for that event).
    for seed in seeds.values():
        if seed["pinned"] and seed["tour_id"] in tours:
            gid = tours[seed["tour_id"]].get("group_id")
            for entry in tours.values():
                if entry["tour_id"] == seed["tour_id"] or (
                    gid and entry.get("group_id") == gid
                ):
                    entry["pinned"] = True

    return list(tours.values()), errors


def round_has_vie(client: LichessClient, round_id: str) -> bool | None:
    try:
        detail = client.get_json(
            f"{LICHESS}/api/broadcast/-/-/{urllib.parse.quote(round_id)}"
        )
    except LichessError:
        return None
    for game in (detail or {}).get("games") or []:
        for player in (game or {}).get("players") or []:
            if str((player or {}).get("fed") or "").upper() == "VIE":
                return True
    return False


def assign_priority(entry: dict) -> tuple[int, list[str]]:
    reasons: list[str] = []
    tier = entry.get("tier")
    group_tier = entry.get("group_tier")
    if (isinstance(tier, int) and tier >= TOP_TIER) or (
        isinstance(group_tier, int) and group_tier >= TOP_TIER
    ):
        reasons.append("tier>=5")
        return PRIORITY_TOP_TIER, reasons
    if isinstance(tier, int) and tier >= DEFAULT_MIN_TIER:
        reasons.append(f"tier={tier}")
    if entry.get("pinned"):
        reasons.append("pinned")
    if entry.get("has_vie"):
        reasons.append("vie_players")
    if not reasons:
        reasons.append("group_member")
    return PRIORITY_STANDARD, reasons


def _round_sort_key(rnd: dict) -> tuple:
    starts = rnd.get("startsAt")
    return (
        starts if isinstance(starts, (int, float)) else 0,
        str(rnd.get("name") or ""),
    )


# --------------------------------------------------------------------------
# B1 pipeline (identical to refresh_lichess_olympiad.py)
# --------------------------------------------------------------------------


def _tool(name: str) -> str:
    candidate = REPO / ".venv" / "bin" / name
    if candidate.exists():
        return str(candidate)
    found = shutil.which(name)
    return found or str(candidate)


def run_json(command: list[str], *, timeout: int = 240, attempts: int = 3) -> dict:
    last_error: Exception | None = None
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src") + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    for attempt in range(1, attempts + 1):
        proc = subprocess.run(
            command,
            cwd=REPO,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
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


def _registry_identity(registry_tournament_id: int) -> tuple[str, int]:
    with sqlite3.connect(REGISTRY) as connection:
        row = connection.execute(
            "SELECT slug FROM tournaments WHERE id = ?",
            (registry_tournament_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError(
                f"registry tournament {registry_tournament_id} disappeared"
            )
        revision = connection.execute(
            "SELECT MAX(revision_number) FROM tournament_revisions "
            "WHERE tournament_id = ?",
            (registry_tournament_id,),
        ).fetchone()[0]
    if revision is None:
        raise RuntimeError(
            f"registry tournament {registry_tournament_id} has no revision"
        )
    return str(row[0]), int(revision)


def _coordinator_has_revision(tournament_id: str, revision: int) -> bool:
    if not COORDINATOR_DB.exists():
        return False
    with sqlite3.connect(COORDINATOR_DB) as connection:
        row = connection.execute(
            """
            SELECT 1
            FROM jobs
            WHERE json_extract(job_json, '$.tournament_id') = ?
              AND CAST(
                    json_extract(job_json, '$.tournament_revision')
                    AS INTEGER
                  ) = ?
            LIMIT 1
            """,
            (tournament_id, revision),
        ).fetchone()
    return row is not None


def _register_revision(package: dict, *, priority: int) -> list[str]:
    from chessgrandmaster.coordinator import Coordinator

    tournament_id = str(package["tournament_id"])
    revision = int(package["revision"])
    shard_root = PACKAGE_WORK / tournament_id / f"{revision:04d}" / "shards"
    if not shard_root.is_dir():
        raise RuntimeError(f"missing package shard directory: {shard_root}")

    coordinator = Coordinator(COORDINATOR_DB, archive_root=ARCHIVE)
    registered: list[str] = []
    for bundle in sorted(path for path in shard_root.iterdir() if path.is_dir()):
        if not (bundle / "job.json").is_file():
            continue
        handle = coordinator.register_job(bundle, priority=priority)
        registered.append(handle.job_id)
    if not registered:
        raise RuntimeError(f"no job bundles under {shard_root}")
    return registered


def ingest_round(source_url: str, *, priority: int) -> dict:
    """Acquire, package and register one finished round exactly like the Olympiad refresh."""
    acquired = run_json(
        [
            _tool("cgm-acquire"),
            source_url,
            "--registry",
            str(REGISTRY),
            "--root",
            str(CORPUS),
        ]
    )
    if not acquired.get("ok"):
        raise RuntimeError(f"acquisition failed: {acquired}")

    registry_tournament_id = int(acquired["tournament"]["id"])
    tournament_id, revision = _registry_identity(registry_tournament_id)
    canonical = acquired.get("canonical") or {}
    plies = int(canonical.get("ply_count") or 0)
    games = int(canonical.get("game_count") or 0)
    if plies <= 0:
        raise RuntimeError(f"finished Lichess round has no moves: {source_url}")

    if _coordinator_has_revision(tournament_id, revision):
        registered: list[str] = []
        status = "already_registered"
    else:
        packaged = run_json(
            [
                _tool("cgm-package"),
                str(registry_tournament_id),
                "--registry",
                str(REGISTRY),
                "--root",
                str(PACKAGES),
                "--target-plies",
                str(TARGET_PLIES),
            ]
        )
        registered = _register_revision(packaged, priority=priority)
        status = "registered"
    return {
        "status": status,
        "tournament_id": tournament_id,
        "revision": revision,
        "games": games,
        "plies": plies,
        "registered_jobs": registered,
    }


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="discover and print a JSON summary only; no DB, state, report or CLI writes",
    )
    parser.add_argument(
        "--min-tier",
        type=int,
        default=DEFAULT_MIN_TIER,
        help=f"minimum Lichess broadcast tier to auto-select (default {DEFAULT_MIN_TIER})",
    )
    parser.add_argument(
        "--pinned-file",
        type=Path,
        default=DEFAULT_PINNED,
        help=(
            "optional JSON list of extra broadcast ids/URLs "
            f"(default {DEFAULT_PINNED}; ignored if missing)"
        ),
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE,
        help=f"JSON state of processed round ids (default {DEFAULT_STATE})",
    )
    parser.add_argument(
        "--max-rounds-per-run",
        type=int,
        default=0,
        help="safety cap on rounds ingested per run (0 = unlimited)",
    )
    parser.add_argument(
        "--request-delay",
        type=float,
        default=DEFAULT_DELAY_SEC,
        help=f"minimum seconds between Lichess requests (default {DEFAULT_DELAY_SEC})",
    )
    parser.add_argument(
        "--past-hours",
        type=float,
        default=DEFAULT_PAST_HOURS,
        help=(
            "also consider 'past' broadcasts whose last round finished within "
            f"this many hours (default {DEFAULT_PAST_HOURS:g}; 0 disables)"
        ),
    )
    parser.add_argument(
        "--track-days",
        type=float,
        default=DEFAULT_TRACK_DAYS,
        help=(
            "keep re-checking previously discovered tours for this many days "
            f"(default {DEFAULT_TRACK_DAYS:g}; 0 disables)"
        ),
    )
    parser.add_argument(
        "--vie-check",
        action="store_true",
        help=(
            "flag tours with Vietnamese (VIE) players using the round JSON API "
            "(/api/broadcast/-/-/{roundId}); off by default because that "
            "unauthenticated endpoint is heavily rate-limited. Informational "
            "only: every selected tour already gets priority >= 700"
        ),
    )
    return parser


def main(argv: list[str] | None = None, *, client: LichessClient | None = None) -> int:
    args = build_parser().parse_args(argv)
    now = datetime.now(timezone.utc)
    if client is None:
        client = LichessClient(delay_sec=args.request_delay)

    pinned_refs, pinned_errors = load_pinned(args.pinned_file)
    state = load_state(args.state_file)
    processed: dict = state.setdefault("processed", {})
    processed_urls = {
        meta.get("source_url")
        for meta in processed.values()
        if isinstance(meta, dict) and meta.get("source_url")
    }

    try:
        tours, errors = discover(
            client,
            min_tier=args.min_tier,
            pinned_refs=pinned_refs,
            state=state if args.track_days > 0 else {"tours": {}},
            past_hours=args.past_hours,
            track_days=args.track_days,
            now=now,
        )
    except LichessError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "http_429": client.http_429}))
        return 1
    errors = pinned_errors + errors

    tour_reports: list[dict] = []
    pending: list[tuple[dict, dict]] = []
    ordered = sorted(
        tours,
        key=lambda e: (
            -(e.get("group_tier") or e.get("tier") or 0),
            str(e.get("group_name") or e.get("name")),
            str(e.get("name")),
        ),
    )
    for entry in ordered:
        rounds = [
            r
            for r in entry["rounds"]
            if isinstance(r, dict) and isinstance(r.get("id"), str)
        ]
        finished = sorted(
            [r for r in rounds if r.get("finished") is True], key=_round_sort_key
        )
        unfinished = [r for r in rounds if r.get("finished") is not True]

        # VIE detection: look at the latest finished round once per tour and
        # remember a positive result in state.
        cached = (state.get("tours") or {}).get(entry["tour_id"]) or {}
        has_vie = bool(cached.get("has_vie"))
        if not has_vie and args.vie_check and finished:
            has_vie = bool(round_has_vie(client, finished[-1]["id"]))
        entry["has_vie"] = has_vie
        priority, reasons = assign_priority(entry)
        entry["priority"] = priority

        round_rows = []
        already = 0
        tour_pending = []
        for rnd in finished:
            done = rnd["id"] in processed or rnd.get("url") in processed_urls
            if done:
                already += 1
            else:
                tour_pending.append(rnd)
            round_rows.append(
                {
                    "round_id": rnd["id"],
                    "name": rnd.get("name"),
                    "url": rnd.get("url"),
                    "finished_at": _ms_to_iso(rnd.get("finishedAt")),
                    "already_processed": done,
                }
            )
        pending.extend((entry, rnd) for rnd in tour_pending)
        tour_reports.append(
            {
                "tour_id": entry["tour_id"],
                "name": entry.get("name"),
                "tier": entry.get("tier"),
                "group_tier": entry.get("group_tier"),
                "group_id": entry.get("group_id"),
                "group_name": entry.get("group_name"),
                "group_size": entry.get("group_size"),
                "fide_tc": entry.get("fide_tc"),
                "time_control": entry.get("time_control"),
                "selected_via": sorted(entry["selected_via"]),
                "pinned": entry["pinned"],
                "has_vie": has_vie,
                "priority": priority,
                "priority_reasons": reasons,
                "rounds_total": len(rounds),
                "rounds_finished": len(finished),
                "rounds_not_finished": len(unfinished),
                "rounds_already_processed": already,
                "rounds_pending": len(tour_pending),
                "finished_rounds": round_rows,
            }
        )

    # Highest priority first so a per-run cap favours tier 5 events.
    pending.sort(key=lambda pair: -pair[0]["priority"])

    summary: dict[str, Any] = {
        "ok": not errors,
        "dry_run": bool(args.dry_run),
        "run_at_utc": now.isoformat(),
        "min_tier": args.min_tier,
        "pinned_file": str(args.pinned_file),
        "pinned_refs": pinned_refs,
        "state_file": str(args.state_file),
        "tours_selected": len(tour_reports),
        "finished_rounds": sum(t["rounds_finished"] for t in tour_reports),
        "finished_rounds_pending": len(pending),
        "lichess_requests": client.requests,
        "http_429": client.http_429,
        "http_429_exhausted": client.http_429_exhausted,
        "production_min_priority": PRODUCTION_MIN_PRIORITY,
        "errors": errors,
        "tours": tour_reports,
    }

    if args.dry_run:
        summary["would_ingest"] = [
            {
                "tour_id": e["tour_id"],
                "tour": e.get("name"),
                "round_id": r["id"],
                "round": r.get("name"),
                "url": r.get("url"),
                "priority": e["priority"],
            }
            for e, r in pending
        ]
        print(json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False))
        return 0 if not errors else 1

    # ---- real run -------------------------------------------------------
    REPORTS.mkdir(parents=True, exist_ok=True)
    PACKAGES.mkdir(parents=True, exist_ok=True)
    tours_state: dict = state.setdefault("tours", {})
    stamp_now = datetime.now(timezone.utc).isoformat()
    for entry in tours:
        meta = dict(tours_state.get(entry["tour_id"]) or {})
        meta.update(
            {
                "name": entry.get("name"),
                "tier": entry.get("tier"),
                "group_tier": entry.get("group_tier"),
                "group_id": entry.get("group_id"),
                "group_name": entry.get("group_name"),
                "pinned": bool(entry.get("pinned") or meta.get("pinned")),
                "has_vie": bool(entry.get("has_vie") or meta.get("has_vie")),
                "priority": entry.get("priority"),
                "last_seen_at": stamp_now,
            }
        )
        tours_state[entry["tour_id"]] = meta
    save_state(args.state_file, state)

    cap = (
        args.max_rounds_per_run
        if args.max_rounds_per_run and args.max_rounds_per_run > 0
        else None
    )
    results: list[dict] = []
    ingest_errors: list[dict] = []
    deferred = 0
    attempted = 0
    for entry, rnd in pending:
        if cap is not None and attempted >= cap:
            deferred += 1
            continue
        source_url = rnd.get("url")
        if not isinstance(source_url, str) or not source_url.startswith(
            f"{LICHESS}/broadcast/"
        ):
            ingest_errors.append(
                {"round_id": rnd["id"], "error": "round has no broadcast URL"}
            )
            continue
        attempted += 1
        try:
            outcome = ingest_round(source_url, priority=entry["priority"])
        except Exception as exc:  # keep going with the other rounds
            ingest_errors.append(
                {
                    "round_id": rnd["id"],
                    "tour_id": entry["tour_id"],
                    "source_url": source_url,
                    "error": str(exc),
                }
            )
            continue
        processed[rnd["id"]] = {
            "processed_at": datetime.now(timezone.utc).isoformat(),
            "source_url": source_url,
            "tour_id": entry["tour_id"],
            "tour_name": entry.get("name"),
            "group_id": entry.get("group_id"),
            "group_name": entry.get("group_name"),
            "round_name": rnd.get("name"),
            "priority": entry["priority"],
            **{
                k: outcome[k]
                for k in ("tournament_id", "revision", "games", "plies", "status")
            },
        }
        save_state(args.state_file, state)
        results.append(
            {
                "round_id": rnd["id"],
                "source_url": source_url,
                "priority": entry["priority"],
                **outcome,
            }
        )

    summary.update(
        {
            "processed_this_run": len(results),
            "deferred_by_cap": deferred,
            "max_rounds_per_run": cap,
            "ingest_errors": ingest_errors,
            "results": results,
        }
    )
    summary["ok"] = not errors and not ingest_errors
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    path = REPORTS / f"lichess-live-{stamp}.json"
    path.write_text(
        json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "ok": summary["ok"],
                "report": str(path),
                "tours_selected": summary["tours_selected"],
                "finished_rounds": summary["finished_rounds"],
                "processed_this_run": len(results),
                "deferred_by_cap": deferred,
                "errors": len(errors) + len(ingest_errors),
                "http_429": client.http_429,
            },
            sort_keys=True,
        )
    )
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
