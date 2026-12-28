"""Unit tests for the ChessBase Live source adapter (no network)."""

from __future__ import annotations

import io
from pathlib import Path

import chess.pgn
import pytest

from chessgrandmaster.b2.cli_acquire import build_adapters
from chessgrandmaster.b2.sources.base import NoUsablePgnError
from chessgrandmaster.b2.sources.chessbase_live import (
    ChessBaseLiveAdapter,
    all_pgn_url,
    extract_pgn_url,
    parse_chessbase_reference,
    split_finished_games,
)


class FakeResponse(io.BytesIO):
    status = 200
    headers = {"Content-Type": "text/html"}

    def __init__(self, data: bytes, url: str, content_type: str = "text/html"):
        super().__init__(data)
        self._url = url
        self.headers = {"Content-Type": content_type}

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class FakeOpener:
    def __init__(self, routes: dict[str, bytes]):
        self.routes = routes
        self.calls: list[str] = []

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.calls.append(url)
        if url not in self.routes:
            raise AssertionError(f"unexpected URL {url}")
        body = self.routes[url]
        ctype = "application/x-chess-pgn" if "liveserver" in url else "text/html"
        return FakeResponse(body, url, ctype)


def game(white: str, black: str, result: str, moves: str, rnd: str = "1.1") -> str:
    return (
        f'[Event "Test Open"]\n[Site "Nowhere"]\n[Date "2026.12.27"]\n[Round "{rnd}"]\n'
        f'[White "{white}"]\n[Black "{black}"]\n[Result "{result}"]\n\n{moves} {result}\n'
    )


PGN = "\n".join(
    [
        game("A", "B", "1-0", "1. e4 e5 2. Nf3"),
        game("C", "D", "0-1", "1. d4 d5", "1.2"),
        game("E", "F", "*", "1. c4 c5 2. Nc3", "1.3"),  # still being played
        game("G", "H", "1/2-1/2", "", "1.4"),  # finished but no moves
        game("I", "J", "1/2-1/2", "1. Nf3 Nf6", "1.5"),
    ]
).encode()

REPLAY = (
    b'<html><h2>Test Open 2026, Nowhere</h2><div class="cbreplay" '
    b'data-url="https://liveserver.chessbase.com:6009/pgn/test-open-2026/all/0/.pgn"></div></html>'
)
ROUND_REPLAY = (
    b'<html><h2>Round 2 of Test Open 2026</h2><div class="cbreplay" '
    b'data-url="https://liveserver.chessbase.com:6009/pgn/test-open-2026/2/0/.pgn"></div></html>'
)


def count_games(path: Path) -> list[chess.pgn.Game]:
    stream = io.StringIO(path.read_text(encoding="utf-8"))
    games = []
    while True:
        g = chess.pgn.read_game(stream)
        if g is None:
            return games
        games.append(g)


def test_registered_in_cli_adapters():
    adapters = build_adapters()
    assert isinstance(adapters["chessbase-live"], ChessBaseLiveAdapter)


@pytest.mark.parametrize(
    "url, slug, rnd, external",
    [
        ("https://live.chessbase.com/en/Replay?id=FIDE-Open-World-Rapid-2026", "fide-open-world-rapid-2026", "all", "fide-open-world-rapid-2026"),
        ("https://live.chessbase.com/en/Watch?id=FIDE-Women-World-Rapid-2026", "fide-women-world-rapid-2026", "all", "fide-women-world-rapid-2026"),
        ("https://live.chessbase.com/de/Replay?id=DVM-U10-2026", "dvm-u10-2026", "all", "dvm-u10-2026"),
        ("https://live.chessbase.com/en/Replay?id=fide-open-world-rapid-2026&rnd=3&anno=False", "fide-open-world-rapid-2026", "3", "fide-open-world-rapid-2026/round:3"),
        ("https://liveserver.chessbase.com:6009/pgn/fide-open-world-rapid-2026/all/0/.pgn", "fide-open-world-rapid-2026", "all", "fide-open-world-rapid-2026"),
        ("https://liveserver.chessbase.com:6009/pgn/fide-open-world-rapid-2026/3/0/.pgn", "fide-open-world-rapid-2026", "3", "fide-open-world-rapid-2026/round:3"),
    ],
)
def test_parse_references(url, slug, rnd, external):
    ref = parse_chessbase_reference(url)
    assert ref is not None
    assert (ref.slug, ref.round, ref.external_id) == (slug, rnd, external)


@pytest.mark.parametrize(
    "url",
    [
        "https://live.chessbase.com/en/",
        "https://live.chessbase.com/en/CrossTable?id=abc",
        "https://live.chessbase.com/en/Replay",
        "https://liveserver.chessbase.com:6009/other/abc/all/0/.pgn",
        "https://lichess.org/broadcast/x/y",
        "ftp://live.chessbase.com/en/Replay?id=abc",
    ],
)
def test_parse_rejects_other_urls(url):
    assert parse_chessbase_reference(url) is None


