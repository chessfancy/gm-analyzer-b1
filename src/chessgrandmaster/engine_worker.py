
from dataclasses import dataclass
import threading

import chess
import chess.engine

from . import lucas_eval
from .uci_telemetry import info_to_json


# Default wall-clock safety cap for one search in production runs. Normal
# depth-19 searches finish in well under a minute; a search that hits the cap
# is stopped, retried once on a cleared hash, and flagged if still capped.
DEFAULT_SEARCH_TIME_CAP_SEC = 60.0


@dataclass
class EngineResponse:
    uci: str
    cp: int
    mate: int
    depth: int
    seldepth: int
    nodes: int
    nps: int
    time_ms: int
    pv_uci: str
    source_search: str
    is_played: bool = False
    rank: int = -1
    hashfull: int | None = None
    tbhits: int | None = None
    info_json: str | None = None
    execution_id: str | None = None
    worker_id: int | None = None
    engine_session_id: str | None = None


@dataclass
class DepthSnapshot:
    source_search: str
    checkpoint_depth: int
    reported_depth: int
    uci: str
    cp: int
    mate: int
    wdl_wins: int | None
    wdl_draws: int | None
    wdl_losses: int | None
    seldepth: int
    nodes: int
    nps: int
    time_ms: int
    pv_uci: str
    hashfull: int | None = None
    tbhits: int | None = None
    info_json: str | None = None
    execution_id: str | None = None
    worker_id: int | None = None
    engine_session_id: str | None = None


@dataclass
class AnalysisResult:
    fen_before: str
    played_uci: str
    responses: list
    played_rank: int
    lucas_loss: float
    category: str
    nag: int
    second_search: bool
    depth_snapshots: list
    # Searches stopped by the per-search safety cap are retried once on a
    # cleared hash. A search that is still capped keeps its partial result
    # and is listed here as "<source_search>:<reached depth>".
    search_retries: int = 0
    capped_searches: tuple = ()

    @property
    def search_capped(self):
        return bool(self.capped_searches)

    @property
    def capped_depth(self):
        if not self.capped_searches:
            return None
        return min(int(item.rsplit(":", 1)[1]) for item in self.capped_searches)


def _sort_key(r):
    # Port of Lucas EngineResponse._orden_key()
    if r.mate > 0:
        return (2, -r.mate)

    if r.mate < 0:
        return (0, -r.mate)

    return (1, r.cp)


def _score_parts(score):
    if score.is_mate():
        return 0, score.mate()

    return score.score(), 0


