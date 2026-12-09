import asyncio
import datetime
import logging
import signal
import sys
import time
from threading import Thread

from . import autoplaylist, config, corrections, cover_lookup, covers, fingerprint, notify, publish, scrobble, state
from .audio import capture
from .audio.capture import record_and_normalize
from . import config
from .display.image_ops import (
    display_text,
    resize_and_display,
    shutdown_display,
)
from .ema_state import EMAState
from .enrich import enrich_track
from .logging_setup import setup_logging
from .recognize.shazam_client import Track, recognize
from .storage.db import (
    find_cover,
    get_album_override,
    ensure_schema,
    get_now_context,
    record_segment,
    save_track,
    update_listened_seconds,
    update_play_cover,
)
from .webapp import create_app

log = logging.getLogger("audio_recognition")
_stop = asyncio.Event()


def state_reset(st) -> None:
    st.reset()


async def _finalize(now: float) -> None:
    """Close out the currently-playing track: record how long it actually ran,
    and scrobble it if it played long enough. Called when a new track locks or
    the room goes quiet."""
    pid, started, tr = state.current_play_meta()
    if not started:
        return
    secs = max(0, int(now - started))
    if pid:
        await asyncio.to_thread(update_listened_seconds, pid, secs)

    # Last.fm's rule of thumb: scrobble at half the track (capped 4 min), never
    # under 30s. With no known duration, fall back to the configured floor.
    if secs < 30:
        return
    dur = tr.get("duration")
    long_enough = secs >= min(dur / 2, 240) if dur else secs >= config.SCROBBLE_MIN_SECONDS
    if long_enough:
        await asyncio.to_thread(scrobble.submit, tr.get("artist"), tr.get("title"),
                                started, tr.get("album"), dur)


def _parse_hours(spec: str):
    try:
        lo, hi = spec.split("-")
        return int(lo), int(hi)
    except Exception:
        return 0, 24


async def _autoplaylist_worker() -> None:
    """Drain the auto-playlist queue. While a backlog is being worked, loop back
    quickly so Plex empties as fast as the network allows; when nothing is ready
    (queue empty, or a service backing off), idle until the next poll."""
    idle = max(15, config.AUTO_PLAYLIST_RETRY_SEC)
    busy_pause = 2
    while not _stop.is_set():
        pause = idle
        if autoplaylist.enabled():
            try:
                await asyncio.to_thread(autoplaylist.flush)
                if await asyncio.to_thread(autoplaylist.has_pending):
                    pause = busy_pause   # more ready work -> come right back
            except Exception as e:
                log.debug("Auto-playlist flush error: %s", e)
        # Cheap once-a-cycle check for the scheduled Tidal-artist export.
        try:
            from . import tidal_export
            await asyncio.to_thread(tidal_export.scheduler_tick)
        except Exception as e:
            log.debug("Tidal export scheduler error: %s", e)
        try:
            await asyncio.wait_for(_stop.wait(), timeout=pause)
            break
        except asyncio.TimeoutError:
            pass


