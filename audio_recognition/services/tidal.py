"""Create a Tidal playlist from recognized tracks, via the unofficial tidalapi.

Tidal has no developer-app registration; it uses a device login. Authorize once
from the Pi:

    python -m audio_recognition.services.tidal login

It prints a link.tidal.com URL -- open it, approve, and the session is cached to
AR_TIDAL_TOKEN_CACHE and refreshed automatically afterward. Then the console's
"Create Tidal playlist" button works.

    python -m audio_recognition.services.tidal "Pink Floyd" "Time"   # search test
"""
import datetime
import json
import logging
import os
import time
import re
import unicodedata

from .. import config
from ..utils.http import describe_exception, describe_response

log = logging.getLogger("audio_recognition.tidal")

_session = None
_pending = None   # in-progress web device login: {"session","future","link"}
_last_problem = None   # last login problem logged, so a repeat isn't re-logged


def _login_problem(msg: str) -> None:
    """Log a Tidal login problem once, not on every connectivity check."""
    global _last_problem
    if msg != _last_problem:
        log.warning("Tidal: %s. Reconnect Tidal on the Config page.", msg)
        _last_problem = msg


def configured() -> bool:
    # Tidal needs no developer app or API key -- it's usable whenever the
    # library is installed. "Configured" just means available; the real gate is
    # whether you've connected (authorized) it.
    try:
        import tidalapi  # noqa: F401
        return True
    except Exception:
        return False


from ..textmatch import (norm as _norm, query_title as _clean,
                         query_name as _cleanname, titles_match, names_match)


def _write_tokens(data: dict) -> None:
    """Write the token file atomically, so a crash mid-write can't leave a
    half-written file that loses the login."""
    d = os.path.dirname(config.TIDAL_TOKEN_CACHE)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = config.TIDAL_TOKEN_CACHE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, config.TIDAL_TOKEN_CACHE)


def _save(session) -> None:
    exp = session.expiry_time
    _write_tokens({
        "token_type": session.token_type,
        "access_token": session.access_token,
        "refresh_token": session.refresh_token,
        "expiry_time": exp.isoformat() if isinstance(exp, datetime.datetime) else None,
        "is_pkce": bool(getattr(session, "is_pkce", False)),
    })


def _watch_tokens(s) -> None:
    """Save every login Tidal hands out, the moment it hands it out.

    Tidal's access token lasts about 4 hours. tidalapi renews it by itself in
    memory (on any 401) with the refresh token, but (0.7.6) keeps only the new
    access token: a new refresh token in the same answer is dropped. And the
    token file used to be written only at startup. So after the first renewal
    the file held an expired access token plus a refresh token Tidal may already
    have retired, and the next restart -- every code update -- found Tidal
    disconnected. This hook sees each answer from Tidal's token endpoint, keeps
    any new refresh token, and writes the file straight away.
    """
    def hook(r, *args, **kwargs):
        if "oauth2/token" not in (r.url or ""):
            return
        s._last_token_response = r
        if not r.ok:
            return
        try:
            j = r.json()
        except ValueError:
            return
        if "access_token" not in j:
            return
        first = not s.refresh_token
        new_rt = j.get("refresh_token")
        rotated = bool(new_rt) and not first and new_rt != s.refresh_token
        if new_rt:
            s.refresh_token = new_rt
        exp = datetime.datetime.utcnow() + datetime.timedelta(seconds=int(j.get("expires_in") or 0))
        try:
            _write_tokens({
                "token_type": j.get("token_type") or s.token_type,
                "access_token": j["access_token"],
                "refresh_token": s.refresh_token,
                "expiry_time": exp.isoformat(),
                "is_pkce": bool(getattr(s, "is_pkce", False)),
            })
        except OSError as e:
            log.warning("Tidal: could not save the renewed login to %s: %s",
                        config.TIDAL_TOKEN_CACHE, e)
            return
        if not first:
            log.info("Tidal: login renewed and saved%s",
                     " (Tidal issued a new refresh token)" if rotated else "")

    s.request_session.hooks["response"].append(hook)


