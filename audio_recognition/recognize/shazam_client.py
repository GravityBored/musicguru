import asyncio
import logging
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass

from aiohttp_retry import ExponentialRetry
from shazamio import RateLimited, Shazam
from shazamio.client import HTTPClient
from shazamio.converter import Converter
from shazamio.misc import ShazamUrl

from .. import config
from ..utils.http import redact

log = logging.getLogger("audio_recognition.recognize")

_PARENS = re.compile(r"\(.*?\)|\[.*?\]")
_NONALNUM = re.compile(r"[^0-9a-z]+")


def _key_norm(s: str) -> str:
    """Fold accents, drop parentheticals/punctuation, lowercase -- so
    'Song (2011 Remaster)' and 'Song' collapse to one vote key."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return _NONALNUM.sub("", _PARENS.sub("", s.lower()))

# Shazam rate-limits each device route of its tag endpoint separately
# (.../discovery/v5/<lang>/<country>/{iphone|android|web}/-/tag/...): measured
# 2026-12-08, the iphone route accepted 3 requests a minute while android and
# web still accepted. shazamio 0.6 picked a route at random per request, which
# spread our one-request-per-segment load across all three; 0.9 always uses
# iphone, which put it all on one route's allowance. So rotate the routes, and
# on a 429 pause only that route and try the next one with the same signature.
_ROUTES = ("iphone", "android", "web")

# A route that answers HTTP 429 is paused for _BACKOFF_MIN seconds, doubling on
# each 429 in a row up to _BACKOFF_MAX, and reset when it next accepts.
_BACKOFF_MIN = 30.0
_BACKOFF_MAX = 300.0
_route_backoff = {r: 0.0 for r in _ROUTES}
_route_paused_until = {r: 0.0 for r in _ROUTES}
_next_route = 0


class _RoutedShazam(Shazam):
    async def send_on_route(self, sig, route: str) -> dict:
        """shazamio 0.9's send_recognize_request_v2, with the route chosen by us
        instead of fixed to iphone."""
        data = Converter.data_search(sig.timezone, sig.signature.uri,
                                     sig.signature.samples, sig.timestamp)
        return await self.http_client.request(
            "POST",
            ShazamUrl.SEARCH_FROM_FILE.format(
                language=self.language,
                device=route,
                endpoint_country=self.endpoint_country,
                uuid_1=str(uuid.uuid4()).upper(),
                uuid_2=str(uuid.uuid4()).upper(),
            ),
            headers=self.headers(),
            json=data,
        )


_client: _RoutedShazam | None = None


def _get_client() -> _RoutedShazam:
    global _client
    if _client is None:
        # shazamio's default client retries 429 up to 20 times with exponential
        # backoff. Under a rate limit that sends several more requests per
        # segment (keeping us over the limit), and our SHAZAM_TIMEOUT fires
        # before RateLimited is ever raised, so every 429 was logged as a
        # timeout. Retry a server error (5xx) once; never retry 429.
        retry = ExponentialRetry(attempts=2, statuses=set(), retry_all_server_errors=True)
        _client = _RoutedShazam(http_client=HTTPClient(retry_options=retry))
    return _client


@dataclass
class Track:
    key: str | None
    title: str
    artist: str
    album: str | None
    genre: str | None
    duration: int | None  # seconds
    cover_url: str | None

    @property
    def ident(self) -> str:
        return f"{self.title} \u2013 {self.artist}"

    @property
    def match_key(self) -> str:
        """Key the EMA vote on a normalized identity so a remaster, a live take,
        and a 'feat.' spelling variant don't split the vote and stall the lock.
        Display still uses the raw title/artist off this Track."""
        return f"{_key_norm(self.title)}\u0000{_key_norm(self.artist)}"


def _section_metadata(raw: dict) -> dict:
    """Flatten sections[type=SONG].metadata (a list of {title,text}) into a dict."""
    out = {}
    for section in raw.get("sections") or []:
        if section.get("type") == "SONG":
            for item in section.get("metadata") or []:
                title = item.get("title")
                if title:
                    out[title] = item.get("text")
    return out


def parse_track(raw: dict) -> Track:
    """Pull the fields the DB actually has columns for.

    The old pipeline passed None for album and genre and called
    raw.get('duration'), which never exists at the top level of a recognize()
    payload. Result: three permanently NULL columns, a blank Album/Genre in the
    UI, a trivia lookup for album=undefined, and '#EXTINF:None' in every M3U.
    """
    meta = _section_metadata(raw)
    genres = raw.get("genres") or {}

    duration = None
    for candidate in (meta.get("Duration"), raw.get("duration")):
        if candidate is None:
            continue
        try:
            if isinstance(candidate, str) and ":" in candidate:  # "3:47"
                mins, _, secs = candidate.partition(":")
                duration = int(mins) * 60 + int(secs)
            else:
                duration = int(candidate)
            break
        except (TypeError, ValueError):
            continue

    return Track(
        key=raw.get("key"),
        title=raw.get("title") or "Unknown",
        artist=raw.get("subtitle") or "Unknown",
        album=meta.get("Album"),
        genre=genres.get("primary"),
        duration=duration,
        cover_url=(raw.get("images") or {}).get("coverart"),
    )


async def recognize(audio_path: str) -> Track | None:
    """Run Shazam recognition on the given file. Returns None if unrecognized
    -- or without asking at all while every route is paused after a 429."""
    global _next_route
    now = time.monotonic()
    order = [_ROUTES[(_next_route + i) % len(_ROUTES)] for i in range(len(_ROUTES))]
    _next_route = (_next_route + 1) % len(_ROUTES)
    routes = [r for r in order if now >= _route_paused_until[r]]
    if not routes:
        return None

    client = _get_client()
    try:
        sig = await client.core_recognizer.recognize_path(value=audio_path)
    except Exception as e:
        log.warning("Shazam fingerprint failed: %s", redact(f"{type(e).__name__}: {e}"))
        return None

    res = None
    for route in routes:
        try:
            res = await asyncio.wait_for(client.send_on_route(sig, route),
                                         timeout=config.SHAZAM_TIMEOUT)
        except asyncio.TimeoutError:
            log.warning("Shazam (%s route): no response within %.1f s (timeout)",
                        route, config.SHAZAM_TIMEOUT)
            return None
        except RateLimited:
            b = _route_backoff[route]
            b = min(_BACKOFF_MAX, b * 2) if b else _BACKOFF_MIN
            _route_backoff[route] = b
            _route_paused_until[route] = time.monotonic() + b
            log.warning("Shazam %s route rate limited (HTTP 429); pausing that route for %.0f s",
                        route, b)
            continue  # same signature, next route
        except Exception as e:
            # e.g. FailedDecodeJson carries the HTTP status and the start of the body.
            log.warning("Shazam (%s route) request failed: %s", route,
                        redact(f"{type(e).__name__}: {e}"))
            return None
        if _route_backoff[route]:
            log.info("Shazam %s route accepting requests again", route)
            _route_backoff[route] = 0.0
        break
    else:
        return None  # every open route answered 429

    raw = (res or {}).get("track")
    if not raw:
        log.debug("No match")
        return None

    track = parse_track(raw)
    log.info(
        "Shazam: %s - %s [album=%s genre=%s dur=%s]",
        track.title, track.artist, track.album, track.genre, track.duration,
    )
    return track
