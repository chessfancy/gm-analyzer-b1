"""ChessBase Live (live.chessbase.com) public OTB broadcast source adapter.

ChessBase Live publishes each broadcast tournament as a cumulative PGN on its
live server, e.g.
``https://liveserver.chessbase.com:6009/pgn/<slug>/all/0/.pgn``.  The public
replay page ``https://live.chessbase.com/en/Replay?id=<TournamentId>`` embeds
that URL in ``data-url``.  Per-round replay pages (``&rnd=N``) embed the
per-round file ``/pgn/<slug>/N/0/.pgn``; the watch page embeds the latest
round.  For a tournament page this adapter always resolves to the cumulative
``all`` file unless a per-round replay page or liveserver URL is supplied.

Live files also contain games that are still being played (``[Result "*"]``)
and may contain header-only pairings.  B1's canonicalizer accepts both, so the
adapter removes them before the PGN reaches the registry: only finished games
with moves are stored.
"""

from __future__ import annotations

from dataclasses import dataclass
import html as html_lib
import io
from pathlib import Path
import re
import tempfile
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote, urlparse

import chess.pgn

from ._common import (
    ResponseSnapshot,
    approved_url,
    fetch_body,
    make_opener,
    object_text,
    stream_download,
)
from .base import NoUsablePgnError, SourceDescriptor, SourceRef


PROVIDER = "chessbase-live"
USER_AGENT = "ChessGrandmaster acquisition/1.0"
LIVE_HOST = "live.chessbase.com"
SERVER_HOST = "liveserver.chessbase.com"
APPROVED_HOSTS = frozenset({LIVE_HOST, SERVER_HOST})
FINISHED_RESULTS = frozenset({"1-0", "0-1", "1/2-1/2"})

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_PAGE_PATH_RE = re.compile(r"^/(?:[a-z]{2}/)?(replay|watch)/?$", re.IGNORECASE)
_PGN_PATH_RE = re.compile(
    r"^/pgn/(?P<slug>[^/]+)/(?P<round>all|\d+)/(?P<anno>\d+)/(?:[^/]*\.pgn)?$",
    re.IGNORECASE,
)
_DATA_URL_RE = re.compile(r"""data-url\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_PGN_LINK_RE = re.compile(
    r"""https?://liveserver\.chessbase\.com(?::\d+)?/pgn/[^"'\s<>]+""",
    re.IGNORECASE,
)
_TITLE_RE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class ChessBaseReference:
    """Parsed ChessBase Live reference."""

    slug: str  # lowercase tournament id
    kind: str  # "page" or "pgn"
    round: str  # "all" or a round number
    anno: str
    source_url: str

    @property
    def external_id(self) -> str:
        if self.round == "all":
            return self.slug
        return f"{self.slug}/round:{self.round}"


def all_pgn_url(slug: str) -> str:
    return f"https://{SERVER_HOST}:6009/pgn/{slug}/all/0/.pgn"


def round_pgn_url(slug: str, rnd: str, anno: str = "0") -> str:
    return f"https://{SERVER_HOST}:6009/pgn/{slug}/{rnd}/{anno}/.pgn"


def _slug(value: str) -> str | None:
    value = unquote(value).strip().casefold()
    if not value or not _SLUG_RE.fullmatch(value):
        return None
    return value


def parse_chessbase_reference(url: str) -> ChessBaseReference | None:
    """Parse a live.chessbase.com page URL or a liveserver PGN URL."""
    if not isinstance(url, str) or not url.strip():
        return None
    url = url.strip()
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").casefold().rstrip(".")
    except ValueError:
        return None
    if parsed.scheme.casefold() not in {"http", "https"}:
        return None
    if host == LIVE_HOST:
        if not _PAGE_PATH_RE.fullmatch(parsed.path or ""):
            return None
        query = parse_qs(parsed.query, keep_blank_values=True)
        ids = query.get("id") or query.get("ID") or []
        slug = _slug(ids[0]) if ids else None
        if slug is None:
            return None
        rnds = query.get("rnd") or []
        rnd = rnds[0].strip() if rnds and rnds[0].strip().isdigit() else "all"
        if rnd != "all":
            rnd = str(int(rnd))
        return ChessBaseReference(slug, "page", rnd, "0", url)
    if host == SERVER_HOST:
        match = _PGN_PATH_RE.fullmatch(parsed.path or "")
        if match is None:
            return None
        slug = _slug(match.group("slug"))
        if slug is None:
            return None
        rnd = match.group("round").casefold()
        if rnd != "all":
            rnd = str(int(rnd))
        return ChessBaseReference(slug, "pgn", rnd, match.group("anno"), url)
    return None