def _load_session():
    """Return a logged-in tidalapi Session from the cached token, refreshing the
    access token with the stored refresh token when it has expired. Only returns
    None if there's no usable token at all."""
    global _session, _last_problem
    if _session is not None:
        return _session
    if not configured() or not os.path.exists(config.TIDAL_TOKEN_CACHE):
        return None
    try:
        import tidalapi
        with open(config.TIDAL_TOKEN_CACHE) as f:
            data = json.load(f)
        exp = data.get("expiry_time")
        exp = datetime.datetime.fromisoformat(exp) if exp else None
        s = tidalapi.Session()
        _watch_tokens(s)
        s.load_oauth_session(
            data["token_type"], data["access_token"], data.get("refresh_token"),
            exp, data.get("is_pkce", False),
        )
        if not s.check_login():
            # Access token expired -> refresh with the long-lived refresh token
            # so the user never has to re-authorize by hand.
            rt = data.get("refresh_token")
            if not rt:
                _login_problem("the saved login has expired and has no refresh token")
                return None
            if not (s.token_refresh(rt) and s.check_login()):
                _login_problem("the saved login could not be renewed")
                return None
        if _last_problem:
            log.info("Tidal: connected again")
            _last_problem = None
        _session = s
        _save(s)   # persist the (possibly refreshed) access token + expiry
        return s
    except Exception as e:
        # tidalapi turns any refusal from Tidal's login server into a bare
        # "Authentication failed"; the hook kept Tidal's actual answer.
        r = getattr(locals().get("s"), "_last_token_response", None)
        if r is not None and not r.ok:
            _login_problem(f"Tidal refused to renew the saved login ({describe_response(r)})")
        else:
            _login_problem(f"could not load the saved login ({describe_exception(e)})")
    return None


def _normalize_url(u: str) -> str:
    u = (u or "").strip()
    return u if u.startswith("http") else ("https://" + u if u else "")


def begin_login() -> dict | None:
    """Start a device-code login for the web UI. Returns the link + code to show
    the user; a background thread polls Tidal until they approve."""
    if not configured():
        return None
    global _pending
    _pending = None      # never reuse a previous (possibly expired) code
    try:
        import tidalapi
        s = tidalapi.Session()
        _watch_tokens(s)
        link, future = s.login_oauth()
        # Device codes are short-lived (~5 min). Track the deadline so a stale
        # code is never shown -- that's what produced "the device code you
        # entered has expired".
        ttl = int(getattr(link, "expires_in", 300) or 300)
        _pending = {"session": s, "future": future, "link": link,
                    "expires_at": time.time() + ttl}
        return {"url": _normalize_url(link.verification_uri_complete),
                "code": link.user_code, "expires_in": ttl}
    except Exception as e:
        log.warning("Tidal begin_login failed: %s", e)
        return None


def login_status() -> dict:
    """Poll target for the web login: reports pending / connected, saving the
    token once the user approves in their browser."""
    global _pending, _session
    if not _pending:
        return {"pending": False, "connected": connected()}
    s, future, link = _pending["session"], _pending["future"], _pending["link"]
    if future.done():
        try:
            future.result()
        except Exception as e:
            log.debug("Tidal login future: %s", e)
        if s.check_login():
            _session = s
            _save(s)
            _pending = None
            return {"pending": False, "connected": True}
        _pending = None
        return {"pending": False, "connected": False,
                "error": "Login wasn't approved before the code expired."}
    if time.time() >= _pending.get("expires_at", 0):
        # Code timed out without approval -> get a new one immediately, so the
        # screen always shows a code that still works.
        log.info("Tidal device code expired; issuing a fresh one")
        _pending = None
        fresh = begin_login()
        if fresh:
            return {"pending": True, "connected": False, "refreshed": True,
                    "url": fresh["url"], "code": fresh["code"],
                    "expires_in": fresh["expires_in"]}
        return {"pending": False, "connected": False,
                "error": "The code expired and a new one couldn't be requested."}
    return {"pending": True, "connected": False,
            "url": _normalize_url(link.verification_uri_complete),
            "code": link.user_code,
            "expires_in": max(0, int(_pending["expires_at"] - time.time()))}


def connected() -> bool:
    return _load_session() is not None


def authorize() -> bool:
    """One-time interactive device login (CLI). Prints a URL to approve."""
    try:
        import tidalapi
        s = tidalapi.Session()
        _watch_tokens(s)
        s.login_oauth_simple()   # blocks, prints the link.tidal.com URL
        if s.check_login():
            _save(s)
            return True
    except Exception as e:
        log.warning("Tidal authorize failed: %s", e)
    return False