class LucasEngineWorker:

    def __init__(
        self,
        engine_path,
        threads=1,
        hash_mb=256,
        multipv=1,
        depth=18,
        time_sec=0.0,
        nodes=0,
        snapshot_depths=(12, 14, 16, 18, 19),
        execution_id=None,
        worker_id=None,
        engine_session_id=None,
        archive=None,
        search_time_cap_sec=None,
        search_node_cap=None,
    ):
        self.engine_path = str(engine_path)

        self.threads = threads
        self.hash_mb = hash_mb
        self.multipv = multipv

        self.depth = depth
        self.time_sec = time_sec
        self.nodes = nodes
        self.snapshot_depths = tuple(snapshot_depths)
        self.execution_id = execution_id
        self.worker_id = worker_id
        self.engine_session_id = engine_session_id
        self.archive = archive
        # Safety caps against runaway searches. They are not search limits:
        # a search that hits one is stopped, retried once on a cleared hash,
        # and flagged if it is still capped.
        self.search_time_cap_sec = search_time_cap_sec or None
        self.search_node_cap = search_node_cap or None

        # Persistent Stockfish process.
        self.engine = chess.engine.SimpleEngine.popen_uci(
            self.engine_path
        )

        self.engine.configure({
            "Threads": self.threads,
            "Hash": self.hash_mb,
            "UCI_ShowWDL": True,
        })


    def close(self):
        if self.engine is not None:
            self.engine.quit()
            self.engine = None


    def __enter__(self):
        return self


    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


    def _limit(self, depth=None):
        kwargs = {}

        use_depth = self.depth if depth is None else depth

        if use_depth:
            kwargs["depth"] = use_depth

        if self.time_sec:
            kwargs["time"] = self.time_sec

        nodes = self.nodes
        node_cap = getattr(self, "search_node_cap", None)
        if node_cap:
            # Stockfish enforces "go nodes" exactly, which keeps a node cap
            # reproducible across machines (a wall-clock cap is not).
            nodes = min(nodes, node_cap) if nodes else node_cap

        if nodes:
            kwargs["nodes"] = nodes

        return chess.engine.Limit(**kwargs)


    def _active_snapshot_depths(self, final_depth=None):
        if final_depth is None:
            final_depth = self.depth

        return tuple(
            checkpoint
            for checkpoint in self.snapshot_depths
            if not final_depth or checkpoint <= final_depth
        )


    def _response_from_info(
        self,
        info,
        pov_color,
        source_search,
        forced_first_move=None,
    ):
        score = info["score"].pov(pov_color)

        cp, mate = _score_parts(score)

        # Lucas R6 EngineResponse.change_side():
        # after a post-move search the score is flipped back
        # to the original mover's POV.
        #
        # A terminal post-move position is reported by python-chess as
        # MateGiven, whose .mate() value is numerically 0. Lucas represents
        # that case as mate in 1 once the actual played move is prepended.
        # Preserve that distinction before applying the normal mate-distance
        # adjustment.
        if forced_first_move is not None:
            if score == chess.engine.MateGiven:
                mate = 1
            elif mate > 0:
                mate += 1

        pv = list(info.get("pv", []))

        # Search #2 starts AFTER the played move.
        # Lucas prepends the played move back onto that PV.
        if forced_first_move is not None:
            pv = [forced_first_move] + pv

        uci = pv[0].uci() if pv else ""

        return EngineResponse(
            uci=uci,
            cp=cp,
            mate=mate,
            depth=info.get("depth", 0),
            seldepth=info.get("seldepth", 0),
            nodes=info.get("nodes", 0),
            nps=info.get("nps", 0),
            time_ms=int(info.get("time", 0) * 1000),
            pv_uci=" ".join(m.uci() for m in pv),
            source_search=source_search,
            hashfull=info.get("hashfull"),
            tbhits=info.get("tbhits"),
            info_json=info_to_json(info),
        )


    def _snapshot_from_info(
        self,
        info,
        pov_color,
        source_search,
        checkpoint_depth,
        forced_first_move=None,
    ):
        response = self._response_from_info(
            info,
            pov_color,
            source_search,
            forced_first_move=forced_first_move,
        )

        wdl = info.get("wdl")

        if wdl is not None:
            wdl = wdl.pov(pov_color)

        return DepthSnapshot(
            source_search=source_search,
            checkpoint_depth=checkpoint_depth,
            reported_depth=response.depth,
            uci=response.uci,
            cp=response.cp,
            mate=response.mate,
            wdl_wins=wdl.wins if wdl is not None else None,
            wdl_draws=wdl.draws if wdl is not None else None,
            wdl_losses=wdl.losses if wdl is not None else None,
            seldepth=response.seldepth,
            nodes=response.nodes,
            nps=response.nps,
            time_ms=response.time_ms,
            pv_uci=response.pv_uci,
            hashfull=response.hashfull,
            tbhits=response.tbhits,
            info_json=response.info_json,
        )


    def _stream_search(
        self,
        board,
        pov_color,
        source_search,
        forced_first_move=None,
        search_depth=None,
        game_token=None,
        telemetry_context=None,
        search_state=None,
    ):
        latest_infos = {}
        snapshots = []
        captured_depths = set()
        active_depths = self._active_snapshot_depths(search_depth)
        archive = getattr(self, "archive", None)
        context = dict(telemetry_context or {})
        context["source_search"] = source_search

        time_cap = getattr(self, "search_time_cap_sec", None)
        watchdog_fired = threading.Event()
        watchdog = None

        if archive is not None:
            archive.write("search_start", context)

        try:
            with self.engine.analysis(
                board,
                self._limit(depth=search_depth),
                multipv=self.multipv if forced_first_move is None else 1,
                info=chess.engine.INFO_ALL,
                game=game_token,
            ) as analysis:
                if time_cap:
                    # The go command stays "go depth N": the watchdog only
                    # stops a search that runs away, so normal searches and
                    # their depth snapshots are unchanged.
                    def stop_search():
                        watchdog_fired.set()
                        analysis.stop()

                    watchdog = threading.Timer(time_cap, stop_search)
                    watchdog.daemon = True
                    watchdog.start()

                for info in analysis:
                    if archive is not None:
                        archive.write_info(context, info)

                    multipv = info.get("multipv", 1)
                    aggregate = latest_infos.setdefault(multipv, {})
                    aggregate.update(info)

                    event_depth = info.get("depth")
                    if "score" not in info or event_depth is None:
                        continue

                    if multipv != 1:
                        continue

                    snapshot_info = dict(aggregate)
                    reported_depth = event_depth

                    for checkpoint in active_depths:
                        if (
                            checkpoint not in captured_depths
                            and reported_depth >= checkpoint
                        ):
                            snapshots.append(self._snapshot_from_info(
                                snapshot_info,
                                pov_color,
                                source_search,
                                checkpoint,
                                forced_first_move=forced_first_move,
                            ))
                            captured_depths.add(checkpoint)
        finally:
            if watchdog is not None:
                watchdog.cancel()
            if archive is not None:
                archive.write("search_end", context)

        final_info = latest_infos.get(1)
        reached_depth = (final_info or {}).get("depth", 0) or 0
        target_depth = self.depth if search_depth is None else search_depth
        node_capped = bool(getattr(self, "search_node_cap", None)) and bool(
            target_depth
        )
        if target_depth:
            # A cap only matters when it cut the search short of its depth;
            # a watchdog that fires as the last iteration ends is harmless.
            capped = (
                (watchdog_fired.is_set() or node_capped)
                and reached_depth < target_depth
            )
        else:
            capped = watchdog_fired.is_set()

        if search_state is not None:
            search_state["capped"] = capped
            search_state["reached_depth"] = reached_depth

        final_checkpoint = active_depths[-1] if active_depths else None
        if (
            final_checkpoint is not None
            and final_info is not None
            and final_info.get("depth") == final_checkpoint
        ):
            finalized_snapshot = self._snapshot_from_info(
                dict(final_info),
                pov_color,
                source_search,
                final_checkpoint,
                forced_first_move=forced_first_move,
            )
            for index, snapshot in enumerate(snapshots):
                if snapshot.checkpoint_depth == final_checkpoint:
                    snapshots[index] = finalized_snapshot
                    break
            else:
                snapshots.append(finalized_snapshot)
                snapshots.sort(key=lambda snapshot: snapshot.checkpoint_depth)

        responses = [
            self._response_from_info(
                dict(latest_infos[multipv]),
                pov_color,
                source_search,
                forced_first_move=forced_first_move,
            )
            for multipv in sorted(latest_infos)
        ]

        return responses, snapshots


    def _effective_game_token(self, game_token):
        # After a capped search was retried on a cleared hash, later plies of
        # the same game keep using the retry token so that the engine is not
        # sent a second ucinewgame and normal hash reuse continues.
        alias = getattr(self, "_game_token_alias", None)
        if alias is not None and alias[0] == game_token:
            return alias[1]
        return game_token


    def _guarded_search(
        self,
        board,
        pov_color,
        source_search,
        *,
        game_token,
        caller_game_token,
        outcome,
        forced_first_move=None,
        search_depth=None,
        telemetry_context=None,
    ):
        """Run one search; retry it once on a cleared hash if it was capped.

        Returns (responses, snapshots, game_token), where game_token is the
        token the next search of this game must use.
        """

        state = {}
        responses, snapshots = self._stream_search(
            board,
            pov_color,
            source_search,
            forced_first_move=forced_first_move,
            search_depth=search_depth,
            game_token=game_token,
            telemetry_context=telemetry_context,
            search_state=state,
        )
        if not state.get("capped"):
            return responses, snapshots, game_token

        archive = getattr(self, "archive", None)
        context = dict(telemetry_context or {})
        context["source_search"] = source_search
        if archive is not None:
            archive.write("search_capped_retry", context)

        # A new game token makes python-chess send ucinewgame, which clears
        # the transposition table that caused the runaway search.
        outcome["retries"] += 1
        retry_serial = getattr(self, "_retry_serial", 0) + 1
        self._retry_serial = retry_serial
        game_token = f"{caller_game_token}:retry:{retry_serial}"
        self._game_token_alias = (caller_game_token, game_token)

        state = {}
        responses, snapshots = self._stream_search(
            board,
            pov_color,
            source_search,
            forced_first_move=forced_first_move,
            search_depth=search_depth,
            game_token=game_token,
            telemetry_context=telemetry_context,
            search_state=state,
        )
        if state.get("capped"):
            if archive is not None:
                archive.write("search_capped", context)
            outcome["capped"].append(
                f"{source_search}:{int(state.get('reached_depth') or 0)}"
            )

        return responses, snapshots, game_token


    def analyze_move(
        self,
        fen_before,
        played_uci,
        *,
        game_token=None,
        telemetry_context=None,
    ):

        if game_token is None:
            game_token = getattr(self, "_implicit_game_token", None)
            if game_token is None:
                game_token = object()
                self._implicit_game_token = game_token

        caller_game_token = game_token
        game_token = self._effective_game_token(game_token)
        outcome = {"retries": 0, "capped": []}

        board = chess.Board(fen_before)

        pov_color = board.turn

        played_move = chess.Move.from_uci(played_uci)

        if played_move not in board.legal_moves:
            raise ValueError(
                f"Illegal played move {played_uci} "
                f"for FEN {fen_before}"
            )

        # -------------------------------------------
        # SEARCH #1
        # -------------------------------------------

        responses, depth_snapshots, game_token = self._guarded_search(
            board,
            pov_color,
            "primary",
            game_token=game_token,
            caller_game_token=caller_game_token,
            outcome=outcome,
            telemetry_context=telemetry_context,
        )

        played_response = None

        for response in responses:
            if response.uci == played_uci:
                response.is_played = True
                played_response = response
                break


        # -------------------------------------------
        # SEARCH #2
        # Only if actual move was not in Search #1
        # -------------------------------------------

        second_search = False

        if played_response is None:

            board_after = board.copy()
            board_after.push(played_move)

            if board_after.is_game_over(claim_draw=False):
                # Never launch Stockfish from an already terminal position.
                # A checkmating played move is mate in one from the original
                # mover's POV. Other automatic terminal outcomes are draws.
                terminal_kind = (
                    "checkmate" if board_after.is_checkmate() else "draw"
                )
                played_response = EngineResponse(
                    uci=played_uci,
                    cp=0,
                    mate=1 if terminal_kind == "checkmate" else 0,
                    depth=0,
                    seldepth=0,
                    nodes=0,
                    nps=0,
                    time_ms=0,
                    pv_uci=played_uci,
                    source_search="post_move",
                    is_played=True,
                    info_json=info_to_json({
                        "cgm_synthetic": True,
                        "cgm_reason": "terminal_post_move",
                        "cgm_terminal": terminal_kind,
                        "depth": 0,
                        "nodes": 0,
                        "pv": [played_move],
                    }),
                )
                responses.append(played_response)
            else:
                second_search = True

                second_depth = self.depth

                if (
                    not self.depth
                    and not self.nodes
                    and responses
                    and responses[0].depth > 1
                ):
                    second_depth = responses[0].depth - 1

                (
                    post_move_responses,
                    post_move_snapshots,
                    game_token,
                ) = self._guarded_search(
                    board_after,
                    pov_color,
                    "post_move",
                    forced_first_move=played_move,
                    search_depth=second_depth,
                    game_token=game_token,
                    caller_game_token=caller_game_token,
                    outcome=outcome,
                    telemetry_context=telemetry_context,
                )

                played_response = post_move_responses[0]

                played_response.is_played = True

                responses.append(played_response)
                depth_snapshots.extend(post_move_snapshots)


        # -------------------------------------------
        # Lucas orders all responses again
        # -------------------------------------------

        responses.sort(
            key=_sort_key,
            reverse=True
        )

        for rank, response in enumerate(responses):
            response.rank = rank

        context = telemetry_context or {}
        for response in responses:
            response.execution_id = context.get(
                "execution_id",
                getattr(self, "execution_id", None),
            )
            response.worker_id = context.get(
                "worker_id",
                getattr(self, "worker_id", None),
            )
            response.engine_session_id = context.get(
                "engine_session_id",
                getattr(self, "engine_session_id", None),
            )

        for snapshot in depth_snapshots:
            snapshot.execution_id = context.get(
                "execution_id",
                getattr(self, "execution_id", None),
            )
            snapshot.worker_id = context.get(
                "worker_id",
                getattr(self, "worker_id", None),
            )
            snapshot.engine_session_id = context.get(
                "engine_session_id",
                getattr(self, "engine_session_id", None),
            )


        played_rank = next(
            r.rank
            for r in responses
            if r.is_played
        )

        best = responses[0]
        played = responses[played_rank]


        # -------------------------------------------
        # Lucas classification
        # -------------------------------------------

        loss, category, nag = lucas_eval.classify(
            best_cp=best.cp,
            best_mate=best.mate,
            played_cp=played.cp,
            played_mate=played.mate,
        )


        return AnalysisResult(
            fen_before=fen_before,
            played_uci=played_uci,
            responses=responses,
            played_rank=played_rank,
            lucas_loss=loss,
            category=category,
            nag=nag,
            second_search=second_search,
            depth_snapshots=depth_snapshots,
            search_retries=outcome["retries"],
            capped_searches=tuple(outcome["capped"]),
        )
