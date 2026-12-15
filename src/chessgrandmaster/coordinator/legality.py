"""Cheap pre-dispatch check that a job PGN replays legally with python-chess.

A job whose PGN cannot be parsed or replayed would only fail later on a worker
(or, worse, keep being retried).  Replaying a shard costs a few milliseconds,
so dispatchers run this before uploading a job anywhere.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import chess
import chess.pgn


class InvalidJobPgnError(ValueError):
    """The job PGN cannot be analyzed as-is; the reason names game and ply."""


def check_pgn_text(
    text: str,
    *,
    expected_games: int | None = None,
    expected_plies: int | None = None,
) -> dict[str, int]:
    """Replay every game and return its counts, or raise InvalidJobPgnError.

    Rejects parser errors, non-standard variants, invalid start positions,
    null or illegal moves, games without moves, and game/ply totals that do
    not match the job manifest.
    """

    stream = io.StringIO(text)
    games = 0
    plies = 0
    while True:
        game = chess.pgn.read_game(stream)
        if game is None:
            break
        games += 1
        where = f"game {games}"
        if game.errors:
            raise InvalidJobPgnError(f"{where}: PGN parse error: {game.errors[0]!r}")
        variant = game.headers.get("Variant", "")
        if variant and variant.lower() not in ("standard", "chess"):
            raise InvalidJobPgnError(f"{where}: unsupported variant {variant!r}")
        board = game.board()
        if not board.is_valid():
            raise InvalidJobPgnError(f"{where}: invalid start position {board.fen()!r}")
        game_plies = 0
        for move in game.mainline_moves():
            game_plies += 1
            if not move:
                raise InvalidJobPgnError(f"{where} ply {game_plies}: null move")
            if move not in board.legal_moves:
                raise InvalidJobPgnError(
                    f"{where} ply {game_plies}: illegal move {move.uci()} in {board.fen()!r}"
                )
            board.push(move)
        if game_plies == 0:
            raise InvalidJobPgnError(f"{where}: game has no moves")
        plies += game_plies

    if games == 0:
        raise InvalidJobPgnError("PGN contains no games")
    if expected_games is not None and games != int(expected_games):
        raise InvalidJobPgnError(f"PGN has {games} games, job expects {expected_games}")
    if expected_plies is not None and plies != int(expected_plies):
        raise InvalidJobPgnError(f"PGN has {plies} plies, job expects {expected_plies}")
    return {"games": games, "plies": plies}


def check_job_bundle_pgn(bundle: str | Path, job_json: dict | None = None) -> dict[str, int]:
    """Check input.pgn of a job bundle against the counts in its job.json."""

    root = Path(bundle)
    if job_json is None:
        job_json = json.loads((root / "job.json").read_text(encoding="utf-8"))
    expected = dict(job_json.get("input") or {})
    try:
        text = (root / "input.pgn").read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidJobPgnError(f"input.pgn is not UTF-8: {exc}") from exc
    return check_pgn_text(
        text,
        expected_games=expected.get("games"),
        expected_plies=expected.get("plies"),
    )


__all__ = ["InvalidJobPgnError", "check_job_bundle_pgn", "check_pgn_text"]
