import asyncio
import logging
import os

from pydub import AudioSegment
from pydub.effects import normalize

from .. import config

log = logging.getLogger("audio_recognition.audio")


async def _arecord(path: str) -> bool:
    """Record one segment. Returns True on success."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "arecord",
            "-f", "S16_LE",
            "-c", str(config.CAPTURE_CHANNELS),
            "-r", str(config.SAMPLE_RATE),
            "-D", config.ALSA_DEVICE,
            "-d", str(config.RECORD_DURATION),
            path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        log.error("arecord not found on PATH -- install alsa-utils")
        return False

    _, stderr = await proc.communicate()

    # The old code ignored the return code entirely. When the ALSA device was
    # busy or misnamed, arecord failed and we either re-decoded the *previous*
    # segment (recognizing the same six seconds over and over) or blew up with
    # an uncaught CouldntDecodeError that killed the whole event loop.
    if proc.returncode != 0:
        msg = (stderr or b"").decode(errors="replace").strip()
        log.error("arecord failed (rc=%s, device=%s): %s", proc.returncode, config.ALSA_DEVICE, msg)
        return False
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        log.error("arecord produced no data at %s", path)
        return False
    return True


def _process(path: str):
    """Blocking decode + normalize. Run this in a worker thread.

    Returns (path, recorded_dBFS) -- the level is what the segment came in at,
    before normalization, so the caller can tell a quiet source from a loud one."""
    try:
        raw = AudioSegment.from_wav(path)
    except Exception as e:
        log.warning("Could not decode %s: %s", path, e)
        return None

    if len(raw) == 0:
        log.warning("Empty recording")
        return None

    # Line-in is typically stereo; recognition (and the fingerprint cache) work
    # on mono, so fold it down before measuring level or exporting.
    if raw.channels > 1:
        raw = raw.set_channels(1)

    log.debug("Recorded dBFS: %.2f", raw.dBFS)
    if raw.dBFS < config.SILENCE_THRESHOLD_DB:  # -inf for pure silence, compares fine
        log.info("Audio below %.1f dBFS; skipping segment", config.SILENCE_THRESHOLD_DB)
        return None

    try:
        norm = normalize(raw, headroom=config.NORMALIZATION_HEADROOM_DB)
        # Peak now sits at -config.NORMALIZATION_HEADROOM_DB. Clamp the average-level
        # boost so the peak cannot be driven past -config.PEAK_MARGIN_DB. The old code
        # normalized to -14 dBFS peak and then boosted until the *average* hit
        # -10 dBFS, which pushed peaks well past 0 and hard-clipped int16 --
        # exactly the kind of distortion that ruins a Shazam fingerprint.
        max_boost = max(0.0, config.NORMALIZATION_HEADROOM_DB - config.PEAK_MARGIN_DB)
        wanted = config.DESIRED_AVG_DBFS - norm.dBFS
        boost = max(0.0, min(wanted, max_boost))
        if boost > 0:
            norm = norm + boost
        log.debug("Normalized dBFS: %.2f (boost %.2f dB, cap %.2f dB)", norm.dBFS, boost, max_boost)
        norm.export(path, format="wav")
    except Exception as e:
        log.warning("Normalization failed, using raw audio: %s", e)

    return path, raw.dBFS


def _join(paths_and_segments, dest: str):
    """Blocking: concatenate segments and write them to dest. Each piece is an
    AudioSegment or a path to an (already normalized) WAV."""
    out = None
    for p in paths_and_segments:
        seg = p if isinstance(p, AudioSegment) else AudioSegment.from_wav(p)
        out = seg if out is None else out + seg
    out.export(dest, format="wav")
    return dest


def load(path: str):
    """Blocking: read a normalized segment into memory (so it survives the
    ping-pong buffer being overwritten by the next capture)."""
    return AudioSegment.from_wav(path)


async def join_segments(pieces, dest: str) -> str:
    return await asyncio.to_thread(_join, pieces, dest)


async def record_and_normalize(dest: str | None = None):
    """Record one segment and return (path, recorded_dBFS), or None if unusable.

    dest lets the caller ping-pong between two files so the NEXT segment can
    record while the current one is still being recognized. With a single shared
    config.AUDIO_FILE that overlap is impossible -- the next arecord would overwrite the
    clip we're mid-match on.
    """
    path = dest or config.AUDIO_FILE
    if not await _arecord(path):
        return None
    # pydub decode/normalize/export is synchronous CPU+disk work. Off the loop.
    return await asyncio.to_thread(_process, path)
