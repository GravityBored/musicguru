"""Find cover art for a song that came back without any.

Shazam sometimes matches a release with no artwork. When no earlier play of the
song has a cover either, look it up by artist and title:

1. Apple's iTunes Search API (no key, fast).
2. MusicBrainz, then the Cover Art Archive's front cover for a release of the
   recording (no key; MusicBrainz is throttled to its 1 request/second limit).

Results, misses included, are cached in memory. Off with AR_COVER_LOOKUP=0.

Backfill plays that have no cover:
    python3 -m audio_recognition.cover_lookup backfill [--dry-run]
"""
import logging
import re
import threading

import requests

from . import config
from .utils.http import describe_exception, describe_response
from .enrich import _lucene_escape, _mb_throttle
from .textmatch import names_match, norm, query_name, query_title, titles_match

log = logging.getLogger("audio_recognition.cover_lookup")

ITUNES_URL = "https://itunes.apple.com/search"
MUSICBRAINZ_URL = "https://musicbrainz.org/ws/2/recording/"
CAA_FRONT = "https://coverartarchive.org/release/{}/front-500"
_TIMEOUT = 6.0

_lock = threading.Lock()
_cache: dict[str, str | None] = {}
_CACHE_MAX = 2048
_MISS = object()


def _and(s: str) -> str:
    """'You & Whose Army?' -> 'You and Whose Army?': catalogues spell it both ways."""
    return re.sub(r"\s*&\s*", " and ", s or "")


def _same_title(want: str, got: str) -> bool:
    return titles_match(want, got) or titles_match(_and(want), _and(got))


def _same_artist(want: str, got: str) -> bool:
    return names_match(want, got) or names_match(_and(want), _and(got))


def _itunes(artist: str, title: str) -> str | None:
    term = _and(f"{query_name(artist)} {query_title(title)}").strip()
    try:
        # A song many people have recorded can fill the first results with
        # other artists' versions, so ask for plenty.
        r = requests.get(ITUNES_URL, timeout=_TIMEOUT, params={
            "term": term, "media": "music", "entity": "song", "limit": 50})
        if r.status_code != 200:
            log.warning("iTunes cover search failed: %s", describe_response(r))
            return None
        results = r.json().get("results") or []
    except (requests.RequestException, ValueError) as e:
        log.warning("iTunes cover search failed: %s", describe_exception(e, _TIMEOUT))
        return None
    for res in results:
        art = res.get("artworkUrl100")
        if (art and _same_artist(artist, res.get("artistName") or "")
                and _same_title(title, res.get("trackName") or "")):
            # The 100px URL names its size; Apple serves larger sizes the same way.
            return art.replace("100x100bb", "600x600bb")
    return None


def _musicbrainz(artist: str, title: str) -> str | None:
    query = (f'recording:"{_lucene_escape(query_title(title))}" '
             f'AND artist:"{_lucene_escape(query_name(artist))}"')
    _mb_throttle()
    try:
        r = requests.get(MUSICBRAINZ_URL, timeout=_TIMEOUT,
                         params={"query": query, "fmt": "json", "limit": 10},
                         headers={"User-Agent": config.MUSICBRAINZ_USER_AGENT})
        if r.status_code != 200:
            log.warning("MusicBrainz cover search failed: %s%s", describe_response(r),
                        " (rate limit)" if r.status_code == 503 else "")
            return None
        recs = r.json().get("recordings") or []
    except (requests.RequestException, ValueError) as e:
        log.warning("MusicBrainz cover search failed: %s", describe_exception(e, _TIMEOUT))
        return None
    releases = []
    for rec in recs:
        credited = " ".join(ac.get("name") or (ac.get("artist") or {}).get("name") or ""
                            for ac in rec.get("artist-credit") or [])
        if not (_same_artist(artist, credited) and _same_title(title, rec.get("title") or "")):
            continue
        for rel in rec.get("releases") or []:
            if rel.get("id"):
                # Official albums first: their covers are the ones people know.
                rg = rel.get("release-group") or {}
                rank = (rel.get("status") != "Official", rg.get("primary-type") != "Album")
                releases.append((rank, rel["id"]))
    seen = set()
    for _rank, rid in sorted(releases):
        if rid in seen:
            continue
        seen.add(rid)
        if len(seen) > 5:
            break
        url = CAA_FRONT.format(rid)
        try:
            # The archive redirects to the image when a front cover exists.
            h = requests.head(url, timeout=_TIMEOUT, allow_redirects=False)
        except requests.RequestException as e:
            log.warning("Cover Art Archive check failed: %s", describe_exception(e, _TIMEOUT))
            continue
        if h.status_code in (301, 302, 307, 308, 200):
            return url
        if h.status_code != 404:  # 404 = this release has no front cover (routine)
            log.warning("Cover Art Archive check failed: %s", describe_response(h))
    return None


def find(artist: str, title: str) -> str | None:
    """A cover image URL for this song, or None. Blocking; call off the loop."""
    if not config.COVER_LOOKUP or not (artist and title):
        return None
    key = norm(artist) + "\0" + norm(title)
    with _lock:
        hit = _cache.get(key, _MISS)
    if hit is not _MISS:
        return hit
    url = None
    for source, fn in (("iTunes", _itunes), ("MusicBrainz", _musicbrainz)):
        url = fn(artist, title)
        if url:
            log.info("Cover for %s - %s found on %s", artist, title, source)
            break
    else:
        log.info("No cover found online for %s - %s", artist, title)
    with _lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.pop(next(iter(_cache)), None)
        _cache[key] = url
    return url


def backfill(dry_run: bool = False) -> tuple[int, int]:
    """Look up covers for songs whose plays have none. Returns (songs, plays) filled."""
    from .storage import db
    songs = filled = 0
    for title, artist in db.songs_without_cover():
        url = find(artist, title)
        if not url:
            continue
        songs += 1
        if dry_run:
            print(f"would set  {artist} - {title}  ->  {url}")
            continue
        n = db.set_song_cover(title, artist, url)
        filled += n
        print(f"set        {artist} - {title}  ({n} plays)")
    return songs, filled


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.WARNING)
    args = sys.argv[1:]
    if not args or args[0] != "backfill":
        raise SystemExit("usage: python3 -m audio_recognition.cover_lookup backfill [--dry-run]")
    dry = "--dry-run" in args
    songs, plays = backfill(dry_run=dry)
    print(f"\n{songs} song(s) {'would get' if dry else 'got'} a cover"
          + ("" if dry else f", {plays} play(s) updated"))
