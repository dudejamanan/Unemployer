from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import subprocess
import os

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .models import VoiceoverLine
from .settings import load_shorts_settings

logger = logging.getLogger(__name__)


@dataclass
class TTSResult:
    """Result of text-to-speech generation."""
    audio_path: str  # Path to MP3 file
    duration_seconds: float
    word_timestamps: list[dict]  # [{"word": "hello", "start": 0.0, "end": 0.5}, ...]


def _get_cache_key(text: str, voice: str) -> str:
    """Generate cache key for text+voice combination."""
    raw = f"{text}|{voice}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _get_cache_dir(settings: dict) -> Path:
    """Get cache directory for TTS audio."""
    cache_dir = Path(settings["paths"]["output_dir"]) / "cache" / "tts"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


async def _generate_with_edge_tts(text: str, voice: str, output_path: Path) -> list[dict]:
    import edge_tts
    communicate = edge_tts.Communicate(text, voice, boundary="WordBoundary")
    timestamps = []
    with output_path.open("wb") as audio:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start = chunk["offset"] / 10_000_000
                timestamps.append({"word": chunk["text"], "start": start,
                                   "end": start + chunk["duration"] / 10_000_000})
    if not output_path.stat().st_size:
        raise RuntimeError("TTS returned empty audio")
    return timestamps


def _ffmpeg() -> str:
    """Share the assembly module's binary resolution."""
    from .assemble import _binary
    return _binary("ffmpeg")


def _normalize_loudness(input_path: Path, output_path: Path) -> None:
    """Normalize audio loudness using ffmpeg loudnorm filter."""
    try:
        subprocess.run(
            [
                _ffmpeg(), "-y", "-i", str(input_path),
                "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                "-b:a", "128k",
                str(output_path)
            ],
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, capture_output=True, check=True
        )
    except subprocess.CalledProcessError as e:
        logger.warning(f"Loudness normalization failed: {e}")
        # Fallback: just copy the file
        import shutil
        shutil.copy(input_path, output_path)


def _estimate_word_timestamps(text: str, duration: float) -> list[dict]:
    """
    Estimate word timestamps based on duration and word count.
    This is a fallback when edge-tts doesn't provide precise word boundaries.
    """
    words = text.split()
    if not words:
        return []

    # Distribute time evenly among words (rough approximation)
    time_per_word = duration / len(words)
    timestamps = []
    current_time = 0.0

    for word in words:
        timestamps.append({
            "word": word,
            "start": current_time,
            "end": current_time + time_per_word
        })
        current_time += time_per_word

    return timestamps


TRANSIENT_RE = re.compile(
    r"(?:403|429|500|502|503|504)|timed out|timeout|temporar|"
    r"connect|handshake|ssl|reset by peer|empty audio|too many requests",
    re.I,
)


def _candidate_voices(voice, settings):
    """Requested voice first; other configured voices are last-resort substitutes."""
    configured = settings.get("voices", {}) or {}
    ordered = [voice]
    for key in ("male", "female"):
        value = configured.get(key)
        if isinstance(value, str) and value.strip():
            ordered.append(value.strip())
    seen = set()
    return [v for v in ordered if not (v in seen or seen.add(v))]


