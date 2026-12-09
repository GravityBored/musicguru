"""A local music folder as a library backend, so the want-list, the 'in library'
badge, and M3U export work without Plex.

The folder is indexed by normalized title -> {artist -> file path}, mirroring
the Plex index. Tags are read with mutagen; files with no usable tags fall back
to their filename.

A large library on a network mount can take many minutes to read, so the tags
are cached on local disk (config.LOCAL_LIBRARY_CACHE) keyed by path, mtime and
size. At startup the index is built from that cache at once; a background
refresh then walks the folder and reads tags only from new or changed files.
Before the first index exists, lookups report "not found" rather than wait.
"""
import logging
import os
import json
import re
import threading
import time
import unicodedata

from .. import config

log = logging.getLogger("audio_recognition.local_library")

_lock = threading.Lock()
_index: dict[str, dict] | None = None   # norm(title) -> { norm(artist): filepath }
_files: dict[str, list] = {}            # relpath -> [mtime, size, artist, title]
_root: str | None = None                # the folder _index and _files describe
_scan_thread: threading.Thread | None = None
_CACHE_VERSION = 1
# While a scan runs, save what it has read this often, so a restart part-way
# through a slow first scan doesn't throw the work away.
_CHECKPOINT_SEC = 60


class _Superseded(Exception):
    """The music folder setting changed while its scan was running."""


def configured() -> bool:
    return bool(config.LOCAL_LIBRARY_PATH and os.path.isdir(config.LOCAL_LIBRARY_PATH))


from ..textmatch import norm as _norm, titles_match


def _read_tags(path: str) -> tuple[str, str]:
    """(artist, title) from tags, falling back to the filename."""
    try:
        from mutagen import File as MutaFile
        m = MutaFile(path, easy=True)
        if m and m.tags:
            artist = (m.tags.get("artist") or m.tags.get("albumartist") or [""])[0]
            title = (m.tags.get("title") or [""])[0]
            if title:
                return artist, title
    except Exception as e:
        log.debug("tag read failed for %s: %s", path, e)
    # filename fallback: "Artist - Title.ext" or just "Title.ext"
    stem = os.path.splitext(os.path.basename(path))[0]
    if " - " in stem:
        a, t = stem.split(" - ", 1)
        return a.strip(), t.strip()
    return "", stem.strip()


def _exts() -> tuple:
    return tuple(e.strip().lower() for e in config.LOCAL_LIBRARY_EXTS.split(",") if e.strip())


def _build_index(files: dict[str, list], root: str) -> dict:
    idx: dict[str, dict] = {}
    for rel in sorted(files):
        _mtime, _size, artist, title = files[rel]
        nt = _norm(title)
        if nt:
            idx.setdefault(nt, {}).setdefault(_norm(artist), os.path.join(root, rel))
    return idx


def _load_cache(root: str) -> dict[str, list]:
    path = config.LOCAL_LIBRARY_CACHE
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.warning("Local library cache unreadable (%s); rescanning from scratch", e)
        return {}
    if data.get("version") != _CACHE_VERSION or data.get("root") != root:
        return {}
    files = data.get("files")
    return files if isinstance(files, dict) else {}


def _save_cache(root: str, files: dict[str, list]) -> None:
    path = config.LOCAL_LIBRARY_CACHE
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": _CACHE_VERSION, "root": root, "files": files}, f)
        os.replace(tmp, path)
    except Exception as e:
        log.warning("Could not write local library cache %s: %s", path, e)


def _walk(root: str, exts: tuple):
    """Yield (relpath, mtime, size) for every audio file under root.

    os.scandir hands back the attributes NFS returns with each directory
    listing, so this costs no per-file round trips."""
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                entries = list(it)
        except OSError as e:
            log.debug("cannot list %s: %s", d, e)
            continue
        for ent in entries:
            try:
                if ent.is_dir(follow_symlinks=True):
                    stack.append(ent.path)
                elif ent.name.lower().endswith(exts):
                    st = ent.stat(follow_symlinks=True)
                    yield os.path.relpath(ent.path, root), int(st.st_mtime), st.st_size
            except OSError as e:
                log.debug("cannot stat %s: %s", ent.path, e)


def _refresh(old: dict[str, list], root: str) -> tuple[dict[str, list], int, int]:
    """Walk root, reusing cached tags for unchanged files.

    Every _CHECKPOINT_SEC, if new tags were read, the cache is saved with what
    this walk has found so far on top of the old entries it hasn't reached yet.
    Files deleted since the old cache stay in a checkpoint; the full list saved
    once the walk finishes drops them.

    Returns (files, tags_read, removed)."""
    files: dict[str, list] = {}
    read = 0
    unsaved = 0
    next_checkpoint = time.monotonic() + _CHECKPOINT_SEC
    for rel, mtime, size in _walk(root, _exts()):
        if config.LOCAL_LIBRARY_PATH != root:
            raise _Superseded()
        prev = old.get(rel)
        if prev and prev[0] == mtime and prev[1] == size:
            files[rel] = prev
        else:
            artist, title = _read_tags(os.path.join(root, rel))
            files[rel] = [mtime, size, artist, title]
            read += 1
            unsaved += 1
        if unsaved and time.monotonic() >= next_checkpoint:
            _save_cache(root, {**old, **files})
            log.info("Local library scan in progress: %d files so far, %d tags read; "
                     "progress saved", len(files), read)
            unsaved = 0
            next_checkpoint = time.monotonic() + _CHECKPOINT_SEC
    removed = sum(1 for rel in old if rel not in files)
    return files, read, removed


