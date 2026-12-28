"""Unit tests for scripts/oracle/refresh_lichess_live.py (no network)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import sys
import urllib.error

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "oracle" / "refresh_lichess_live.py"
_spec = importlib.util.spec_from_file_location("refresh_lichess_live", SCRIPT)
live = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(live)

NOW = datetime.now(timezone.utc)
NOW_MS = int(NOW.timestamp() * 1000)
HOUR = 3600_000


# --------------------------------------------------------------------------
# Fake Lichess
# --------------------------------------------------------------------------


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def http_error(url: str, code: int, headers: dict | None = None) -> urllib.error.HTTPError:
    import email.message

    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError(url, code, "err", msg, io.BytesIO(b""))


class FakeLichess:
    def __init__(self, routes: dict, failures: dict | None = None):
        self.routes = routes
        self.failures = failures or {}  # url -> list of HTTPError factories/codes
        self.calls: list[str] = []

    def __call__(self, req, timeout=None):
        url = req.full_url
        self.calls.append(url)
        queue = self.failures.get(url)
        if queue:
            code, headers = queue.pop(0)
            raise http_error(url, code, headers)
        if url not in self.routes:
            raise http_error(url, 404)
        payload = self.routes[url]
        if url.startswith("https://lichess.org/broadcast/-/"):
            # Public HTML page with the relay payload embedded like Lichess does.
            page = (
                "<html><body><script type=\"application/json\" id=\"x\">"
                + json.dumps({"relay": payload, "study": {}})
                + "</script></body></html>"
            )
            return FakeResponse(page.encode())
        return FakeResponse(json.dumps(payload).encode())


def make_client(fake: FakeLichess):
    sleeps: list[float] = []
    clock = {"t": 0.0}

    def sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["t"] += sec

    def clk() -> float:
        clock["t"] += 0.01
        return clock["t"]

    client = live.LichessClient(delay_sec=1.2, opener=fake, sleep=sleep, clock=clk)
    return client, sleeps


def tour(tid, name, tier, tc="standard", group=None):
    return {
        "id": tid,
        "name": name,
        "slug": name.lower().replace(" ", "-"),
        "tier": tier,
        "info": {"fideTC": tc, "tc": "x"},
        "url": f"https://lichess.org/broadcast/{name.lower().replace(' ', '-')}/{tid}",
    }


def rnd(rid, name, finished, starts, slug_base="ev"):
    item = {
        "id": rid,
        "name": name,
        "slug": name.lower().replace(" ", "-"),
        "startsAt": starts,
        "url": f"https://lichess.org/broadcast/{slug_base}/{name.lower().replace(' ', '-')}/{rid}",
    }
    if finished:
        item["finished"] = True
        item["finishedAt"] = starts + HOUR
    return item


WRBC = [
    ("wUgQa6Qd", "WRBC Rapid Open Boards 1-30", "rapid"),
    ("TJVFnFcL", "WRBC Rapid Open Boards 31+", "rapid"),
    ("ZgU5O7qM", "WRBC Rapid Women", "rapid"),
    ("6IfWO9Z4", "WRBC Blitz Stage 1 Open Boards 1-30", "blitz"),
    ("at3BwiaH", "WRBC Blitz Stage 1 Open Boards 31+", "blitz"),
    ("rsPSCskS", "WRBC Blitz Stage 1 Women", "blitz"),
    ("PVuyLaQd", "WRBC Blitz Stage 2 Open", "blitz"),
    ("ohoeQnUv", "WRBC Blitz Stage 2 Women", "blitz"),
]


def build_world():
    routes: dict = {}
    group_wrbc = {
        "id": "fdDPRAhf",
        "name": "FIDE World Rapid & Blitz Championships 2026",
        "tours": [{"id": t, "name": n} for t, n, _ in WRBC],
    }
    for i, (tid, name, tc) in enumerate(WRBC):
        rounds = [
            rnd(f"fin{i}a0000"[:8], "Round 1", True, NOW_MS - 5 * HOUR, "wrbc"),
            rnd(f"fin{i}b0000"[:8], "Round 2", True, NOW_MS - 3 * HOUR, "wrbc"),
            rnd(f"ong{i}c0000"[:8], "Round 3", False, NOW_MS - HOUR, "wrbc"),
        ]
        # tier only on the listed tour; siblings deliberately tier 3 to prove
        # group expansion does not depend on sibling tier.
        tier = 5 if i == 0 else 3
        routes[f"https://lichess.org/broadcast/-/{tid}"] = {
            "tour": tour(tid, name, tier, tc),
            "rounds": rounds,
            "group": group_wrbc,
        }

    hk_group = {
        "id": "itmgMtMf",
        "name": "Hong Kong International Open 2026",
        "tours": [{"id": "tiF6tzsb"}, {"id": "holhRz5A"}],
    }
    routes["https://lichess.org/broadcast/-/tiF6tzsb"] = {
        "tour": tour("tiF6tzsb", "Hong Kong International Open 2026 Open", 4, "standard"),
        "rounds": [rnd("hkfin001", "Round 7", True, NOW_MS - 4 * HOUR, "hk")],
        "group": hk_group,
    }
    routes["https://lichess.org/broadcast/-/holhRz5A"] = {
        "tour": tour("holhRz5A", "Hong Kong International Open 2026 Challengers A", 3, "standard"),
        "rounds": [rnd("hkfin002", "Round 7", True, NOW_MS - 4 * HOUR, "hkc")],
        "group": hk_group,
    }
    routes["https://lichess.org/broadcast/-/pinTier3"] = {
        "tour": tour("pinTier3", "Vietnam National Championship", 3, "blitz"),
        "rounds": [
            rnd("pinfin01", "Round 1", True, NOW_MS - 2 * HOUR, "vn"),
            rnd("pinong01", "Round 2", False, NOW_MS, "vn"),
        ],
    }
    routes["https://lichess.org/broadcast/-/pastTier4"] = {
        "tour": tour("pastTier4", "Recent Past Tier4", 4, "rapid"),
        "rounds": [rnd("pastfin1", "Round 9", True, NOW_MS - 10 * HOUR, "past")],
    }
    routes["https://lichess.org/broadcast/-/oldTier4x"] = {
        "tour": tour("oldTier4x", "Old Past Tier4", 4, "standard"),
        "rounds": [rnd("oldfin01", "Round 9", True, NOW_MS - 100 * HOUR, "old")],
    }

    routes[live.TOP_URL] = {
        "active": [
            {"tour": tour("wUgQa6Qd", "WRBC Rapid Open Boards 1-30", 5, "rapid"), "group": "FIDE World Rapid & Blitz Championships 2026"},
            {"tour": tour("tiF6tzsb", "Hong Kong International Open 2026 Open", 4)},
            {"tour": tour("tier3aaa", "Small tier 3 blitz", 3, "blitz")},
        ],
        "upcoming": [],
        "past": {
            "currentPageResults": [
                {"tour": tour("pastTier4", "Recent Past Tier4", 4, "rapid"),
                 "round": {"id": "pastfin1", "finished": True, "finishedAt": NOW_MS - 9 * HOUR}},
                {"tour": tour("oldTier4x", "Old Past Tier4", 4),
                 "round": {"id": "oldfin01", "finished": True, "finishedAt": NOW_MS - 99 * HOUR}},
                {"tour": tour("pasttier3", "Past tier 3", 3),
                 "round": {"id": "p3", "finished": True, "finishedAt": NOW_MS - HOUR}},
            ]
        },
    }

    # round details for VIE detection
    def games(fed):
        return {"games": [{"players": [{"name": "a", "fed": "XXX"}, {"name": "b", "fed": fed}]}]}

    for i in range(len(WRBC)):
        routes[f"https://lichess.org/api/broadcast/-/-/fin{i}b0000"[: -0 or None]] = games("IND")
    routes["https://lichess.org/api/broadcast/-/-/hkfin001"] = games("VIE")
    routes["https://lichess.org/api/broadcast/-/-/hkfin002"] = games("CHN")
    routes["https://lichess.org/api/broadcast/-/-/pinfin01"] = games("VIE")
    routes["https://lichess.org/api/broadcast/-/-/pastfin1"] = games("GER")
    return routes


@pytest.fixture
def world():
    return build_world()


def run(fake, tmp_path, *extra, capsys):
    client, sleeps = make_client(fake)
    argv = [
        "--pinned-file", str(tmp_path / "pinned.json"),
        "--state-file", str(tmp_path / "state.json"),
        *extra,
    ]
    rc = live.main(argv, client=client)
    out = capsys.readouterr().out
    return rc, json.loads(out), client, sleeps


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------


def test_dry_run_discovers_tier4_plus_all_time_controls_and_full_groups(world, tmp_path, capsys):
    fake = FakeLichess(world)
    rc, out, client, _ = run(fake, tmp_path, "--dry-run", capsys=capsys)
    assert rc == 0
    assert out["dry_run"] is True
    ids = {t["tour_id"] for t in out["tours"]}
    # all 8 WRBC sub-tournaments, including Boards 31+ and blitz stages
    assert {t for t, _, _ in WRBC} <= ids
    assert {"tiF6tzsb", "holhRz5A", "pastTier4"} <= ids
    # tier 3 and old past events are not auto-selected
    assert "tier3aaa" not in ids
    assert "oldTier4x" not in ids
    tcs = {t["fide_tc"] for t in out["tours"]}
    assert {"standard", "rapid", "blitz"} <= tcs
    # dry-run writes nothing
    assert not (tmp_path / "state.json").exists()
    assert list(tmp_path.iterdir()) == []


def test_only_finished_rounds_are_selected(world, tmp_path, capsys):
    fake = FakeLichess(world)
    _, out, _, _ = run(fake, tmp_path, "--dry-run", capsys=capsys)
    wrbc = [t for t in out["tours"] if t["tour_id"] == "wUgQa6Qd"][0]
    assert wrbc["rounds_total"] == 3
    assert wrbc["rounds_finished"] == 2
    assert wrbc["rounds_not_finished"] == 1
    names = {r["round"] for r in out["would_ingest"]}
    assert "Round 3" not in names
    assert all(not r["round_id"].startswith("ong") for r in out["would_ingest"])


def test_priorities_800_for_tier5_group_and_700_otherwise(world, tmp_path, capsys):
    fake = FakeLichess(world)
    _, out, _, _ = run(fake, tmp_path, "--dry-run", "--vie-check", capsys=capsys)
    by_id = {t["tour_id"]: t for t in out["tours"]}
    for tid, _, _ in WRBC:
        assert by_id[tid]["priority"] == 800, tid
    assert by_id["tiF6tzsb"]["priority"] == 700
    # group sibling of a tier 4 event inherits inclusion at 700
    assert by_id["holhRz5A"]["priority"] == 700
    assert by_id["pastTier4"]["priority"] == 700
    assert by_id["tiF6tzsb"]["has_vie"] is True
    assert "vie_players" in by_id["tiF6tzsb"]["priority_reasons"]
    assert all(p >= live.PRODUCTION_MIN_PRIORITY for p in (t["priority"] for t in out["tours"]))
    # highest priority rounds come first in the ingest plan
    prios = [w["priority"] for w in out["would_ingest"]]
    assert prios == sorted(prios, reverse=True)


def test_pinned_file_includes_tier3_by_id_and_url(world, tmp_path, capsys):
    (tmp_path / "pinned.json").write_text(json.dumps({
        "broadcasts": [
            "pinTier3",
            {"url": "https://lichess.org/broadcast/hong-kong/whatever/hkfin001"},
        ]
    }))
    world["https://lichess.org/broadcast/-/-/hkfin001"] = {"tour": {"id": "tiF6tzsb"}, "rounds": []}
    fake = FakeLichess(world)
    rc, out, _, _ = run(fake, tmp_path, "--dry-run", capsys=capsys)
    assert rc == 0
    by_id = {t["tour_id"]: t for t in out["tours"]}
    assert "pinTier3" in by_id
    assert by_id["pinTier3"]["pinned"] is True
    assert by_id["pinTier3"]["priority"] == 700
    assert by_id["pinTier3"]["rounds_finished"] == 1
    assert by_id["tiF6tzsb"]["pinned"] is True
    # pinned tier 4 group pins its sibling too
    assert by_id["holhRz5A"]["pinned"] is True


def test_missing_pinned_file_is_ignored(world, tmp_path, capsys):
    fake = FakeLichess(world)
    rc, out, _, _ = run(fake, tmp_path, "--dry-run", capsys=capsys)
    assert rc == 0
    assert out["pinned_refs"] == []


@pytest.mark.parametrize(
    "ref,expected",
    [
        ("wUgQa6Qd", ("tour", "wUgQa6Qd")),
        ("https://lichess.org/broadcast/fide-wrbc/wUgQa6Qd", ("tour", "wUgQa6Qd")),
        ("lichess.org/broadcast/fide-wrbc/round-1/NlCPBXB4", ("round", "NlCPBXB4")),
        ("https://lichess.org/broadcast/fide-wrbc/round-1/NlCPBXB4/abcd1234", ("round", "NlCPBXB4")),
        ("https://lichess.org/api/broadcast/round/NlCPBXB4.pgn", ("round", "NlCPBXB4")),
        ("https://lichess.org/api/broadcast/wUgQa6Qd", ("tour", "wUgQa6Qd")),
        ("https://example.com/broadcast/x/wUgQa6Qd", None),
        ("not an id", None),
    ],
)
def test_parse_broadcast_reference(ref, expected):
    assert live.parse_broadcast_reference(ref) == expected


def test_429_retry_after_and_backoff_are_bounded(world):
    url = live.TOP_URL
    fake = FakeLichess(world, failures={url: [(429, {"Retry-After": "7"}), (429, {})]})
    client, sleeps = make_client(fake)
    data = client.get_json(url)
    assert "active" in data
    assert client.http_429 == 2
    assert 7 in sleeps
    # second 429 had no Retry-After: wait a full minute (Lichess guidance), bounded
    assert any(60 <= s <= live.MAX_BACKOFF_SEC for s in sleeps)


def test_429_gives_up_after_bounded_retries(world):
    url = live.TOP_URL
    fake = FakeLichess(world, failures={url: [(429, {"Retry-After": "9999"})] * 10})
    client, sleeps = make_client(fake)
    with pytest.raises(live.LichessError):
        client.get_json(url)
    assert client.http_429 == live.MAX_429_RETRIES + 1
    assert client.http_429_exhausted == 1
    assert all(s <= live.MAX_BACKOFF_SEC for s in sleeps)


def test_requests_are_paced(world):
    fake = FakeLichess(world)
    client, sleeps = make_client(fake)
    client.get_json(live.TOP_URL)
    client.get_tour_page("wUgQa6Qd")
    assert sleeps and max(sleeps) <= 1.2 and min(sleeps) > 1.0


def test_real_run_uses_b1_pipeline_persists_state_and_skips_next_time(world, tmp_path, capsys, monkeypatch):
    calls: list[tuple[str, int]] = []

    def fake_ingest(source_url, *, priority):
        calls.append((source_url, priority))
        return {
            "status": "registered",
            "tournament_id": "lichess-broadcast-" + source_url.rsplit("/", 1)[-1],
            "revision": 1,
            "games": 10,
            "plies": 800,
            "registered_jobs": ["job"],
        }

    monkeypatch.setattr(live, "ingest_round", fake_ingest)
    monkeypatch.setattr(live, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(live, "PACKAGES", tmp_path / "packages")

    fake = FakeLichess(world)
    rc, out, _, _ = run(fake, tmp_path, capsys=capsys)
    assert rc == 0
    assert out["processed_this_run"] == len(calls) > 0
    state = json.loads((tmp_path / "state.json").read_text())
    assert len(state["processed"]) == len(calls)
    assert "wUgQa6Qd" in state["tours"]
    assert all(not rid.startswith("ong") for rid in state["processed"])
    prio_by_url = dict(calls)
    wrbc_urls = [u for u in prio_by_url if "/wrbc/" in u]
    assert wrbc_urls and all(prio_by_url[u] == 800 for u in wrbc_urls)
    assert all(prio_by_url[u] == 700 for u in prio_by_url if "/hk" in u)
    assert list((tmp_path / "reports").glob("lichess-live-*.json"))

    calls.clear()
    fake2 = FakeLichess(world)
    rc, out, _, _ = run(fake2, tmp_path, capsys=capsys)
    assert rc == 0
    assert calls == []
    assert out["processed_this_run"] == 0


def test_max_rounds_per_run_caps_and_prefers_high_priority(world, tmp_path, capsys, monkeypatch):
    calls: list[tuple[str, int]] = []

    def fake_ingest(source_url, *, priority):
        calls.append((source_url, priority))
        return {"status": "registered", "tournament_id": "t", "revision": 1,
                "games": 1, "plies": 10, "registered_jobs": []}

    monkeypatch.setattr(live, "ingest_round", fake_ingest)
    monkeypatch.setattr(live, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(live, "PACKAGES", tmp_path / "packages")
    rc, out, _, _ = run(FakeLichess(world), tmp_path, "--max-rounds-per-run", "3", capsys=capsys)
    assert rc == 0
    assert len(calls) == 3
    assert all(p == 800 for _, p in calls)
    assert out["deferred_by_cap"] > 0
    state = json.loads((tmp_path / "state.json").read_text())
    assert len(state["processed"]) == 3


def test_failed_round_is_not_marked_processed(world, tmp_path, capsys, monkeypatch):
    def fake_ingest(source_url, *, priority):
        raise RuntimeError("boom")

    monkeypatch.setattr(live, "ingest_round", fake_ingest)
    monkeypatch.setattr(live, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(live, "PACKAGES", tmp_path / "packages")
    rc, out, _, _ = run(FakeLichess(world), tmp_path, capsys=capsys)
    assert rc == 1
    assert out["errors"] > 0
    report = json.loads(next((tmp_path / "reports").glob("lichess-live-*.json")).read_text())
    assert report["ingest_errors"]
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["processed"] == {}


def test_tracked_tours_are_rechecked_after_leaving_active(world, tmp_path, capsys):
    recent = (NOW - timedelta(days=1)).isoformat()
    stale = (NOW - timedelta(days=30)).isoformat()
    (tmp_path / "state.json").write_text(json.dumps({
        "processed": {},
        "tours": {
            "pinTier3": {"last_seen_at": recent, "pinned": True, "tier": 3},
            "oldTier4x": {"last_seen_at": stale, "tier": 4},
        },
    }))
    fake = FakeLichess(world)
    _, out, _, _ = run(fake, tmp_path, "--dry-run", capsys=capsys)
    ids = {t["tour_id"] for t in out["tours"]}
    assert "pinTier3" in ids
    assert "oldTier4x" not in ids


def test_tour_details_come_from_public_html_not_rate_limited_api(world, tmp_path, capsys):
    fake = FakeLichess(world)
    rc, out, _, _ = run(fake, tmp_path, "--dry-run", capsys=capsys)
    assert rc == 0
    assert out["tours_selected"] > 0
    api_detail_calls = [
        u for u in fake.calls
        if u.startswith("https://lichess.org/api/broadcast/") and u != live.TOP_URL
    ]
    assert api_detail_calls == []
    assert any("/broadcast/-/" in u for u in fake.calls)
    # default dry-run does not call the round JSON API for VIE detection
    assert not any("/api/broadcast/-/-/" in u for u in fake.calls)


def test_extract_relay_rejects_pages_without_payload():
    with pytest.raises(live.LichessError):
        live.extract_relay("<html><body>nothing</body></html>", "u")
