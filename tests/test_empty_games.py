from __future__ import annotations

import sqlite3

from chessgrandmaster.production_pipeline import import_pgn


GAME = '[Event "a"]\n[White "W"]\n[Black "B"]\n[Result "*"]\n\n1. e4 e5 2. Nf3 Nc6 *\n\n'
EMPTY = '[Event "empty"]\n[White "A"]\n[Black "C"]\n[Result "*"]\n\n*\n\n'


def test_import_keeps_empty_game_and_counts_it_as_skipped(tmp_path, capsys):
    pgn = tmp_path / "input.pgn"
    pgn.write_text(GAME + EMPTY + GAME, encoding="utf-8")
    db = tmp_path / "analysis.sqlite"

    imported = import_pgn(pgn, db)

    assert imported["games"] == 3
    assert imported["moves"] == 8
    assert imported["skipped_empty_games"] == 1
    assert "WARNING: 1 game(s) without moves skipped: game 2" in capsys.readouterr().out

    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT g.source_game_index, COUNT(m.id) FROM games g "
        "LEFT JOIN moves m ON m.game_id = g.id GROUP BY g.id ORDER BY 1"
    ).fetchall()
    con.close()
    assert rows == [(1, 4), (2, 0), (3, 4)]

    # Resuming from the existing database reports the same skipped count.
    again = import_pgn(pgn, db)
    assert again["existing"] is True
    assert again["skipped_empty_games"] == 1


def test_import_without_empty_games_reports_zero(tmp_path):
    pgn = tmp_path / "input.pgn"
    pgn.write_text(GAME, encoding="utf-8")
    imported = import_pgn(pgn, tmp_path / "analysis.sqlite")
    assert imported["skipped_empty_games"] == 0
