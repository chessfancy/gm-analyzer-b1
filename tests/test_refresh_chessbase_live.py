"""Unit tests for scripts/oracle/refresh_chessbase_live.py (no network)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sqlite3

import pytest

from chessgrandmaster.b2.identity import identify_game
from chessgrandmaster.b2.sources.chessbase_live import split_finished_games
import chess.pgn


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "oracle" / "refresh_chessbase_live.py"
_spec = importlib.util.spec_from_file_location("refresh_chessbase_live", SCRIPT)
live = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(live)

INDEX_FIXTURE = ROOT / "tests" / "b2" / "fixtures" / "chessbase_live_index.html"


def game(white: str, black: str, result: str, moves: str, rnd: str = "1.1") -> str:
    return (
        f'[Event "Test Open"]\n[Site "Nowhere"]\n[Date "2026.12.27"]\n[Round "{rnd}"]\n'
        f'[White "{white}"]\n[Black "{black}"]\n[Result "{result}"]\n\n{moves} {result}\n'
    )


G1 = game("A", "B", "1-0", "1. e4 e5 2. Nf3 Nc6")
G2 = game("C", "D", "0-1", "1. d4 d5 2. c4 e6", "1.2")
G3 = game("E", "F", "1/2-1/2", "1. c4 c5 2. Nc3 Nc6", "2.1")
G4_ONGOING = game("G", "H", "*", "1. Nf3 d5 2. g3", "2.2")


def fp(pgn: str) -> str:
    return identify_game(chess.pgn.read_game(io.StringIO(pgn))).fingerprint


def replay_page(slug: str, rnd: str = "all") -> bytes:
    return (
        f'<html><h2>{slug}</h2><div class="cbreplay" data-url='
        f'"https://liveserver.chessbase.com:6009/pgn/{slug}/{rnd}/0/.pgn"></div></html>'
    ).encode()


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, headers: dict | None = None):
        super().__init__(data)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class FakeChessBase:
    def __init__(self, tournaments: dict[str, bytes]):
        self.tournaments = tournaments  # slug -> cumulative pgn bytes
        self.calls: list[str] = []

    def index(self) -> bytes:
        links = "".join(
            f'<a href="/en/Watch?id={slug}">Watch</a><a href="/en/Replay?id={slug}">Replay</a>'
            for slug in self.tournaments
        )
        return f"<html>{links}</html>".encode()

    def __call__(self, req, timeout=None):
        url = req.full_url
        self.calls.append(url)
        if url == live.INDEX_URL:
            return FakeResponse(self.index())
        if "Replay?id=" in url:
            slug = url.split("id=", 1)[1].split("&")[0]
            return FakeResponse(replay_page(slug))
        if "liveserver" in url:
            slug = url.split("/pgn/", 1)[1].split("/")[0]
            return FakeResponse(self.tournaments[slug], {"ETag": "123"})
        raise AssertionError(url)


def make_client(fake):
    return live.ChessBaseClient(delay_sec=0, opener=fake, sleep=lambda s: None)


def run(fake, tmp_path, *extra, ingest=None):
    live.REPORTS = tmp_path / "reports"
    buf = io.StringIO()
    argv = [
        "--state-file", str(tmp_path / "state.json"),
        "--coordinator-db", str(tmp_path / "coordinator.sqlite"),
        *extra,
    ]
    with contextlib.redirect_stdout(buf):
        rc = live.main(argv, client=make_client(fake), ingest=ingest)
    return rc, buf.getvalue()


def seed_coordinator(path: Path, fingerprints: list[str]) -> None:
    from chessgrandmaster.coordinator import Coordinator

    Coordinator(path, archive_root=path.parent / "archive")
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO jobs (job_id, job_json, manifest_json, input_sha256, config_hash,"
            " identity_json, bundle_path, priority, state, registered_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "lichess-job",
                json.dumps({"tournament_id": "lichess-broadcast-x", "tournament_revision": 1,
                            "input": {"canonical_game_fingerprints": fingerprints}}),
                "{}", "a", "b", "{}", "/x", 800, "COMPLETED", "t", "t",
            ),
        )


# ---------------------------------------------------------------- discovery


def test_parse_index_fixture_lists_each_tournament_once():
    tournaments = live.parse_index(INDEX_FIXTURE.read_text(encoding="utf-8"))
    slugs = [t["slug"] for t in tournaments]
    assert len(slugs) == 17
    assert len(set(slugs)) == 17
    assert "fide-open-world-rapid-2026" in slugs
    assert "bangladesh-1st-division-league-2026" in slugs
    titles = {t["slug"]: t["index_title"] for t in tournaments}
    assert titles["fide-open-world-rapid-2026"] == "FIDE Open World Rapid 2026, Istanbul"
    assert all(t["replay_url"].startswith("https://live.chessbase.com/en/Replay?id=") for t in tournaments)


def test_cumulative_pgn_url_normalises_round_links():
    base = "https://liveserver.chessbase.com:6009/pgn/abc-2026"
    assert live.cumulative_pgn_url(f"{base}/all/0/.pgn", "abc-2026") == f"{base}/all/0/.pgn"
    assert live.cumulative_pgn_url(f"{base}/9/0/.pgn", "abc-2026") == f"{base}/all/0/.pgn"
    assert live.cumulative_pgn_url(None, "abc-2026") == f"{base}/all/0/.pgn"
    # An embedded URL for another tournament is ignored.
    assert live.cumulative_pgn_url("https://liveserver.chessbase.com:6009/pgn/zzz/all/0/.pgn", "abc-2026") == f"{base}/all/0/.pgn"


def test_client_refuses_non_chessbase_hosts():
    client = live.ChessBaseClient(delay_sec=0, opener=lambda *a, **k: None)
    with pytest.raises(live.ChessBaseError):
        client.get("https://example.com/en/")


# ---------------------------------------------------------------- dry-run


def test_dry_run_reports_without_writing(tmp_path):
    fake = FakeChessBase({"test-open-2026": (G1 + "\n" + G2 + "\n" + G4_ONGOING).encode()})
    rc, out = run(fake, tmp_path, "--dry-run")
    assert rc == 0
    summary = json.loads(out)
    assert summary["dry_run"] is True
    assert summary["tournaments_listed"] == 1
    assert summary["pgn_urls_resolved"] == 1
    row = summary["tournaments"][0]
    assert row["pgn_url"] == "https://liveserver.chessbase.com:6009/pgn/test-open-2026/all/0/.pgn"
    assert row["source_games"] == 3
    assert row["finished_games"] == 2
    assert row["unfinished_games"] == 1
    assert row["new_games"] == 2
    assert row["etag"] == "123"
    assert not (tmp_path / "state.json").exists()


def test_dry_run_counts_games_already_queued_from_lichess(tmp_path):
    seed_coordinator(tmp_path / "coordinator.sqlite", [fp(G1)])
    fake = FakeChessBase({"test-open-2026": (G1 + "\n" + G2).encode()})
    rc, out = run(fake, tmp_path, "--dry-run")
    row = json.loads(out)["tournaments"][0]
    assert rc == 0
    assert row["already_in_b1"] == 1
    assert row["new_games"] == 1


# ---------------------------------------------------------------- ingest + state


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, source_url, delta, *, priority):
        games = split_finished_games(delta)
        self.calls.append(
            {
                "url": source_url,
                "priority": priority,
                "fingerprints": sorted(fp_ for fp_, _ in live.game_fingerprints(games.games)),
            }
        )
        return {"status": "registered", "registered_jobs": ["j"]}


def test_ingest_only_new_games_and_skip_unchanged(tmp_path):
    seed_coordinator(tmp_path / "coordinator.sqlite", [fp(G1)])
    fake = FakeChessBase({"test-open-2026": (G1 + "\n" + G2 + "\n" + G4_ONGOING).encode()})
    rec = Recorder()
    rc, _ = run(fake, tmp_path, ingest=rec)
    assert rc == 0
    assert len(rec.calls) == 1
    assert rec.calls[0]["fingerprints"] == [fp(G2)]
    assert rec.calls[0]["priority"] == 650
    assert rec.calls[0]["url"] == "https://live.chessbase.com/en/Replay?id=test-open-2026"
    state = json.loads((tmp_path / "state.json").read_text())
    meta = state["tournaments"]["test-open-2026"]
    assert meta["submitted_fingerprints"] == [fp(G2)]
    assert meta["etag"] == "123"

    # Second run: identical raw PGN -> skipped entirely.
    rc, out = run(fake, tmp_path, ingest=rec)
    assert rc == 0
    assert len(rec.calls) == 1

    # Third run: file grows by round 2 (G3) and the ongoing game finishes? keep ongoing.
    fake.tournaments["test-open-2026"] = (G1 + "\n" + G2 + "\n" + G3 + "\n" + G4_ONGOING).encode()
    rc, _ = run(fake, tmp_path, ingest=rec)
    assert rc == 0
    assert len(rec.calls) == 2
    assert rec.calls[1]["fingerprints"] == [fp(G3)]


def test_changed_raw_but_same_finished_games_is_skipped(tmp_path):
    fake = FakeChessBase({"test-open-2026": (G1 + "\n" + G2).encode()})
    rec = Recorder()
    run(fake, tmp_path, ingest=rec)
    assert len(rec.calls) == 1
    # Only an ongoing game is added: raw SHA changes, finished subset does not.
    fake.tournaments["test-open-2026"] = (G1 + "\n" + G2 + "\n" + G4_ONGOING).encode()
    rc, _ = run(fake, tmp_path, ingest=rec)
    assert rc == 0
    assert len(rec.calls) == 1
    state = json.loads((tmp_path / "state.json").read_text())
    import hashlib

    assert state["tournaments"]["test-open-2026"]["raw_sha256"] == hashlib.sha256(
        fake.tournaments["test-open-2026"]
    ).hexdigest()


def test_tournament_fully_covered_by_lichess_is_not_ingested(tmp_path):
    seed_coordinator(tmp_path / "coordinator.sqlite", [fp(G1), fp(G2)])
    fake = FakeChessBase({"test-open-2026": (G1 + "\n" + G2).encode()})
    rec = Recorder()
    rc, _ = run(fake, tmp_path, ingest=rec)
    assert rc == 0
    assert rec.calls == []


def test_priority_and_cap_options(tmp_path):
    fake = FakeChessBase(
        {
            "one-2026": G1.encode(),
            "two-2026": G2.encode(),
            "three-2026": G3.encode(),
        }
    )
    rec = Recorder()
    rc, _ = run(fake, tmp_path, "--priority", "640", "--max-tournaments-per-run", "2", ingest=rec)
    assert rc == 0
    assert len(rec.calls) == 2
    assert {c["priority"] for c in rec.calls} == {640}
    # Deferred tournament is picked up next run.
    rc, _ = run(fake, tmp_path, "--max-tournaments-per-run", "2", ingest=rec)
    assert len(rec.calls) == 3


def test_failed_ingest_is_retried_next_run(tmp_path):
    fake = FakeChessBase({"test-open-2026": G1.encode()})

    def boom(*a, **k):
        raise RuntimeError("package failed")

    rc, _ = run(fake, tmp_path, ingest=boom)
    assert rc == 1
    state = json.loads((tmp_path / "state.json").read_text())
    assert "raw_sha256" not in state["tournaments"].get("test-open-2026", {})
    rec = Recorder()
    rc, _ = run(fake, tmp_path, ingest=rec)
    assert rc == 0
    assert len(rec.calls) == 1


def test_same_game_in_two_chessbase_tournaments_selected_once(tmp_path):
    fake = FakeChessBase({"one-2026": G1.encode(), "two-2026": (G1 + "\n" + G2).encode()})
    rec = Recorder()
    rc, _ = run(fake, tmp_path, ingest=rec)
    assert rc == 0
    submitted = sorted(f for c in rec.calls for f in c["fingerprints"])
    assert submitted == sorted([fp(G1), fp(G2)])


def test_wrapper_uses_separate_lock_and_log():
    text = (ROOT / "scripts" / "oracle" / "refresh_chessbase_live.sh").read_text()
    assert "locks/chessbase-live.lock" in text
    assert "logs/chessbase-live.log" in text
    assert "flock -n" in text