async def _watchdog() -> None:
    """Fire a one-shot alert if the capture input goes silent for too long
    during active hours -- catches an unplugged stereo or a dead USB capture
    before a day of history is lost. Disabled when AR_WATCHDOG_SILENCE_MIN=0."""
    if config.WATCHDOG_SILENCE_MIN <= 0:
        return
    lo, hi = _parse_hours(config.ACTIVE_HOURS)
    limit = config.WATCHDOG_SILENCE_MIN * 60
    alerted = False
    while not _stop.is_set():
        try:
            await asyncio.wait_for(_stop.wait(), timeout=60)
            break  # _stop was set
        except asyncio.TimeoutError:
            pass
        age = state.signal_age()
        hour = datetime.datetime.now().hour
        active = lo <= hour < hi
        if active and age is not None and age > limit:
            if not alerted:
                mins = int(age // 60)
                await asyncio.to_thread(
                    notify.send, "Audio recognizer quiet",
                    f"No audio signal for {mins} min (check device {config.ALSA_DEVICE}).",
                )
                alerted = True
        elif age is not None and age <= limit:
            alerted = False  # re-arm once signal returns


async def loop_pipeline() -> None:
    st = EMAState(alpha=config.EMA_ALPHA, threshold=config.EMA_THRESHOLD, prune_epsilon=config.EMA_PRUNE_EPSILON)

    # Ping-pong buffers: the next segment records into the file we are NOT
    # currently recognizing, so capture overlaps recognition/enrichment instead
    # of the mic sitting idle through the network work. This tightens how fast a
    # song change is caught -- there's no dead gap between segments now.
    buffers = (config.AUDIO_FILE, config.AUDIO_FILE + ".b")
    idx = 0
    miss_run = 0   # consecutive unidentified segments; short runs don't count
    prev = None    # previous segment (AudioSegment): Shazam gets prev + current
    next_capture = asyncio.create_task(record_and_normalize(buffers[idx]))

    while not _stop.is_set():
        try:
            got = await next_capture
        except Exception:
            log.exception("Capture failed; retrying")
            got = None
        path, level = got if got else (None, None)

        # Start the next recording immediately, on the OTHER buffer, before we
        # spend a few seconds recognizing and looking things up. arecord blocks
        # for RECORD_DURATION, so this both paces the loop and overlaps capture.
        idx ^= 1
        next_capture = asyncio.create_task(record_and_normalize(buffers[idx]))

        if not path:
            prev = None  # a gap breaks the window; don't join across it
            if state.note_silence() >= config.SILENCE_RESET_SEGMENTS:
                # The room has gone quiet. Close out the current play, clear Now
                # Playing, and forget the track so the same song replaying later
                # is logged as a new play.
                await _finalize(time.time())
                state.stop()
                await asyncio.to_thread(publish.stopped)
                await asyncio.to_thread(display_text)
                state_reset(st)
            # A failed capture (busy/misnamed device) can return fast; keep the
            # loop from spinning while the next segment records.
            await asyncio.sleep(config.QUIET_BACKOFF_SEC)
            continue

        state.note_signal()

        # Shazam's signature is built for a 12 s window -- what the phone app
        # sends, and shazamio >= 0.9's default. A lone 6 s clip misses many
        # catalogue tracks the app finds instantly. Keep capturing 6 s so a song
        # change is still caught quickly, but hand Shazam this segment joined to
        # the previous one: a sliding 12 s window, refreshed every 6 s. The local
        # fingerprint still uses the 6 s segment (that's what the cache stores).
        shazam_path = path
        try:
            cur = await asyncio.to_thread(capture.load, path)
            if prev is not None:
                shazam_path = await capture.join_segments([prev, cur], config.AUDIO_FILE + ".join")
            prev = cur
        except Exception as e:
            log.debug("Window join failed; sending the single segment: %s", e)
            prev = None

        # Local recognition first: fingerprint the segment and try to identify
        # it from tracks heard before, so a repeat is resolved from the DB with
        # no Shazam call. On a miss -- or when fpcalc isn't installed -- fall
        # back to Shazam exactly as before. fp_ints is reused below to teach the
        # cache when Shazam is the one that ends up identifying the track.
        fp_ints = None
        track = None
        asked_shazam = False
        if fingerprint.available():
            fp_ints = await asyncio.to_thread(fingerprint.compute, path)
            if fp_ints:
                hit = fingerprint.match(fp_ints)
                if hit:
                    meta, score = hit
                    track = Track(
                        key=None, title=meta["title"], artist=meta["artist"],
                        album=meta.get("album"), genre=meta.get("genre"),
                        duration=meta.get("duration"), cover_url=meta.get("cover_url"),
                    )
                    track._local = True
                    log.debug("Local match %.2f: %s", score, track.ident)
                    # A middling local score is often a different song that
                    # happens to fingerprint alike, so it only counts if Shazam
                    # agrees. Shazam's answer wins; if Shazam hears nothing the
                    # segment is a miss -- those are the quiet/ambient stretches
                    # where the local guess was most often wrong.
                    if score < config.FP_SURE_THRESHOLD:
                        shz = await recognize(shazam_path)
                        asked_shazam = True
                        if shz and shz.match_key != track.match_key:
                            log.info("Local match %.2f overruled by Shazam: %s -> %s",
                                     score, track.ident, shz.ident)
                        elif not shz:
                            log.debug("Local match %.2f unconfirmed (Shazam: no match): %s",
                                      score, track.ident)
                        track = shz
        if track is None and not asked_shazam:
            # The old quiet-only 12 s retry is gone: every request is now the
            # 12 s window, so a second call per miss would only double traffic.
            track = await recognize(shazam_path)

        if not track:
            # A track "counts as unmatched" only when audio stays unidentifiable
            # for a sustained run -- brief gaps between/within recognized songs
            # (talking, intros, transitions) don't penalize the match rate.
            miss_run += 1
            if miss_run >= config.UNMATCHED_MIN_SEGMENTS:
                await asyncio.to_thread(record_segment, False)
            # No trailing sleep -- the next segment is already recording.
            continue

        miss_run = 0
        await asyncio.to_thread(record_segment, True)
        # Apply any learned correction to the raw recognition before it votes or
        # is displayed/saved, so a fixed mis-ID stays fixed.
        track.artist, track.title = corrections.apply(track.artist, track.title)

        if st.update(track.match_key):
            # Close out the play we're leaving (listened_seconds + scrobble).
            now = time.time()
            await _finalize(now)

            # Fill album/genre/duration that Shazam left blank (Last.fm, with a
            # MusicBrainz duration fallback). Off the loop: it does blocking
            # HTTP. Cached, so a song on repeat is only ever looked up once. A
            # local match already carries enriched metadata, so skip it there.
            if config.ENRICH_ENABLED and not getattr(track, "_local", False):
                await asyncio.to_thread(enrich_track, track)

            # A user-pinned release (chosen in the console) wins over whatever the
            # recognizer attributed the song to.
            _ov = await asyncio.to_thread(get_album_override, track.artist, track.title)
            if _ov and _ov.get("album"):
                track.album = _ov["album"]
                if _ov.get("cover_url"):
                    track.cover_url = _ov["cover_url"]

            # Shazam sometimes matches a variant of the song with no artwork;
            # reuse the cover from an earlier play of the same song.
            if not track.cover_url:
                prev = await asyncio.to_thread(find_cover, track.title, track.artist)
                if prev:
                    track.cover_url = prev["cover_url"]
                    track.album = track.album or prev.get("album")
                    log.debug("No cover from recognizer; reusing one from an earlier play")

            log.info("Now playing: %s [dur=%s]", track.ident, track.duration)

            # Context is read BEFORE the insert, so 'plays' is the count before
            # this play and 'play #N' comes out right.
            ctx = await asyncio.to_thread(get_now_context, track.title, track.artist)
            play_id = await asyncio.to_thread(
                save_track,
                track.title,
                track.artist,
                track.album,     # was hardcoded None
                track.genre,     # was hardcoded None
                track.duration,  # was track.get('duration'), a key that never exists
                track.cover_url,
            )
            state.set_now_playing(
                track, play_id,
                {"plays": ctx["plays"] + 1, "last_heard": ctx["last_played"]},
            )

            # Teach the local cache: when Shazam is what identified this track,
            # store its metadata + this segment's fingerprint so the next time
            # it plays we resolve it locally. (Skipped when it was already a
            # local hit -- nothing new to learn.)
            if fp_ints is not None and not getattr(track, "_local", False):
                meta = {"title": track.title, "artist": track.artist,
                        "album": track.album, "genre": track.genre,
                        "duration": track.duration, "cover_url": track.cover_url}
                await asyncio.to_thread(fingerprint.remember, track.match_key, meta, fp_ints)

            # External side effects, all no-ops unless configured.
            await asyncio.to_thread(scrobble.now_playing, track.artist, track.title,
                                    track.album, track.duration)
            await asyncio.to_thread(autoplaylist.note_played, track.artist,
                                    track.title, track.album)
            await asyncio.to_thread(publish.now_playing, {
                "title": track.title, "artist": track.artist, "album": track.album,
                "genre": track.genre, "duration": track.duration,
                "cover_url": track.cover_url,
            })

            await _show(track)
            if not track.cover_url and config.COVER_LOOKUP:
                # Neither the recognizer nor an earlier play had a cover: look
                # one up online without holding up recognition.
                _background(_lookup_cover(track, play_id))
        elif track.cover_url and state.set_cover(track.cover_url, track.album):
            # Same song still playing, but it started without artwork and this
            # segment's match has some: put it on screen and on the play row.
            play_id, _started, _cur = state.current_play_meta()
            log.info("Cover art found for %s", track.ident)
            await asyncio.to_thread(update_play_cover, play_id, track.cover_url, track.album)
            await _show(track)


_tasks: set = set()


def _background(coro) -> None:
    """Run a coroutine alongside the loop, keeping a reference until it's done."""
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _lookup_cover(track, play_id) -> None:
    """Find a cover online for a play that has none; save it, and show it if the
    song is still playing."""
    try:
        url = await asyncio.to_thread(cover_lookup.find, track.artist, track.title)
        if not url:
            return
        await asyncio.to_thread(update_play_cover, play_id, url)
        current_id, _started, _cur = state.current_play_meta()
        if current_id == play_id and state.set_cover(url):
            track.cover_url = url
            await _show(track)
    except Exception:
        log.exception("Cover lookup failed for %s", track.ident)


async def _show(track) -> None:
    """Put the track's cover on the display, or its title if there's none."""
    if track.cover_url:
        # covers.get_bytes resolves from disk, then the DB, then a
        # one-time download (which it also files to both) -- so once the
        # art is cached the physical display never hits the internet
        # either, not just the web archive.
        data = await asyncio.to_thread(covers.get_bytes, track.cover_url)
        if data:
            await asyncio.to_thread(resize_and_display, data)
            return
    await asyncio.to_thread(display_text, track.title)


def start_flask() -> None:
    app = create_app()
    # use_reloader=False: Werkzeug's reloader installs signal handlers, and
    # app.run(debug=True) from a non-main thread raises
    # "ValueError: signal only works in main thread".
    app.run(host=config.FLASK_HOST, port=config.FLASK_PORT, debug=config.FLASK_DEBUG,
            use_reloader=False, threaded=True)


async def _run() -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop.set)
        except NotImplementedError:  # non-POSIX
            signal.signal(sig, lambda *_: _stop.set())

    pipeline = asyncio.create_task(loop_pipeline())
    watchdog = asyncio.create_task(_watchdog())
    autopl = asyncio.create_task(_autoplaylist_worker())
    await _stop.wait()
    log.info("Shutting down...")
    for task in (pipeline, watchdog, autopl):
        task.cancel()
    for task in (pipeline, watchdog, autopl):
        try:
            await task
        except asyncio.CancelledError:
            pass


def main() -> int:
    setup_logging(banner=True)
    try:
        config.validate()
    except config.ConfigError as e:
        log.error("%s", e)
        return 2

    Thread(target=start_flask, name="flask", daemon=True).start()
    log.info("Web UI on http://%s:%d", config.FLASK_HOST, config.FLASK_PORT)

    # Apply migrations and load learned corrections before the loop starts.
    ensure_schema()
    corrections.load()
    if fingerprint.available():
        fingerprint.load()
    from .services import local_library
    # The folder scan can take minutes on a network mount: run it in the
    # background so recognition starts now; lookups skip it until it's ready.
    local_library.start_background_scan()

    display_text()
    try:
        asyncio.run(_run())
    finally:
        # The old handle_exit() called sys.exit(0) straight from the signal
        # handler and never reaped feh, so a viewer survived every restart.
        shutdown_display()
    return 0


if __name__ == "__main__":
    sys.exit(main())