def _is_transient(exc) -> bool:
    """Edge TTS rate limits, refused handshakes and dropped sockets recover on retry."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
        return True
    return bool(TRANSIENT_RE.search(str(exc)))


# Runs inside the Audaxity environment. Kokoro reports when it speaks each token, which
# the shared engine's bytes-only helper discards; captions and cuts need those times.
KOKORO_PROGRAM = '''
import json, sys
import numpy, soundfile
from app.services.lecture_voice_service import KokoroEngine, KOKORO_LANGUAGES, SAMPLE_RATE
text = sys.stdin.buffer.read().decode("utf-8")
pipeline = KokoroEngine().pipeline(KOKORO_LANGUAGES[sys.argv[3]])
chunks, tokens, offset = [], [], 0.0
for result in pipeline(text, voice=sys.argv[4], speed=float(sys.argv[5])):
    audio = numpy.asarray(result.audio, dtype="float32")
    for token in result.tokens or []:
        if token.start_ts is not None and token.end_ts is not None:
            tokens.append([token.text, offset + float(token.start_ts), offset + float(token.end_ts)])
    chunks.append(audio)
    offset += len(audio) / SAMPLE_RATE
soundfile.write(sys.argv[1], numpy.concatenate(chunks), SAMPLE_RATE)
open(sys.argv[2], "w", encoding="utf-8").write(json.dumps(tokens))
'''


def align_tokens(text, tokens, duration):
    """Exactly one timestamp per whitespace word, from the engine's own token times.

    Returns None when too few words were matched to trust the alignment.
    """
    words = [(m.group(), m.start(), m.end()) for m in re.finditer(r'\S+', text)]
    spans, cursor = [], 0
    for token, start, end in tokens:
        token = str(token).strip()
        found = text.find(token, cursor) if token else -1
        if found < 0 or found - cursor > 40:
            continue
        spans.append((found, found + len(token), float(start), float(end)))
        cursor = found + len(token)
    times = []
    for _, left, right in words:
        # Punctuation tokens carry the pause after a word; they must not stretch it.
        inside = [s for s in spans if s[0] < right and s[1] > left and re.search(r'\w', text[s[0]:s[1]])]
        times.append((inside[0][2], inside[-1][3]) if inside else None)
    if not words or sum(t is not None for t in times) < 0.8 * len(words):
        return None
    result, previous = [], 0.0
    for index, (word, _, _) in enumerate(words):
        if times[index]:
            start, end = times[index]
        else:
            following = next((t[0] for t in times[index + 1:] if t), duration)
            start, end = previous, following
        start = max(previous, min(start, duration))
        end = max(start, min(end, duration))
        result.append({"word": word, "start": start, "end": end})
        previous = end
    return result


def _generate_with_audaxity(text, settings, cache_dir, use_cache):
    from tempfile import TemporaryDirectory
    from .assemble import _get_audio_duration

    cfg = settings["voices"]["audaxity"]
    root = Path(cfg["root"]).resolve()
    python = root / ".venv" / "Scripts" / "python.exe"
    if not python.is_file():
        raise RuntimeError(f"Audaxity Python environment missing: {python}")
    language = cfg.get("language", "en-US")
    voice = cfg.get("voice", "af_heart")
    speed = float(cfg.get("speed", 1.0))
    key = _get_cache_key(text, f"audaxity-kokoro-v2|{root}|{language}|{voice}|{speed}")
    audio = cache_dir / f"{key}.mp3"
    metadata = cache_dir / f"{key}.json"
    if not use_cache or not audio.is_file() or not metadata.is_file():
        with TemporaryDirectory(dir=cache_dir) as directory:
            wav = Path(directory) / "narration.wav"
            mp3 = wav.with_suffix(".mp3")
            token_file = wav.with_suffix(".json")
            process = subprocess.run(
                [str(python), "-c", KOKORO_PROGRAM, str(wav.resolve()), str(token_file.resolve()),
                 language, voice, str(speed)],
                input=text.encode("utf-8"), capture_output=True, cwd=root,
                env={**os.environ, "HF_HUB_OFFLINE": "1"},
                creationflags=_NO_WINDOW, timeout=int(cfg.get("timeout_seconds", 180)),
            )
            if process.returncode or not wav.is_file():
                detail = process.stderr.decode("utf-8", errors="replace").strip().splitlines()
                raise RuntimeError("Audaxity Kokoro failed: " + (detail[-1] if detail else "no audio"))
            subprocess.run(
                [_ffmpeg(), "-y", "-i", str(wav), "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                 "-b:a", "128k", str(mp3)], stdin=subprocess.DEVNULL,
                creationflags=_NO_WINDOW, capture_output=True, check=True, timeout=60,
            )
            _get_audio_duration(mp3)
            mp3.replace(audio)
            metadata.write_text(token_file.read_text(encoding="utf-8") if token_file.is_file() else "[]",
                                encoding="utf-8")
    duration = _get_audio_duration(audio)
    timestamps = align_tokens(text, json.loads(metadata.read_text(encoding="utf-8")), duration)
    if timestamps is None:
        logger.warning("Narration timings could not be aligned; captions use an even estimate")
        timestamps = _estimate_word_timestamps(text, duration)
    return TTSResult(str(audio), duration, timestamps)


async def generate_tts(
    text: str,
    voice: Optional[str] = None,
    settings: Optional[dict] = None,
    use_cache: bool = True
) -> TTSResult:
    """
    Generate text-to-speech audio with word timestamps.

    Args:
        text: Text to convert to speech
        voice: Edge-tts voice name (e.g., "en-IN-NeerjaNeural")
        settings: Settings dict (loaded from config if None)
        use_cache: Whether to use cached audio if available

    Returns:
        TTSResult with audio path, duration, and word timestamps
    """
    settings = settings or load_shorts_settings()
    voice = voice or settings["voices"]["male"]
    if not text.strip():
        raise ValueError("Narration text cannot be empty")
    from .assemble import _get_audio_duration
    cache_dir = _get_cache_dir(settings)
    voice_settings = settings.get("voices", {}) or {}
    if voice_settings.get("provider") == "audaxity":
        return await asyncio.to_thread(_generate_with_audaxity, text, settings, cache_dir, use_cache)
    candidates = _candidate_voices(voice, settings)

    def cache_hit(candidate):
        key = _get_cache_key(text, candidate)
        audio, meta = cache_dir / f"{key}.mp3", cache_dir / f"{key}.json"
        if use_cache and audio.exists() and meta.exists():
            return TTSResult(str(audio), _get_audio_duration(audio),
                             json.loads(meta.read_text(encoding="utf-8")))
        return None

    # Any previously rendered narration of this text is preferable to a new request.
    for candidate in candidates:
        hit = cache_hit(candidate)
        if hit is not None:
            return hit

    attempts = max(1, int(voice_settings.get("max_attempts", 4)))
    backoff = [float(x) for x in voice_settings.get("retry_backoff_seconds", (3, 9, 20))]
    last = None
    for attempt in range(attempts):
        # Keep the configured narrator; substitute a voice only as a last resort.
        candidate = voice if attempt < attempts - 1 or len(candidates) == 1 else candidates[-1]
        key = _get_cache_key(text, candidate)
        cached_path, metadata = cache_dir / f"{key}.mp3", cache_dir / f"{key}.json"
        temp_path = cache_dir / f"{key}_temp.mp3"
        try:
            timestamps = await asyncio.wait_for(
                _generate_with_edge_tts(text, candidate, temp_path), timeout=90)
            _normalize_loudness(temp_path, cached_path)
            duration = _get_audio_duration(cached_path)
            timestamps = timestamps or _estimate_word_timestamps(text, duration)
            metadata.write_text(json.dumps(timestamps, ensure_ascii=False), encoding="utf-8")
            if candidate != voice:
                logger.warning("Narration used substitute voice %s after %s failed", candidate, voice)
            return TTSResult(str(cached_path), duration, timestamps)
        except Exception as exc:  # noqa: BLE001 - classified below
            last = exc
            cached_path.unlink(missing_ok=True)
            if not _is_transient(exc) or attempt + 1 >= attempts:
                raise
            delay = backoff[min(attempt, len(backoff) - 1)]
            logger.warning("TTS attempt %s/%s failed (%s); retrying in %ss",
                           attempt + 1, attempts, exc, delay)
            await asyncio.sleep(delay)
        finally:
            temp_path.unlink(missing_ok=True)
    raise RuntimeError(f"TTS failed after {attempts} attempts: {last}")


def get_voice_for_post(post_index: int, settings: Optional[dict] = None) -> str:
    """
    Get voice name for a post, alternating between male/female if configured.
    """
    settings = settings or load_shorts_settings()
    if settings["voices"]["alternate"]:
        return settings["voices"]["female"] if post_index % 2 == 0 else settings["voices"]["male"]
    return settings["voices"]["male"]


async def generate_voiceover(
    lines: list[VoiceoverLine],
    voice: Optional[str] = None,
    settings: Optional[dict] = None
) -> tuple[str, float, list[dict]]:
    """
    Generate voiceover for multiple lines and concatenate them.

    Args:
        lines: List of VoiceoverLine objects
        voice: Edge-tts voice name
        settings: Settings dict

    Returns:
        (audio_path, total_duration, all_word_timestamps)
    """
    if not lines:
        raise ValueError("Narration lines cannot be empty")
    result = await generate_tts(" ".join(line.text for line in lines), voice, settings)
    # Assign line boundaries from the continuous narration's word timings.
    offset = 0
    for line in lines:
        count = len(line.text.split())
        group = result.word_timestamps[offset:offset+count]
        if group:
            line.start_seconds, line.end_seconds = group[0]["start"], group[-1]["end"]
        offset += count
    return result.audio_path, result.duration_seconds, result.word_timestamps