def _tracks_from(results):
    tracks = getattr(results, "tracks", None)
    if tracks is None and isinstance(results, dict):
        tracks = results.get("tracks")
    return tracks or []


def search_id(session, artist: str, title: str, album: str = None) -> str | None:
    """Best Tidal track id for (artist, title), preferring a given album."""
    want_a, want_al = _norm(artist), (_norm(album) if album else "")
    matches = []
    queries = [q for q in (f"{_cleanname(artist)} {_clean(title)}".strip(),
                           _clean(title)) if q]
    attempted = failed = 0
    last_err = None
    for q in queries:
        attempted += 1
        try:
            results = session.search(q, limit=10)
        except Exception as e:
            failed += 1
            last_err = e
            log.debug("Tidal search failed (%s): %s", q, e)
            continue
        for tr in _tracks_from(results):
            arts = [_norm(getattr(a, "name", "")) for a in (getattr(tr, "artists", []) or [])]
            main = getattr(tr, "artist", None)
            if main is not None:
                arts.append(_norm(getattr(main, "name", "")))
            title_ok = titles_match(title, getattr(tr, "name", ""))
            artist_ok = (not want_a) or any(
                want_a == a or want_a in a or a in want_a for a in arts if a) or any(
                names_match(artist, getattr(x, "name", "")) for x in
                ((getattr(tr, "artists", []) or []) + ([getattr(tr, "artist", None)]
                 if getattr(tr, "artist", None) is not None else [])))
            if title_ok and artist_ok and getattr(tr, "id", None) is not None:
                matches.append(tr)
        if matches:
            break
    if not matches:
        if attempted and failed == attempted:
            # Every query errored (e.g. Tidal 500s) -- we have NO evidence the
            # track is missing, so don't let the caller record it as absent.
            raise TidalUnavailable(f"search failed for {artist} - {title}: {last_err}")
        return None
    if want_al:
        for tr in matches:
            alb = getattr(tr, "album", None)
            it_al = _norm(getattr(alb, "name", "")) if alb is not None else ""
            if it_al and (it_al == want_al or want_al in it_al or it_al in want_al):
                return str(getattr(tr, "id"))
    return str(getattr(matches[0], "id"))


def create_playlist(name: str, tracks: list) -> dict:
    """tracks: [{'artist','title'}]. Returns {'created','url','added','skipped'}."""
    s = _load_session()
    if s is None:
        raise RuntimeError("Tidal is not authorized -- run: "
                           "python -m audio_recognition.services.tidal login")
    ids, skipped, seen = [], 0, set()
    for t in tracks:
        tid = search_id(s, t.get("artist", ""), t.get("title", ""), t.get("album"))
        if tid and tid not in seen:
            ids.append(tid)
            seen.add(tid)
        elif not tid:
            skipped += 1
    if not ids:
        raise RuntimeError("none of these tracks were found on Tidal")

    pl = s.user.create_playlist(name, "Created by musicguru")
    for i in range(0, len(ids), 100):
        pl.add(ids[i:i + 100])
    return {"created": True, "url": f"https://tidal.com/browse/playlist/{pl.id}",
            "added": len(ids), "skipped": skipped}


class TidalUnavailable(Exception):
    """Tidal itself failed (5xx, rate limit, network). Distinct from 'the track
    isn't in the catalogue', so callers retry instead of writing it off."""


_pl_cache: dict[str, str] = {}   # playlist name -> playlist id (auto-playlist)
_pl_tracks: dict[str, set] = {}  # playlist id -> set of track ids already in it


def _playlist_id(s, name: str) -> str:
    """Id of the named playlist, creating it only if the listing succeeded and it
    genuinely doesn't exist. A transient listing error used to fall through to
    create_playlist, which produced a SECOND playlist with the same name."""
    pid = _playlist_id_if_exists(s, name)     # raises if it couldn't be checked
    if pid:
        return pid
    pl = s.user.create_playlist(name, "Auto-generated by musicguru")
    log.info("Tidal: created playlist %r", name)
    _pl_cache[name] = pl.id
    _remember_id(name, pl.id)
    return pl.id


def _fresh_playlist(s, pid: str):
    """A freshly fetched editable playlist, so its ETag is current. Reusing a
    cached playlist object makes every add after the first fail (412)."""
    from tidalapi.playlist import UserPlaylist
    return UserPlaylist(s, pid)


