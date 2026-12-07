"""Edit a whitelist of AR_* settings in the .env file from the Config page.

Deliberately conservative:
* Always available; a mandatory login protects it.
* Only the keys in SCHEMA can be written -- no arbitrary env injection.
* Secret values are never sent to the browser; a blank secret field means
  "keep the current value".
* Writes are line-preserving (comments and unlisted keys are untouched) and
  atomic. Changes take effect on the next app restart.
"""
import os
import re
import tempfile

from .. import config

# (key, label, kind, section). kind: text | int | bool | secret
SCHEMA = [
    ("AR_LOG_LEVEL", "Log level (DEBUG/INFO/WARNING)", "text", "Logging"),
    ("AR_LOG_FILE", "Log file path", "text", "Logging"),
    ("AR_LOG_BACKUP_DAYS", "Days of logs to keep", "int", "Logging"),
    ("AR_LOG_COLOR", "Console colour (auto/always/never)", "text", "Logging"),

    ("AR_DISPLAY_ENABLED", "Show album art on the display", "bool", "Display"),
    ("AR_DISPLAY_W", "Display width (px)", "int", "Display"),
    ("AR_DISPLAY_H", "Display height (px)", "int", "Display"),
    ("AR_DISPLAY_CMD", "Viewer command (blank = auto)", "text", "Display"),
    ("AR_DISPLAY_FB", "Framebuffer device", "text", "Display"),
    ("AR_DISPLAY_ART_PERCENT", "Album art size (% of screen)", "int", "Display"),
    ("AR_DISPLAY_SCALE", "Let the viewer stretch to fill the screen", "bool", "Display"),

    ("AR_ALSA_DEVICE", "Capture device (arecord -D)", "text", "Capture"),
    ("AR_CAPTURE_CHANNELS", "Channels (1 mic, 2 line-in)", "int", "Capture"),
    ("AR_SAMPLE_RATE", "Sample rate (Hz)", "int", "Capture"),

    ("AR_PLEX_BASE_URL", "Base URL", "text", "Plex"),
    ("AR_PLEX_TOKEN", "Token", "secret", "Plex"),
    ("AR_PLEX_VERIFY_SSL", "Verify TLS", "bool", "Plex"),
    ("AR_PLEX_MUSIC_SECTION", "Music library name", "text", "Plex"),
    ("AR_PLEX_CONCURRENCY", "Lookup concurrency", "int", "Plex"),

    ("AR_LOCAL_LIBRARY_PATH", "Music folder (optional)", "text", "Local library"),
    ("AR_LOCAL_LIBRARY_CACHE", "Tag cache file", "text", "Local library"),

    ("AR_SPOTIFY_CLIENT_ID", "Client ID", "text", "Spotify"),
    ("AR_SPOTIFY_CLIENT_SECRET", "Client secret", "secret", "Spotify"),
    ("AR_SPOTIFY_REDIRECT_URI", "Redirect URI", "text", "Spotify"),
    ("AR_SPOTIFY_PLAYLIST_PUBLIC", "Public playlists", "bool", "Spotify"),

    ("AR_AUTO_PLAYLIST_NAME", "Playlist name", "text", "Auto-playlist"),
    ("AR_AUTO_PLAYLIST_MIN_PLAYS", "Add after this many plays", "int", "Auto-playlist"),
    ("AR_TIDAL_ARTIST_EXPORT_ENABLED", "Export Tidal artists daily", "bool", "Tidal artist export"),
    ("AR_TIDAL_ARTIST_EXPORT_PATH", "Export file path", "text", "Tidal artist export"),
    ("AR_TIDAL_ARTIST_EXPORT_TIME", "Daily run time (HH:MM, 24h)", "text", "Tidal artist export"),
    ("AR_TIDAL_ARTIST_EXPORT_MIN_PLAYS", "Only artists with at least this many plays", "int", "Tidal artist export"),
    ("AR_TIDAL_ARTIST_EXPORT_HOOK", "Run this command after export (optional)", "text", "Tidal artist export"),
    ("AR_AUTO_PLAYLIST_SPOTIFY", "Add to Spotify", "bool", "Auto-playlist"),
    ("AR_AUTO_PLAYLIST_TIDAL", "Add to Tidal", "bool", "Auto-playlist"),
    ("AR_AUTO_PLAYLIST_PLEX", "Add to Plex", "bool", "Auto-playlist"),

    ("AR_LASTFM_API_KEY", "API key", "secret", "Last.fm"),
    ("AR_LASTFM_SECRET", "Shared secret", "secret", "Last.fm"),
    ("AR_LASTFM_SESSION_KEY", "Session key", "secret", "Last.fm"),
    ("AR_SCROBBLE", "Scrobble", "bool", "Last.fm"),

    ("AR_LOCAL_RECOGNITION", "Local fingerprint cache", "bool", "Recognition"),
    ("AR_FP_MATCH_THRESHOLD", "Match threshold (0-1)", "text", "Recognition"),
    ("AR_FP_SURE_THRESHOLD", "Trust without Shazam at (0-1)", "text", "Recognition"),
    ("AR_FP_MAX_SELF_SIM", "Skip uniform/noisy audio above (0-1)", "text", "Recognition"),

    ("AR_WEB_USER", "Login username", "text", "Web login"),
    ("AR_WEB_PASSWORD", "New password (blank = unchanged)", "secret", "Web login"),

    ("AR_WATCHDOG_SILENCE_MIN", "Silence alert (min, 0=off)", "int", "Watchdog"),
    ("AR_NOTIFY_URL", "Alert webhook / ntfy URL", "text", "Watchdog"),
]