def extract_pgn_url(page_html: str) -> str | None:
    """Return the liveserver PGN URL embedded in a Replay/Watch page."""
    match = _DATA_URL_RE.search(page_html)
    candidates = [html_lib.unescape(match.group(1))] if match else []
    candidates.extend(html_lib.unescape(m) for m in _PGN_LINK_RE.findall(page_html))
    for candidate in candidates:
        ref = parse_chessbase_reference(candidate.strip())
        if ref is not None and ref.kind == "pgn":
            return candidate.strip()
    return None


def extract_title(page_html: str) -> str | None:
    match = _TITLE_RE.search(page_html)
    if not match:
        return None
    title = html_lib.unescape(_TAG_RE.sub("", match.group(1)))
    title = " ".join(title.split())
    return title or None


def decode_pgn_bytes(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


@dataclass
class FinishedFilterResult:
    pgn_text: str
    games: list[chess.pgn.Game]
    source_games: int
    unfinished_games: int
    empty_games: int
    invalid_games: int

    @property
    def finished_games(self) -> int:
        return len(self.games)


def split_finished_games(raw: bytes) -> FinishedFilterResult:
    """Keep only finished games (decisive/draw result) that contain moves."""
    stream = io.StringIO(decode_pgn_bytes(raw))
    kept: list[chess.pgn.Game] = []
    texts: list[str] = []
    source = unfinished = empty = invalid = 0
    while True:
        game = chess.pgn.read_game(stream)
        if game is None:
            break
        source += 1
        if game.errors:
            invalid += 1
            continue
        result = (game.headers.get("Result") or "*").strip()
        if result not in FINISHED_RESULTS:
            unfinished += 1
            continue
        if not any(True for _ in game.mainline_moves()):
            empty += 1
            continue
        kept.append(game)
        # A fresh exporter per game: StringExporter accumulates across accept() calls.
        exporter = chess.pgn.StringExporter(
            headers=True, variations=False, comments=False, columns=None
        )
        texts.append(game.accept(exporter).strip())
    pgn_text = ("\n\n".join(texts) + "\n") if texts else ""
    return FinishedFilterResult(pgn_text, kept, source, unfinished, empty, invalid)


class ChessBaseLiveAdapter:
    """Acquire public ChessBase Live tournament PGNs (finished games only)."""

    provider = PROVIDER

    def __init__(
        self,
        timeout_sec: float = 60.0,
        opener: Any = None,
        *,
        session: Any = None,
        allowed_hosts: Iterable[str] | None = None,
        finished_only: bool = True,
    ) -> None:
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive")
        self.timeout_sec = float(timeout_sec)
        self.allowed_hosts = set(allowed_hosts or APPROVED_HOSTS)
        self.finished_only = bool(finished_only)
        self.opener, self.cookie_jar = make_opener(opener, session)
        self._pages: dict[str, tuple[str | None, str | None]] = {}
        self.last_download_filename: str | None = None
        self.last_download_content_type: str | None = None
        self.last_download_status: int | None = None
        self.last_download_byte_count: int | None = None
        self.last_filter: dict[str, int] | None = None
        self.last_pgn_url: str | None = None

    # -- URL handling -----------------------------------------------------

    def _parse(self, url: str, description: str) -> ChessBaseReference:
        approved_url(url, self.allowed_hosts, description)
        ref = parse_chessbase_reference(url)
        if ref is None:
            raise ValueError(
                f"{description} is not a ChessBase Live replay/watch page or PGN URL"
            )
        return ref

    def _replay_page_url(self, ref: ChessBaseReference) -> str:
        url = f"https://{LIVE_HOST}/en/Replay?id={ref.slug}"
        if ref.round != "all":
            url += f"&rnd={ref.round}"
        return url

    def _page_info(self, ref: ChessBaseReference) -> tuple[str | None, str | None]:
        key = f"{ref.slug}/{ref.round}"
        if key not in self._pages:
            fetched = fetch_body(
                self.opener,
                self._replay_page_url(ref),
                timeout=self.timeout_sec,
                allowed_hosts=self.allowed_hosts,
                user_agent=USER_AGENT,
                provider="ChessBase Live",
            )
            page = object_text(fetched.body)
            self._pages[key] = (extract_pgn_url(page), extract_title(page))
        return self._pages[key]

    def resolve_pgn_url(self, ref: ChessBaseReference) -> str:
        if ref.kind == "pgn":
            return ref.source_url
        embedded, _title = self._page_info(ref)
        if embedded:
            embedded_ref = parse_chessbase_reference(embedded)
            if embedded_ref is not None and embedded_ref.slug == ref.slug:
                if ref.round == "all" and embedded_ref.round != "all":
                    return all_pgn_url(ref.slug)
                return embedded
        if ref.round == "all":
            return all_pgn_url(ref.slug)
        return round_pgn_url(ref.slug, ref.round, ref.anno)

    # -- SourceAdapter ----------------------------------------------------

    def discover(self, query: str) -> list[SourceRef]:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("ChessBase Live discovery requires a URL")
        ref = self._parse(query.strip(), "ChessBase Live source URL")
        return [SourceRef(PROVIDER, ref.external_id, ref.source_url)]

    def _validate_ref(self, ref: SourceRef) -> ChessBaseReference:
        if not isinstance(ref, SourceRef):
            raise TypeError("ref must be a SourceRef")
        if ref.provider != PROVIDER:
            raise ValueError("source ref provider is not chessbase-live")
        parsed = self._parse(ref.source_url, "ChessBase Live source URL")
        if parsed.external_id != ref.external_id:
            raise ValueError(
                "ChessBase Live source URL identity does not match source ref"
            )
        return parsed

    def describe(self, ref: SourceRef) -> SourceDescriptor:
        parsed = self._validate_ref(ref)
        pgn_url = self.resolve_pgn_url(parsed)
        title = None
        try:
            _embedded, title = self._page_info(parsed)
        except RuntimeError:
            title = None
        return SourceDescriptor(
            ref=ref,
            title=title,
            pgn_url=pgn_url,
            event_country_hint=None,
            time_control_hint=None,
            is_otb_hint=True,
        )

    def download_pgn(self, ref: SourceRef, destination: Path) -> Path:
        parsed = self._validate_ref(ref)
        pgn_url = self.resolve_pgn_url(parsed)
        approved_url(pgn_url, self.allowed_hosts, "ChessBase Live PGN URL")
        destination = Path(destination)
        with tempfile.TemporaryDirectory(prefix="chessbase-live-") as tmp:
            raw_path = Path(tmp) / "download.pgn"
            snapshot: ResponseSnapshot = stream_download(
                self.opener,
                pgn_url,
                raw_path,
                timeout=self.timeout_sec,
                allowed_hosts=set(self.allowed_hosts),
                user_agent=USER_AGENT,
                provider="ChessBase Live",
            )
            raw = raw_path.read_bytes()
        self.last_download_filename = (
            snapshot.filename or (parsed.slug + ".pgn")
        )
        self.last_download_content_type = snapshot.content_type
        self.last_download_status = snapshot.status
        self.last_download_byte_count = snapshot.byte_count
        self.last_pgn_url = pgn_url
        destination.parent.mkdir(parents=True, exist_ok=True)
        if self.finished_only:
            filtered = split_finished_games(raw)
            self.last_filter = {
                "source_games": filtered.source_games,
                "finished_games": filtered.finished_games,
                "unfinished_games": filtered.unfinished_games,
                "empty_games": filtered.empty_games,
                "invalid_games": filtered.invalid_games,
            }
            if not filtered.games:
                raise NoUsablePgnError()
            destination.write_text(filtered.pgn_text, encoding="utf-8")
        else:
            destination.write_bytes(raw)
        return destination


__all__ = [
    "APPROVED_HOSTS",
    "ChessBaseLiveAdapter",
    "ChessBaseReference",
    "FinishedFilterResult",
    "PROVIDER",
    "all_pgn_url",
    "extract_pgn_url",
    "extract_title",
    "parse_chessbase_reference",
    "round_pgn_url",
    "split_finished_games",
]