def test_discover_rejects_unapproved_hosts():
    adapter = ChessBaseLiveAdapter(opener=FakeOpener({}))
    for url in (
        "https://evil.example/en/Replay?id=test-open-2026",
        "https://lichess.org/en/Replay?id=test-open-2026",
        "https://liveserver.chessbase.com.evil.example/pgn/x/all/0/.pgn",
    ):
        with pytest.raises(ValueError):
            adapter.discover(url)


def test_extract_pgn_url_from_replay_page():
    assert extract_pgn_url(REPLAY.decode()) == all_pgn_url("test-open-2026")
    assert extract_pgn_url("<html>no pgn</html>") is None
    evil = '<div data-url="https://evil.example/pgn/x/all/0/.pgn"></div>'
    assert extract_pgn_url(evil) is None


def test_split_finished_games_drops_ongoing_and_empty():
    result = split_finished_games(PGN)
    assert result.source_games == 5
    assert result.finished_games == 3
    assert result.unfinished_games == 1
    assert result.empty_games == 1
    assert result.pgn_text.count("[Event ") == 3
    assert '[White "E"]' not in result.pgn_text
    assert '[White "G"]' not in result.pgn_text


def test_download_from_replay_url_filters_unfinished(tmp_path):
    opener = FakeOpener(
        {
            "https://live.chessbase.com/en/Replay?id=test-open-2026": REPLAY,
            all_pgn_url("test-open-2026"): PGN,
        }
    )
    adapter = ChessBaseLiveAdapter(opener=opener)
    ref = adapter.discover("https://live.chessbase.com/en/Replay?id=Test-Open-2026")[0]
    assert ref.provider == "chessbase-live"
    descriptor = adapter.describe(ref)
    assert descriptor.pgn_url == all_pgn_url("test-open-2026")
    assert descriptor.title == "Test Open 2026, Nowhere"
    assert descriptor.is_otb_hint is True
    dest = adapter.download_pgn(ref, tmp_path / "out.pgn")
    games = count_games(dest)
    assert len(games) == 3
    assert all(g.headers["Result"] != "*" for g in games)
    assert adapter.last_filter["unfinished_games"] == 1


def test_watch_url_resolves_to_cumulative_file(tmp_path):
    opener = FakeOpener(
        {
            "https://live.chessbase.com/en/Replay?id=test-open-2026": REPLAY,
            all_pgn_url("test-open-2026"): PGN,
        }
    )
    adapter = ChessBaseLiveAdapter(opener=opener)
    ref = adapter.discover("https://live.chessbase.com/en/Watch?id=Test-Open-2026")[0]
    assert adapter.describe(ref).pgn_url == all_pgn_url("test-open-2026")


def test_round_replay_keeps_round_file(tmp_path):
    round_url = "https://liveserver.chessbase.com:6009/pgn/test-open-2026/2/0/.pgn"
    opener = FakeOpener(
        {
            "https://live.chessbase.com/en/Replay?id=test-open-2026&rnd=2": ROUND_REPLAY,
            round_url: PGN,
        }
    )
    adapter = ChessBaseLiveAdapter(opener=opener)
    ref = adapter.discover(
        "https://live.chessbase.com/en/Replay?id=test-open-2026&rnd=2"
    )[0]
    assert ref.external_id == "test-open-2026/round:2"
    assert adapter.describe(ref).pgn_url == round_url


def test_direct_liveserver_url(tmp_path):
    opener = FakeOpener(
        {
            "https://live.chessbase.com/en/Replay?id=test-open-2026": REPLAY,
            all_pgn_url("test-open-2026"): PGN,
        }
    )
    adapter = ChessBaseLiveAdapter(opener=opener)
    ref = adapter.discover(all_pgn_url("test-open-2026"))[0]
    dest = adapter.download_pgn(ref, tmp_path / "direct.pgn")
    assert len(count_games(dest)) == 3


def test_download_with_only_unfinished_games_is_unusable(tmp_path):
    ongoing = game("E", "F", "*", "1. c4 c5").encode()
    opener = FakeOpener({all_pgn_url("test-open-2026"): ongoing})
    adapter = ChessBaseLiveAdapter(opener=opener)
    ref = adapter.discover(all_pgn_url("test-open-2026"))[0]
    with pytest.raises(NoUsablePgnError):
        adapter.download_pgn(ref, tmp_path / "none.pgn")


def test_ref_identity_mismatch_rejected():
    from chessgrandmaster.b2.sources.base import SourceRef

    adapter = ChessBaseLiveAdapter(opener=FakeOpener({}))
    bad = SourceRef("chessbase-live", "other-slug", all_pgn_url("test-open-2026"))
    with pytest.raises(ValueError):
        adapter.describe(bad)