_KEYS = {k for k, _l, _t, _s in SCHEMA}
_KINDS = {k: t for k, _l, t, _s in SCHEMA}


# Shown under a section heading on the Config page, for sections whose purpose
# isn't obvious from the field names.
SECTION_HELP = {
    "Local library": (
        "Optional. Most setups leave this blank. Use it if you don't have Plex "
        "but your music files are in a folder this machine can read. MusicGuru "
        "reads the files' tags in the background to work out which recognized "
        "songs you already own: they get an \u201cin library\u201d badge, the "
        "rest go on the want-list, and playlists export as M3U files that point "
        "at your files. It doesn't change how songs are recognized. If you use "
        "Plex, leave this blank: Plex is used for the same things."
    ),
}

# Shown under a single field.
FIELD_HELP = {
    "AR_LOCAL_LIBRARY_PATH": (
        "Full path to the folder, e.g. /srv/music. Leave blank to turn this off. "
        "The first scan of a big folder can take a while; until it finishes, "
        "songs show as not in your library."
    ),
    "AR_LOCAL_LIBRARY_CACHE": (
        "Where the tags read from the folder are saved, so a restart only reads "
        "new or changed files. Only used when a music folder is set. The default "
        "is fine; keep it on this machine's own disk, not a network share."
    ),
}


def available() -> bool:
    return bool(config.CONFIG_PATH)


def _parse(path: str) -> dict:
    out = {}
    try:
        with open(path) as f:
            for line in f:
                m = re.match(r"\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$", line)
                if m:
                    out[m.group(1)] = m.group(2)
    except FileNotFoundError:
        pass
    return out


def _effective(key: str, raw: dict):
    """Value currently in effect: the .env file wins; otherwise the resolved
    config default (so an unset on-by-default toggle doesn't render as off and
    get flipped to 0 on save)."""
    if key in raw:
        return raw[key]
    return getattr(config, key[3:], None)  # AR_PLEX_TOKEN -> config.PLEX_TOKEN


