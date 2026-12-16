from __future__ import annotations

import json

import pytest

from chessgrandmaster.coordinator.legality import (
    InvalidJobPgnError,
    check_job_bundle_pgn,
    check_pgn_text,
)


GAME = '[Event "a"]\n\n1. e4 e5 2. Nf3 Nc6 *\n\n'


def test_valid_pgn_returns_counts():
    assert check_pgn_text(GAME * 2, expected_games=2, expected_plies=8) == {
        "games": 2,
        "plies": 8,
        "skipped_empty_games": 0,
        "analyzed_games": 2,
    }


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[Event "a"]\n\n1. e4 e5 2. Ke3 *\n', "game 1: PGN parse error"),
        ('[Event "a"]\n\n1. e4 -- 2. d4 *\n', "null move"),
        ('[Event "a"]\n\n*\n', "no analyzable games"),
        ('[Event "a"]\n[Variant "Atomic"]\n\n1. e4 *\n', "unsupported variant"),
        ('[Event "a"]\n[SetUp "1"]\n[FEN "8/8/8/8/8/8/8/8 w - - 0 1"]\n\n*\n', "game 1"),
        ("", "PGN contains no games"),
    ],
)
def test_bad_pgn_is_rejected_with_a_reason(text, message):
    with pytest.raises(InvalidJobPgnError, match=message):
        check_pgn_text(text)


def test_illegal_move_in_second_game_names_game_and_ply():
    bad = GAME + '[Event "b"]\n\n1. d4 d5 2. Qxd5 *\n'
    with pytest.raises(InvalidJobPgnError, match=r"game 2"):
        check_pgn_text(bad)


def test_counts_must_match_the_job_manifest():
    with pytest.raises(InvalidJobPgnError, match="job expects 5"):
        check_pgn_text(GAME, expected_plies=5)
    with pytest.raises(InvalidJobPgnError, match="job expects 3"):
        check_pgn_text(GAME, expected_games=3)


def test_bundle_check_reads_job_json_counts(tmp_path):
    (tmp_path / "input.pgn").write_text(GAME, encoding="utf-8")
    (tmp_path / "job.json").write_text(
        json.dumps({"input": {"games": 1, "plies": 4}}), encoding="utf-8"
    )
    assert check_job_bundle_pgn(tmp_path) == {
        "games": 1,
        "plies": 4,
        "skipped_empty_games": 0,
        "analyzed_games": 1,
    }

    (tmp_path / "input.pgn").write_bytes(b"\xff\xfe")
    with pytest.raises(InvalidJobPgnError, match="not UTF-8"):
        check_job_bundle_pgn(tmp_path)


EMPTY = '[Event "empty"]\n[White "A"]\n[Black "B"]\n[Result "*"]\n\n*\n\n'


def test_empty_game_is_skipped_with_a_warning(capsys):
    # job.json counts every game in the PGN, empty ones included.
    result = check_pgn_text(GAME + EMPTY + GAME, expected_games=3, expected_plies=8)
    assert result == {
        "games": 3,
        "plies": 8,
        "skipped_empty_games": 1,
        "analyzed_games": 2,
    }
    err = capsys.readouterr().err
    assert "WARNING: game 2 has no moves; skipped" in err


def test_empty_game_still_counts_toward_expected_games():
    with pytest.raises(InvalidJobPgnError, match="job expects 3"):
        check_pgn_text(GAME + EMPTY, expected_games=3)


def test_job_with_only_empty_games_is_rejected():
    with pytest.raises(InvalidJobPgnError, match="all 2 game"):
        check_pgn_text(EMPTY * 2)


@pytest.mark.parametrize(
    "text",
    [
        '[Event "e"]\n[Variant "Atomic"]\n\n*\n\n',
        '[Event "e"]\n[SetUp "1"]\n[FEN "8/8/8/8/8/8/8/8 w - - 0 1"]\n\n*\n\n',
    ],
)
def test_empty_game_with_bad_variant_or_fen_still_rejects(text):
    with pytest.raises(InvalidJobPgnError):
        check_pgn_text(GAME + text)


def test_null_move_next_to_empty_game_still_rejects():
    with pytest.raises(InvalidJobPgnError, match="null move"):
        check_pgn_text(EMPTY + GAME + '[Event "n"]\n\n1. e4 -- 2. d4 *\n')
