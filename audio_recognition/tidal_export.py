"""Tidal artist-link export: build the list, write it to a file, optionally run
a hook script, and do it on a daily schedule.

The same builder backs both the on-demand web button and the scheduled job, so
they can never drift apart.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
from datetime import datetime

from . import config
from .services import tidal
from .storage import db

import logging
log = logging.getLogger("audio_recognition.tidal_export")

_last_run_day = {"d": None}          # date string of the last successful scheduled run
_run_lock = threading.Lock()         # never let two exports overlap


def _resolve(names):
    """Resolve a sequence of artist names to Tidal URLs, preserving order and
    de-duplicating. Returns (links, missing)."""
    links, missing, seen = [], [], set()
    for name in names:
        name = (name or "").strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        try:
            url = tidal.artist_url(name)
        except Exception as e:
            missing.append("%s  (lookup failed: %s)" % (name, e))
            continue
        if url:
            links.append(url)
        else:
            missing.append(name)
    return links, missing


def links_for_names(names) -> tuple:
    """Tidal URLs for an explicit list of artist names (e.g. the want-list)."""
    if not tidal.configured():
        raise RuntimeError("Tidal is not connected")
    return _resolve(names or [])


def build_artist_links(min_plays: int = 0, q: str = None, genre: str = None,
                       date_from: str = None, date_to: str = None,
                       after: str = None, before: str = None):
    """Resolve every distinct artist matching the filter to a Tidal artist URL.
    Returns (links, missing): links is a list of URLs (most-played first),
    missing is a list of names Tidal couldn't resolve (or that failed to look
    up). Raises RuntimeError if Tidal isn't connected."""
    if not tidal.configured():
        raise RuntimeError("Tidal is not connected")
    artists = db.get_distinct_artists(
        q=q, genre=genre, min_plays=int(min_plays or 0),
        date_from=date_from, date_to=date_to, after=after, before=before)
    return _resolve([a["artist"] for a in artists])


def render_file(links, missing) -> str:
    """The text-file body: nothing but the artist URLs, one per line."""
    return "\n".join(links) + ("\n" if links else "")


def write_export(path: str, min_plays: int = 0, run_hook: bool = True, **filt) -> dict:
    """Build the export and write it atomically to `path`. Optionally run the
    configured hook afterwards. Returns a stats dict."""
    path = os.path.expanduser((path or "").strip())
    if not path:
        raise ValueError("no export path configured")
    with _run_lock:
        links, missing = build_artist_links(min_plays=min_plays, **filt)
        body = render_file(links, missing)

        # Write to a temp file in the same directory, then rename -- a reader (or
        # the hook) never sees a half-written file.
        d = os.path.dirname(path) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".tidal-artists-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(body)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

        log.info("Tidal artist export: wrote %d link(s) to %s (%d not found)",
                 len(links), path, len(missing))
        stats = {"resolved": len(links), "missing": len(missing), "path": path}
        if run_hook and config.TIDAL_ARTIST_EXPORT_HOOK:
            stats["hook"] = _run_hook(config.TIDAL_ARTIST_EXPORT_HOOK, path)
        return stats


def _run_hook(cmd: str, export_path: str) -> dict:
    """Run the user's post-export command. The export file path is appended as
    the final argument and also provided as AR_EXPORT_FILE. Runs through the
    shell so users can write a normal command line; this is their own machine
    and their own command."""
    env = dict(os.environ)
    env["AR_EXPORT_FILE"] = export_path
    full = "%s %s" % (cmd, _shquote(export_path))
    timeout = max(1, int(config.TIDAL_ARTIST_EXPORT_HOOK_TIMEOUT))
    log.info("Tidal artist export: running hook: %s", cmd)
    try:
        p = subprocess.run(full, shell=True, env=env, timeout=timeout,
                           capture_output=True, text=True)
    except subprocess.TimeoutExpired:
        log.warning("Tidal artist export: hook timed out after %ds", timeout)
        return {"ok": False, "error": "timeout"}
    except Exception as e:
        log.warning("Tidal artist export: hook failed to start: %s", e)
        return {"ok": False, "error": str(e)}
    if p.returncode != 0:
        log.warning("Tidal artist export: hook exited %d: %s",
                    p.returncode, (p.stderr or "").strip()[:300])
    else:
        log.info("Tidal artist export: hook finished ok")
    return {"ok": p.returncode == 0, "code": p.returncode,
            "stdout": (p.stdout or "")[:2000], "stderr": (p.stderr or "")[:2000]}


def _shquote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def run_now() -> dict:
    """Run the scheduled export immediately, using the configured settings."""
    return write_export(config.TIDAL_ARTIST_EXPORT_PATH,
                        min_plays=config.TIDAL_ARTIST_EXPORT_MIN_PLAYS,
                        run_hook=True)


def _due(now: datetime) -> bool:
    """True once per day, at or after the configured HH:MM, if we haven't run
    today yet."""
    hhmm = config.TIDAL_ARTIST_EXPORT_TIME or "03:00"
    try:
        hh, mm = [int(x) for x in hhmm.split(":", 1)]
    except Exception:
        hh, mm = 3, 0
    today = now.strftime("%Y-%m-%d")
    if _last_run_day["d"] == today:
        return False
    return (now.hour, now.minute) >= (hh, mm)


def scheduler_tick() -> None:
    """Check once whether the daily export is due, and run it if so. Called on a
    timer by the worker."""
    if not (config.TIDAL_ARTIST_EXPORT_ENABLED and config.TIDAL_ARTIST_EXPORT_PATH):
        return
    now = datetime.now()
    if not _due(now):
        return
    # Mark the day first, so a failure doesn't retry in a tight loop.
    _last_run_day["d"] = now.strftime("%Y-%m-%d")
    try:
        run_now()
    except Exception as e:
        log.warning("Scheduled Tidal artist export failed: %s", e)


def next_run_str() -> str:
    """Human description of when the next scheduled run will happen, for the UI."""
    if not (config.TIDAL_ARTIST_EXPORT_ENABLED and config.TIDAL_ARTIST_EXPORT_PATH):
        return ""
    hhmm = config.TIDAL_ARTIST_EXPORT_TIME or "03:00"
    today = datetime.now().strftime("%Y-%m-%d")
    if _last_run_day["d"] == today:
        return "tomorrow at %s" % hhmm
    now = datetime.now()
    try:
        hh, mm = [int(x) for x in hhmm.split(":", 1)]
    except Exception:
        hh, mm = 3, 0
    return ("today at %s" % hhmm) if (now.hour, now.minute) < (hh, mm) else "tomorrow at %s" % hhmm