def _scan(root: str) -> tuple[dict[str, list], dict]:
    """Bring root's file list up to date (reusing cached tags) and save it.
    Returns (files, index)."""
    t0 = time.monotonic()
    old = _files if _root == root else _load_cache(root)
    files, read, removed = _refresh(old, root)
    if read or removed or len(files) != len(old):
        _save_cache(root, files)
    idx = _build_index(files, root)
    log.info("Local library scanned in %.0f s: %d files (%d tags read, %d removed), "
             "%d distinct titles under %s",
             time.monotonic() - t0, len(files), read, removed, len(idx), root)
    return files, idx


def _install(root: str, files: dict[str, list], idx: dict) -> None:
    """Make this the live index, unless the music folder setting has moved on."""
    global _index, _files, _root
    with _lock:
        if root == config.LOCAL_LIBRARY_PATH:
            _index, _files, _root = idx, files, root


def index() -> dict | None:
    """The index, scanning first if needed (blocks). Lookups use _ready_index()."""
    if not configured():
        return None
    if _index is None:
        rescan()
    return _index


def rescan() -> None:
    """Rebuild the index; the old one keeps serving lookups until it's done."""
    if not configured():
        return
    root = config.LOCAL_LIBRARY_PATH
    try:
        files, idx = _scan(root)
    except _Superseded:
        log.info("Music folder changed; stopped scanning %s", root)
        return
    except Exception as e:
        log.warning("Local library scan failed: %s", e)
        return
    _install(root, files, idx)


def _load_then_refresh() -> None:
    """Scan thread: serve the cached index at once, then bring it up to date.
    If the music folder setting changes meanwhile, start over on the new one."""
    while configured():
        root = config.LOCAL_LIBRARY_PATH
        if _root != root:
            cached = _load_cache(root)
            if cached:
                idx = _build_index(cached, root)
                _install(root, cached, idx)
                log.info("Local library loaded from cache: %d files, %d distinct titles",
                         len(cached), len(idx))
        rescan()
        if config.LOCAL_LIBRARY_PATH == root:
            return


def _plex_in_use() -> bool:
    """Plex is set up, so it answers every library lookup and this folder's
    index would never be read (see library.backend())."""
    from ..plex import client as plex   # here, not at import: avoids an import cycle
    try:
        return plex.configured()
    except Exception:
        return False


def start_background_scan() -> None:
    """Load the cached index and refresh it in a daemon thread (once at a time).

    Skipped while Plex is set up: Plex then answers every library lookup, so the
    scan (a minute or more of walking a network mount after every restart) would
    be wasted. If Plex is removed on the Config page, the reload calls reset(),
    which comes back here and starts the scan without a restart."""
    global _scan_thread
    if not configured():
        return
    if _plex_in_use():
        log.info("Local library: not scanning %s because Plex is set up and is used "
                 "for library lookups instead", config.LOCAL_LIBRARY_PATH)
        return
    with _lock:
        if _scan_thread is not None and _scan_thread.is_alive():
            return
        _scan_thread = threading.Thread(target=_load_then_refresh,
                                        name="local-library-scan", daemon=True)
        _scan_thread.start()
    log.info("Local library refresh started in background: %s", config.LOCAL_LIBRARY_PATH)


def reset() -> None:
    """Apply a changed music folder setting (called after the config is reloaded):
    drop the old folder's index and index the new one in the background."""
    global _index, _files, _root
    if config.LOCAL_LIBRARY_PATH == _root:
        return
    with _lock:
        _index, _files, _root = None, {}, None
    start_background_scan()


def _ready_index() -> dict | None:
    """The index if it's built; otherwise kick off a scan and return None."""
    if _index is None:
        start_background_scan()
    return _index


def _lookup(artist: str, title: str):
    idx = _ready_index()
    if idx is None:
        return None
    arts = idx.get(_norm(title))
    if arts is None and "*" in (title or ""):
        # masked title (e.g. "F**k...") -> scan keys with wildcard matching
        for k, v in idx.items():
            if titles_match(title, k):
                arts = v
                break
    if not arts:
        return None
    wa = _norm(artist)
    if not wa:
        return next(iter(arts.values()))
    for a, path in arts.items():
        if a == wa or wa in a or a in wa:
            return path
    return None


def in_library(artist: str, title: str) -> bool:
    return _lookup(artist, title) is not None


def find_track(artist: str, title: str, album: str = None) -> dict | None:
    """A playable match: {'location': <file path>, 'title', 'artist'} or None."""
    path = _lookup(artist, title)
    if not path:
        return None
    return {"location": path, "title": title, "artist": artist}


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO)
    print(f"configured: {configured()}  path: {config.LOCAL_LIBRARY_PATH!r}")
    idx = index()
    print(f"indexed titles: {len(idx) if idx is not None else 'unavailable'}")
    if len(sys.argv) >= 3:
        print(f"find {sys.argv[1]!r} - {sys.argv[2]!r} -> {find_track(sys.argv[1], sys.argv[2])}")
