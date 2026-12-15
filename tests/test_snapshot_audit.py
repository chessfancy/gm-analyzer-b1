import sqlite3

import pytest

from chessgrandmaster import production_pipeline
from chessgrandmaster.production_pipeline import snapshot_audit


ensure_schema = production_pipeline.ensure_schema


EXPECTED_DEPTHS = (12, 14, 16, 18, 19)


def _fixture(
    tmp_path,
    *,
    missing_primary=(),
    missing_post=(),
    final_mismatch=False,
    final_depth=19,
    snapshot_depths=EXPECTED_DEPTHS,
    primary_rank=0,
):
    db_path = tmp_path / "analysis.sqlite"
    ensure_schema(db_path)

    con = sqlite3.connect(db_path)
    source_id = con.execute(
        "INSERT INTO source_files(filename, sha256) VALUES (?, ?)",
        ("game.pgn", "source-sha"),
    ).lastrowid
    game_id = con.execute(
        """
        INSERT INTO games(
            source_file_id, source_game_index, initial_fen, headers_json
        ) VALUES (?, ?, ?, ?)
        """,
        (source_id, 1, "start-fen", "{}"),
    ).lastrowid
    move_id = con.execute(
        """
        INSERT INTO moves(
            game_id, ply, uci, san, fen_before, fen_after
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (game_id, 1, "e2e4", "e4", "start-fen", "after-fen"),
    ).lastrowid
    run_id = con.execute(
        "INSERT INTO analysis_runs(config_json) VALUES (?)", ("{}",)
    ).lastrowid
    analysis_id = con.execute(
        """
        INSERT INTO move_analysis(run_id, move_id, status)
        VALUES (?, ?, 'completed')
        """,
        (run_id, move_id),
    ).lastrowid

    for depth in snapshot_depths:
        if depth not in missing_primary:
            con.execute(
                """
                INSERT INTO engine_depth_snapshots(
                    analysis_id, source_search, checkpoint_depth,
                    reported_depth, uci, cp, mate, pv_uci
                ) VALUES (?, 'primary', ?, ?, ?, ?, ?, ?)
                """,
                (analysis_id, depth, depth, "e2e4", 25, 0, "e2e4 e7e5"),
            )

    con.execute(
        """
        INSERT INTO engine_responses(
        analysis_id, rank, source_search, uci, cp, mate, depth, pv_uci
        ) VALUES (?, ?, 'primary', ?, ?, ?, ?, ?)
        """,
        (
            analysis_id,
            primary_rank,
            "e2e4",
            25 if not final_mismatch else 30,
            0,
            final_depth,
            "e2e4 e7e5",
        ),
    )

    if missing_post is not None:
        for depth in snapshot_depths:
            if depth not in missing_post:
                con.execute(
                    """
                    INSERT INTO engine_depth_snapshots(
                        analysis_id, source_search, checkpoint_depth,
                        reported_depth, uci, cp, mate, pv_uci
                    ) VALUES (?, 'post_move', ?, ?, ?, ?, ?, ?)
                    """,
                    (analysis_id, depth, depth, "e2e4", 10, 0, "e2e4 e7e5"),
                )
        con.execute(
            """
            INSERT INTO engine_responses(
                analysis_id, rank, source_search, uci, cp, mate, depth, pv_uci
            ) VALUES (?, 0, 'post_move', 'e2e4', 10, 0, ?, 'e2e4 e7e5')
            """,
            (analysis_id, final_depth),
        )

    con.commit()
    con.close()
    return db_path, run_id


def test_snapshot_audit_complete_primary_set_has_zero_missing(tmp_path, capsys):
    db_path, run_id = _fixture(tmp_path)

    audit = snapshot_audit(db_path, run_id, EXPECTED_DEPTHS)

    assert audit["primary_missing"] == 0
    assert audit["post_move_missing"] == 0
    assert audit["final_mismatches"] == 0
    assert "DEPTH SNAPSHOT AUDIT" in capsys.readouterr().out


def test_snapshot_audit_exempts_terminal_post_move_from_checkpoints(tmp_path):
    terminal_fen = "4R3/6pp/1k6/1p2p3/2n5/8/4q1PP/K2r4 w - - 6 38"
    db_path, run_id = _fixture(
        tmp_path,
        missing_post=set(EXPECTED_DEPTHS),
        final_depth=0,
    )

    con = sqlite3.connect(db_path)
    con.execute(
        "UPDATE moves SET fen_after=?",
        (terminal_fen,),
    )
    con.commit()
    con.close()

    audit = snapshot_audit(db_path, run_id, EXPECTED_DEPTHS)

    assert audit["post_move_analyses"] == 1
    assert audit["post_move_terminal_analyses"] == 1
    assert audit["post_move_expected"] == 0
    assert audit["post_move_present"] == 0
    assert audit["post_move_missing"] == 0


def test_snapshot_audit_reports_one_missing_post_move_checkpoint(tmp_path):
    db_path, run_id = _fixture(tmp_path, missing_post={16})

    audit = snapshot_audit(db_path, run_id, EXPECTED_DEPTHS)

    assert audit["primary_missing"] == 0
    assert audit["post_move_missing"] == 1


def test_snapshot_audit_reports_missing_primary_checkpoint(tmp_path):
    db_path, run_id = _fixture(tmp_path, missing_primary={14})

    audit = snapshot_audit(db_path, run_id, EXPECTED_DEPTHS)

    assert audit["primary_missing"] == 1


def test_snapshot_audit_reports_final_primary_mismatch(tmp_path):
    db_path, run_id = _fixture(tmp_path, final_mismatch=True)

    audit = snapshot_audit(db_path, run_id, EXPECTED_DEPTHS)

    assert audit["final_mismatches"] == 1


def test_snapshot_audit_selects_primary_by_source_search_not_global_rank(tmp_path):
    db_path, run_id = _fixture(tmp_path, primary_rank=1)

    audit = snapshot_audit(db_path, run_id, EXPECTED_DEPTHS)

    assert audit["final_response_missing"] == 0
    assert audit["final_checked"] == 1
    assert audit["final_mismatches"] == 0


def test_snapshot_audit_low_final_depth_without_active_checkpoint_passes(tmp_path):
    db_path, run_id = _fixture(
        tmp_path,
        missing_post=None,
        final_depth=8,
        snapshot_depths=(),
    )

    audit = snapshot_audit(db_path, run_id, ())

    assert audit["primary_missing"] == 0
    assert audit["post_move_missing"] == 0
    assert audit["final_snapshot_missing"] == 0
    assert audit["final_mismatches"] == 0


def test_run_pipeline_rejects_incomplete_snapshot_audit(tmp_path, monkeypatch):
    pgn_path = tmp_path / "input.pgn"
    pgn_path.write_text(
        '[Event "Synthetic"]\n\n1. e4 *\n',
        encoding="utf-8",
    )

    class FakeAnalyzer:
        def __init__(self, *args, **kwargs):
            self._statuses = iter((
                {"total": 1, "completed": 0, "failed": 0, "pending": 1},
                {"total": 1, "completed": 1, "failed": 0, "pending": 0},
            ))

        def status(self, run_id):
            return next(self._statuses)

        def analyze(self, run_id):
            return {"completed": 1, "failed": 0}

    monkeypatch.setattr(production_pipeline, "TournamentAnalyzer", FakeAnalyzer)
    monkeypatch.setattr(
        production_pipeline,
        "resolve_engine_binary",
        lambda value=None: tmp_path / "stockfish",
    )
    monkeypatch.setattr(
        production_pipeline,
        "verify_engine_binary",
        lambda path: {"label": "synthetic", "output_tag": "synthetic"},
    )
    monkeypatch.setattr(
        production_pipeline,
        "find_or_create_run",
        lambda *args, **kwargs: (1, True),
    )
    monkeypatch.setattr(
        production_pipeline,
        "resource_summary",
        lambda *args, **kwargs: {
            "sample_count": 0,
            "configured_hash_total_bytes": 0,
            "peak_stockfish_rss_bytes": 0,
            "peak_cgm_process_tree_rss_bytes": 0,
            "peak_cgroup_memory_current_bytes": 0,
            "cgroup_memory_max_bytes": 0,
            "minimum_mem_available_bytes": 0,
            "max_stockfish_process_count": 0,
        },
    )
    monkeypatch.setattr(
        production_pipeline,
        "database_audit",
        lambda *args, **kwargs: {
            "completed": 1,
            "responses": 1,
            "second_searches": 0,
            "bad_nags": 0,
            "categories": {},
        },
    )
    monkeypatch.setattr(
        production_pipeline,
        "snapshot_audit",
        lambda *args, **kwargs: {
            "primary_missing": 1,
            "post_move_missing": 0,
            "final_mismatches": 0,
        },
    )

    with pytest.raises(RuntimeError, match="Depth snapshot audit"):
        production_pipeline.run_pipeline(
            pgn_path,
            root=tmp_path / "cgm",
            engine_binary=tmp_path / "stockfish",
        )


def _run_pipeline_with_execution_audit(tmp_path, monkeypatch, execution_report):
    pgn_path = tmp_path / "input.pgn"
    pgn_path.write_text(
        '[Event "Synthetic"]\n\n1. e4 *\n',
        encoding="utf-8",
    )

    class FakeAnalyzer:
        def __init__(self, *args, **kwargs):
            self._statuses = iter((
                {"total": 1, "completed": 0, "failed": 0, "pending": 1},
                {"total": 1, "completed": 1, "failed": 0, "pending": 0},
            ))

        def status(self, run_id):
            return next(self._statuses)

        def analyze(self, run_id):
            return {
                "completed": 1,
                "failed": 0,
                "pending_start": 1,
                "execution_id": "exec-current",
            }

    monkeypatch.setattr(production_pipeline, "TournamentAnalyzer", FakeAnalyzer)
    monkeypatch.setattr(
        production_pipeline,
        "resolve_engine_binary",
        lambda value=None: tmp_path / "stockfish",
    )
    monkeypatch.setattr(
        production_pipeline,
        "verify_engine_binary",
        lambda path: {"label": "synthetic", "output_tag": "synthetic"},
    )
    monkeypatch.setattr(
        production_pipeline,
        "find_or_create_run",
        lambda *args, **kwargs: (1, True),
    )
    monkeypatch.setattr(
        production_pipeline,
        "resource_summary",
        lambda *args, **kwargs: {
            "sample_count": 0,
            "configured_hash_total_bytes": 0,
            "peak_stockfish_rss_bytes": 0,
            "peak_cgm_process_tree_rss_bytes": 0,
            "peak_cgroup_memory_current_bytes": 0,
            "cgroup_memory_max_bytes": 0,
            "minimum_mem_available_bytes": 0,
            "max_stockfish_process_count": 0,
        },
    )
    monkeypatch.setattr(
        production_pipeline,
        "execution_audit",
        lambda *args, **kwargs: execution_report,
    )
    monkeypatch.setattr(
        production_pipeline,
        "database_audit",
        lambda *args, **kwargs: {
            "completed": 1,
            "responses": 1,
            "second_searches": 0,
            "bad_nags": 0,
            "categories": {},
        },
    )
    monkeypatch.setattr(
        production_pipeline,
        "snapshot_audit",
        lambda *args, **kwargs: {
            "primary_missing": 0,
            "post_move_missing": 0,
            "final_response_missing": 0,
            "final_mismatches": 0,
        },
    )

    production_pipeline.run_pipeline(
        pgn_path,
        root=tmp_path / "cgm",
        engine_binary=tmp_path / "stockfish",
    )


def _valid_execution_report(**overrides):
    report = {
        "execution_id": "exec-current",
        "workers_used": 2,
        "engine_sessions": 2,
        "analyzed_games": 1,
        "affinity_violations": 0,
        "uci_archive_files": 2,
        "archived_info_event_count": 10,
        "uci_archives_not_closed": 0,
        "uci_archives_not_persisted": 0,
        "engine_responses_info_json_missing": 0,
        "final_response_info_json_missing": 0,
        "snapshots_info_json_missing": 0,
        "snapshots_hashfull_available": 1,
        "snapshots_tbhits_available": 1,
    }
    report.update(overrides)
    return report


def test_run_pipeline_rejects_execution_affinity_violation(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="Execution affinity audit"):
        _run_pipeline_with_execution_audit(
            tmp_path,
            monkeypatch,
            _valid_execution_report(affinity_violations=1),
        )


def test_run_pipeline_rejects_missing_engine_response_info_json(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="engine response info_json"):
        _run_pipeline_with_execution_audit(
            tmp_path,
            monkeypatch,
            _valid_execution_report(
                engine_responses_info_json_missing=1,
                final_response_info_json_missing=1,
            ),
        )


def test_run_pipeline_rejects_incomplete_worker_archives(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="UCI archive audit"):
        _run_pipeline_with_execution_audit(
            tmp_path,
            monkeypatch,
            _valid_execution_report(uci_archive_files=1),
        )



def _mark_capped(db_path, capped_searches, retries=1):
    con = sqlite3.connect(db_path)
    con.execute(
        """
        UPDATE move_analysis
        SET search_retries=?, search_capped=1, capped_searches=?,
            capped_depth=?
        """,
        (retries, capped_searches, int(capped_searches.rsplit(":", 1)[1])),
    )
    con.commit()
    con.close()


def test_snapshot_audit_accepts_capped_primary_up_to_reached_depth(tmp_path):
    db_path, run_id = _fixture(
        tmp_path,
        missing_primary={16, 18, 19},
        final_depth=14,
        final_mismatch=True,
    )
    _mark_capped(db_path, "primary:14")

    audit = snapshot_audit(db_path, run_id, EXPECTED_DEPTHS)

    assert audit["primary_missing"] == 0
    assert audit["final_mismatches"] == 0
    assert audit["capped_searches"] == 1
    assert audit["capped_checkpoints_exempt"] == 3
    assert audit["final_capped_skipped"] == 1


def test_snapshot_audit_still_requires_checkpoints_below_capped_depth(tmp_path):
    db_path, run_id = _fixture(
        tmp_path,
        missing_primary={12, 16, 18, 19},
        final_depth=14,
    )
    _mark_capped(db_path, "primary:14")

    audit = snapshot_audit(db_path, run_id, EXPECTED_DEPTHS)

    assert audit["primary_missing"] == 1


def test_snapshot_audit_capped_post_move_is_exempt_only_for_post_move(tmp_path):
    db_path, run_id = _fixture(tmp_path, missing_post={18, 19})
    _mark_capped(db_path, "post_move:16")

    audit = snapshot_audit(db_path, run_id, EXPECTED_DEPTHS)

    assert audit["post_move_missing"] == 0
    assert audit["primary_missing"] == 0
    assert audit["final_mismatches"] == 0
    assert audit["final_capped_skipped"] == 0


def test_database_audit_counts_capped_and_retried_moves(tmp_path):
    db_path, run_id = _fixture(tmp_path)
    _mark_capped(db_path, "primary:14", retries=1)

    audit = production_pipeline.database_audit(db_path, run_id)

    assert audit["completed"] == 1
    assert audit["failed"] == 0
    assert audit["search_capped"] == 1
    assert audit["search_retried"] == 1


def test_analyzer_persists_and_resets_search_outcome(tmp_path):
    from chessgrandmaster.analyzer import TournamentAnalyzer

    db_path, run_id = _fixture(tmp_path)
    con = sqlite3.connect(db_path)
    move_id = con.execute("SELECT id FROM moves").fetchone()[0]
    con.close()
    analyzer = TournamentAnalyzer(db_path, tmp_path / "stockfish")
    result = {
        "ok": True,
        "move_id": move_id,
        "played_rank": 0,
        "lucas_loss": 0.0,
        "category": "NO_RATING",
        "nag": 0,
        "responses": [],
        "depth_snapshots": [],
        "search_retries": 2,
        "capped_searches": ["primary:14", "post_move:15"],
    }

    assert analyzer._write_results(run_id, [result]) == (1, 0)
    con = sqlite3.connect(db_path)
    row = con.execute(
        "SELECT status, search_retries, search_capped, capped_searches, capped_depth"
        " FROM move_analysis"
    ).fetchone()
    assert row == ("completed", 2, 1, "primary:14,post_move:15", 14)
    con.close()

    # An illegal move still fails the position, and clears the cap outcome.
    failed = {"ok": False, "move_id": move_id, "error": "ValueError('Illegal played move')"}
    assert analyzer._write_results(run_id, [failed]) == (0, 1)
    con = sqlite3.connect(db_path)
    row = con.execute(
        "SELECT status, search_retries, search_capped, capped_searches, capped_depth"
        " FROM move_analysis"
    ).fetchone()
    assert row == ("failed", 0, 0, None, None)
    con.close()
    assert production_pipeline.database_audit(db_path, run_id)["failed"] == 1


def test_ensure_schema_adds_search_outcome_columns_to_existing_db(tmp_path):
    db_path = tmp_path / "legacy.sqlite"
    con = sqlite3.connect(db_path)
    con.execute(
        """
        CREATE TABLE move_analysis (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            move_id INTEGER NOT NULL,
            status TEXT,
            played_response_rank INTEGER,
            lucas_eval_loss REAL,
            category TEXT,
            nag INTEGER,
            started_at TEXT,
            finished_at TEXT,
            UNIQUE(run_id, move_id)
        )
        """
    )
    con.execute("INSERT INTO move_analysis(run_id, move_id, status) VALUES (1, 1, 'completed')")
    con.commit()
    con.close()

    ensure_schema(db_path)

    con = sqlite3.connect(db_path)
    row = con.execute(
        "SELECT search_retries, search_capped, capped_searches, capped_depth FROM move_analysis"
    ).fetchone()
    con.close()
    assert row == (0, 0, None, None)