def playlist_membership(name: str) -> set:
    """Normalized artist|title keys currently in the named Tidal playlist, read
    from Tidal. Empty if it doesn't exist; raises if Tidal can't be reached."""
    from ..textmatch import norm
    s = _load_session()
    if s is None:
        raise RuntimeError("Tidal not connected")
    pid = _playlist_id_if_exists(s, name)   # raises if Tidal couldn't be asked
    if not pid:
        return set()                        # genuinely no such playlist yet
    keys = set()
    try:
        pl = _fresh_playlist(s, pid)
        offset = 0
        while True:
            batch = pl.tracks(limit=100, offset=offset)
            if not batch:
                break
            for tr in batch:
                nm = getattr(tr, "name", "") or ""
                art = getattr(tr, "artist", None)
                a = getattr(art, "name", "") if art is not None else ""
                if not a:
                    arts = getattr(tr, "artists", None) or []
                    a = getattr(arts[0], "name", "") if arts else ""
                if nm:
                    keys.add(f"{norm(a)}|{norm(nm)}")
            if len(batch) < 100:
                break
            offset += 100
    except Exception as e:
        # Half a page of results is worse than admitting we don't know.
        raise TidalUnavailable(f"membership read failed: {e}")
    return keys


def _list_playlists(s) -> list:
    """User playlists. tidalapi asks for limit=1000 in one go and Tidal has been
    500ing on that, so page it in small chunks first and only fall back to the
    library's own call if paging isn't supported."""
    try:
        out, offset = [], 0
        while True:
            batch = list(s.user.playlists(limit=50, offset=offset))
            out.extend(batch)
            if len(batch) < 50:
                return out
            offset += 50
            if offset > 5000:            # sanity stop
                return out
    except TypeError:
        pass                             # this tidalapi doesn't take limit/offset
    except Exception as e:
        log.debug("Tidal paged playlist listing failed: %s", e)
    return list(s.user.playlists())


def _is_missing(e: Exception) -> bool:
    """A 404/not-found, as opposed to a transient server error."""
    txt = f"{e}".lower()
    return "404" in txt or "not found" in txt


def _remembered_id(name: str):
    try:
        from ..storage.db import state_get
        return state_get(f"tidal.playlist.{name}")
    except Exception:
        return None


def _remember_id(name: str, pid: str) -> None:
    try:
        from ..storage.db import state_set
        state_set(f"tidal.playlist.{name}", str(pid))
    except Exception:
        pass


def forget_playlist_id(name: str) -> None:
    _pl_cache.pop(name, None)
    try:
        from ..storage.db import state_del
        state_del(f"tidal.playlist.{name}")
    except Exception:
        pass


def _playlist_id_if_exists(s, name: str):
    """The playlist's id, or None if it genuinely isn't there. Raises
    TidalUnavailable if the listing itself failed -- "we couldn't ask" must not
    be mistaken for "it doesn't exist", or we'd create a duplicate playlist.

    A previously resolved id is remembered across restarts, so a listing outage
    (Tidal 500s on this endpoint) doesn't stop us adding to a playlist we already
    know the id of.
    """
    if name in _pl_cache:
        return _pl_cache[name]
    pid = _remembered_id(name)
    if pid:
        _pl_cache[name] = pid
        return pid
    try:
        playlists = _list_playlists(s)
    except Exception as e:
        raise TidalUnavailable(f"playlist listing failed: {e}")
    for pl in playlists:
        if (getattr(pl, "name", "") or "") == name:
            _pl_cache[name] = pl.id
            _remember_id(name, pl.id)
            return pl.id
    return None


def _existing_ids(s, pid: str) -> set:
    """Track ids already in the playlist, fetched once and cached, so we skip a
    track that's already there (added manually or on a previous run)."""
    if pid in _pl_tracks:
        return _pl_tracks[pid]
    ids = set()
    try:
        pl = _fresh_playlist(s, pid)
        offset = 0
        while True:
            batch = pl.tracks(limit=100, offset=offset)
            if not batch:
                break
            for tr in batch:
                if getattr(tr, "id", None) is not None:
                    ids.add(str(tr.id))
            if len(batch) < 100:
                break
            offset += 100
    except Exception as e:
        log.debug("Tidal playlist tracks fetch failed: %s", e)
    _pl_tracks[pid] = ids
    return ids


