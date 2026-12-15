import threading

import chess
import chess.engine

from chessgrandmaster.engine_worker import LucasEngineWorker


START = chess.STARTING_FEN


def _info(depth, cp=20, pv=("e2e4", "e7e5")):
    return {
        "depth": depth,
        "seldepth": depth,
        "multipv": 1,
        "score": chess.engine.PovScore(chess.engine.Cp(cp), chess.WHITE),
        "nodes": depth * 1000,
        "nps": 1000,
        "time": 0.01,
        "pv": [chess.Move.from_uci(uci) for uci in pv],
    }


class HangingAnalysis:
    """Yields its infos, then (if hanging) blocks until stop() is called."""

    def __init__(self, infos, hang):
        self.infos = infos
        self.hang = hang
        self.stopped = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return None

    def stop(self):
        self.stopped.set()

    def __iter__(self):
        yield from self.infos
        if self.hang:
            assert self.stopped.wait(5), "watchdog never stopped the search"


class ScriptedEngine:
    def __init__(self, searches):
        self.searches = list(searches)
        self.calls = []

    def analysis(self, board, limit, **kwargs):
        self.calls.append((limit, kwargs.get("game")))
        infos, hang = self.searches.pop(0)
        return HangingAnalysis(infos, hang)


def _worker(searches, *, time_cap=0.05, node_cap=None, depth=19):
    worker = object.__new__(LucasEngineWorker)
    worker.engine = ScriptedEngine(searches)
    worker.depth = depth
    worker.time_sec = 0.0
    worker.nodes = 0
    worker.multipv = 1
    worker.snapshot_depths = (12, 14, 16, 18, 19)
    worker.search_time_cap_sec = time_cap
    worker.search_node_cap = node_cap
    return worker


FULL = [_info(d) for d in range(1, 20)]
STUCK = [_info(d) for d in range(1, 15)]
AFTER_E4 = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1"
FULL_E5 = [_info(d, pv=("e7e5", "g1f3")) for d in range(1, 20)]
STUCK_E5 = [_info(d, pv=("e7e5", "g1f3")) for d in range(1, 15)]


def test_normal_search_keeps_depth_only_go_command_and_is_not_flagged():
    worker = _worker([(FULL, False)])

    result = worker.analyze_move(START, "e2e4", game_token="game-1")

    limit, token = worker.engine.calls[0]
    assert limit.depth == 19 and limit.time is None and limit.nodes is None
    assert token == "game-1"
    assert result.search_retries == 0
    assert result.capped_searches == ()
    assert not result.search_capped
    assert [s.checkpoint_depth for s in result.depth_snapshots] == [12, 14, 16, 18, 19]


def test_capped_search_is_retried_once_on_a_cleared_hash():
    worker = _worker([(STUCK, True), (FULL, False), (FULL_E5, False)])

    result = worker.analyze_move(START, "e2e4", game_token="game-1")

    (_, first), (_, retry) = worker.engine.calls
    assert first == "game-1"
    # A new game token makes python-chess send ucinewgame (clears the hash).
    assert retry != first and retry.startswith("game-1:retry:")
    assert result.search_retries == 1
    assert result.capped_searches == ()
    assert result.responses[0].depth == 19

    # Later plies of the same game keep the retry token: no second clear.
    worker.analyze_move(AFTER_E4, "e7e5", game_token="game-1")
    assert worker.engine.calls[2][1] == retry


def test_still_capped_search_keeps_partial_result_and_flags_reached_depth():
    worker = _worker([(STUCK, True), (STUCK, True)])

    result = worker.analyze_move(START, "e2e4", game_token="game-1")

    assert result.search_retries == 1
    assert result.capped_searches == ("primary:14",)
    assert result.search_capped and result.capped_depth == 14
    assert result.responses[0].depth == 14
    assert [s.checkpoint_depth for s in result.depth_snapshots] == [12, 14]


def test_second_capped_retry_in_a_game_gets_a_new_token():
    worker = _worker(
        [(STUCK, True), (FULL, False), (STUCK_E5, True), (FULL_E5, False)]
    )

    worker.analyze_move(START, "e2e4", game_token="game-1")
    worker.analyze_move(AFTER_E4, "e7e5", game_token="game-1")

    tokens = [token for _, token in worker.engine.calls]
    assert tokens[0] == "game-1"
    assert tokens[2] == tokens[1]
    assert tokens[3] not in tokens[:3]


def test_node_cap_is_engine_enforced_and_short_search_is_flagged():
    worker = _worker(
        [(STUCK, False), (STUCK, False)], time_cap=None, node_cap=5_000_000
    )

    result = worker.analyze_move(START, "e2e4", game_token="game-1")

    limit, _ = worker.engine.calls[0]
    assert limit.depth == 19 and limit.nodes == 5_000_000
    assert result.search_retries == 1
    assert result.capped_searches == ("primary:14",)


def test_watchdog_firing_after_target_depth_is_not_a_cap():
    # The search reached depth 19 before it was stopped: nothing is retried.
    worker = _worker([(FULL, True)])

    result = worker.analyze_move(START, "e2e4", game_token="game-1")

    assert len(worker.engine.calls) == 1
    assert result.search_retries == 0 and result.capped_searches == ()