def _truthy(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip() in ("1", "true", "True", "yes", "on")


def _unavailable_reason(key: str):
    """Why a field can't be used yet, or None. Keeps people from switching on an
    auto-playlist for a service that isn't set up -- it would silently never add
    anything."""
    if key == "AR_AUTO_PLAYLIST_SPOTIFY":
        from ..services import spotify
        if not spotify.configured():
            return "needs Spotify credentials"
        if not spotify.connected():
            return "connect Spotify first"
    elif key == "AR_AUTO_PLAYLIST_TIDAL":
        from ..services import tidal
        if not tidal.configured():
            return "tidalapi not installed"
        if not tidal.connected():
            return "connect Tidal first"
    elif key == "AR_AUTO_PLAYLIST_PLEX":
        from ..plex import client as plex
        if not plex.configured():
            return "set the Plex URL and token first"
    return None


def fields_for_view():
    """Schema grouped by section, with current values suitable for the browser:
    non-secrets carry their effective value; secrets carry only is_set."""
    raw = _parse(config.CONFIG_PATH) if available() else {}
    sections: dict[str, list] = {}
    for key, label, kind, section in SCHEMA:
        eff = _effective(key, raw)
        item = {"key": key, "label": label, "kind": kind, "help": FIELD_HELP.get(key)}
        try:
            item["disabled"] = _unavailable_reason(key)
        except Exception:
            item["disabled"] = None
        if kind == "secret":
            if key == "AR_WEB_PASSWORD":
                item["is_set"] = bool(config.WEB_PASSWORD_HASH or config.WEB_PASSWORD)
            else:
                item["is_set"] = bool(eff)
        elif kind == "bool":
            item["checked"] = _truthy(eff)
        else:
            item["value"] = "" if eff is None else str(eff)
        sections.setdefault(section, []).append(item)
    return sections


def _sanitize(kind: str, value: str) -> str:
    value = (value or "").replace("\n", " ").replace("\r", " ").strip()
    if kind == "bool":
        return "1" if value in ("1", "true", "on", "yes") else "0"
    if kind == "int":
        m = re.search(r"-?\d+", value)
        return m.group(0) if m else "0"
    return value


def set_credentials(user: str, password: str) -> tuple[bool, str]:
    """Write username + hashed password to the config file AND apply them to the
    running process immediately (so mandatory login takes effect without a
    restart). Shared by first-run setup and the config editor."""
    from werkzeug.security import generate_password_hash
    user = (user or "").strip()
    if not user or not password:
        return False, "Username and password are required."
    pw_hash = generate_password_hash(password)
    try:
        _write(config.CONFIG_PATH, {"AR_WEB_USER": user, "AR_WEB_PASSWORD_HASH": pw_hash})
    except OSError as e:
        return False, f"Could not write {config.CONFIG_PATH}: {e}"
    os.environ["AR_WEB_USER"] = user
    os.environ["AR_WEB_PASSWORD_HASH"] = pw_hash
    config.WEB_USER = user
    config.WEB_PASSWORD_HASH = pw_hash
    config.WEB_PASSWORD = None
    return True, "Saved."


def _blocked_keys(form) -> list:
    """Auto-playlist toggles the form tried to turn on for an unusable service."""
    out = []
    for key in ("AR_AUTO_PLAYLIST_SPOTIFY", "AR_AUTO_PLAYLIST_TIDAL",
                "AR_AUTO_PLAYLIST_PLEX"):
        if _truthy(form.get(key)) and _unavailable_reason(key):
            out.append(key)
    return out


def apply_form(form) -> tuple[bool, str]:
    """Write submitted values back to musicguru.conf. `form` is the request form
    (a multidict). Returns (ok, message)."""
    if not available():
        return False, "Config editing is disabled."

    # Don't let an auto-playlist be switched on for a service that can't use it
    # (a stale page, or a hand-crafted POST) -- it would silently add nothing.
    blocked = _blocked_keys(form)

    # A plaintext "New password" is hashed and applied live (username too).
    new_pw = (form.get("AR_WEB_PASSWORD") or "").strip()
    if new_pw:
        ok, msg = set_credentials(form.get("AR_WEB_USER") or config.WEB_USER, new_pw)
        if not ok:
            return False, msg

    updates: dict[str, str] = {}
    for key in _KEYS:
        if key == "AR_WEB_PASSWORD":
            continue  # handled above (never store plaintext)
        if key in blocked:
            continue  # leave it off
        kind = _KINDS[key]
        if kind == "bool":
            # unchecked checkboxes are absent from the form
            updates[key] = "1" if form.get(key) is not None else "0"
        elif kind == "secret":
            v = form.get(key, "")
            if v.strip() == "":
                continue  # blank -> keep existing
            updates[key] = _sanitize("secret", v)
        else:
            if key in form and key != "AR_WEB_USER":
                updates[key] = _sanitize(kind, form.get(key, ""))
            elif key == "AR_WEB_USER" and not new_pw and form.get(key):
                updates[key] = _sanitize("text", form.get(key, ""))

    try:
        _write(config.CONFIG_PATH, updates)
    except OSError as e:
        return False, f"Could not write {config.CONFIG_PATH}: {e}"
    return True, "Saved. Restart the app for other changes to take effect."


def _write(path: str, updates: dict) -> None:
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []

    out, seen = [], set()
    for line in lines:
        m = re.match(r"\s*#?\s*([A-Z0-9_]+)\s*=", line)
        key = m.group(1) if m else None
        if key in updates:
            if key in seen:
                continue  # drop duplicate definitions of an updated key
            out.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, val in updates.items():
        if key not in seen:
            out.append(f"{key}={val}")

    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(out) + "\n")
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