def _artist_id_cached(name: str):
    """Resolved Tidal artist id for a name, remembered across runs. Returns the id
    string, the sentinel "" for 'searched, no match', or None for 'not looked up
    yet'."""
    key = _norm(name)
    if not key:
        return ""
    try:
        from ..storage.db import state_get
        v = state_get(f"tidal.artist.{key}")
        return v if v is not None else None
    except Exception:
        return None


def _remember_artist_id(name: str, aid: str) -> None:
    key = _norm(name)
    if not key:
        return
    try:
        from ..storage.db import state_set
        state_set(f"tidal.artist.{key}", aid or "")
    except Exception:
        pass


def artist_url(name: str, base: str = "https://tidal.com/browse/artist") -> str | None:
    """The Tidal artist-page URL for an artist name, or None if Tidal has no
    match. Result is cached (including 'no match'), so repeat exports are fast and
    don't re-hit the search endpoint. Raises TidalUnavailable if the search itself
    fails, so 'couldn't ask' is never recorded as 'no match'."""
    cached = _artist_id_cached(name)
    if cached is not None:
        return f"{base}/{cached}" if cached else None
    s = _load_session()
    if s is None:
        raise RuntimeError("Tidal not connected")
    try:
        res = s.search(_cleanname(name) or name, models=None, limit=10)
    except TypeError:
        res = s.search(_cleanname(name) or name, limit=10)   # older tidalapi
    except Exception as e:
        raise TidalUnavailable(f"artist search failed for {name}: {e}")
    artists = res.get("artists") if isinstance(res, dict) else getattr(res, "artists", None)
    best = None
    for a in (artists or []):
        an = getattr(a, "name", "") or ""
        if getattr(a, "id", None) is None:
            continue
        if names_match(name, an):          # exact-ish match wins
            best = a
            break
        if best is None:                   # otherwise keep the first hit as a fallback
            best = a
    aid = str(getattr(best, "id", "")) if best is not None else ""
    _remember_artist_id(name, aid)
    return f"{base}/{aid}" if aid else None


def add_to_named_playlist(name: str, artist: str, title: str, album: str = None) -> str:
    """Append one track to the named playlist (create it if needed). Returns
    'added', 'present' (already in the playlist), or 'absent' (not found)."""
    s = _load_session()
    if s is None:
        raise RuntimeError("Tidal not connected")
    tid = search_id(s, artist, title, album)
    if not tid:
        return "absent"
    pid = _playlist_id(s, name)
    existing = _existing_ids(s, pid)
    if str(tid) in existing:
        return "present"
    try:
        _fresh_playlist(s, pid).add([tid])
    except Exception as e:
        if _is_missing(e):
            # The remembered playlist is gone (deleted on Tidal). Forget the id
            # and resolve again rather than failing forever against a dead id.
            log.info("Tidal playlist %r no longer exists; re-resolving", name)
            forget_playlist_id(name)
            _pl_tracks.pop(pid, None)
            pid = _playlist_id(s, name)
            _fresh_playlist(s, pid).add([tid])
        else:
            # Stale ETag or transient error -> re-fetch fresh and retry once.
            _fresh_playlist(s, pid).add([tid])
    existing.add(str(tid))
    return "added"


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO)
    if not configured():
        print("Tidal is unavailable -- install it with: pip install tidalapi")
        sys.exit(1)
    if len(sys.argv) >= 2 and sys.argv[1] == "login":
        print("Opening Tidal device login -- approve the printed URL in a browser...")
        print("authorized" if authorize() else "authorization failed")
        sys.exit(0)
    print(f"configured: {configured()}  connected: {connected()}")
    if not connected():
        print("Not authorized yet. Run:  python -m audio_recognition.services.tidal login")
        sys.exit(1)
    if len(sys.argv) >= 3:
        s = _load_session()
        print(f"search {sys.argv[1]!r} - {sys.argv[2]!r} -> id {search_id(s, sys.argv[1], sys.argv[2])}")


def reset() -> None:
    """Drop the cached session and playlist caches so a token/path change (after a
    config reload) is picked up on the next call."""
    global _session
    _session = None
    _pl_cache.clear()
    _pl_tracks.clear()
