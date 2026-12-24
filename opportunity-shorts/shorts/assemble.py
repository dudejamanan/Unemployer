from __future__ import annotations

import logging
import subprocess
from tempfile import TemporaryDirectory
import os

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
from pathlib import Path
from typing import Optional

from .settings import load_shorts_settings

logger = logging.getLogger(__name__)



def _binary(name):
    """Resolve ffmpeg/ffprobe without depending on a PATH entry that can move.

    Order: explicit env var, configured paths.ffmpeg_dir, PATH, then the ffmpeg
    bundled with imageio-ffmpeg as a last resort (it ships no ffprobe).
    """
    import os
    import shutil
    override = os.environ.get(name.upper() + '_BINARY')
    if override and Path(override).is_file():
        return str(Path(override))
    try:
        from .settings import load_shorts_settings
        folder = (load_shorts_settings().get('paths', {}) or {}).get('ffmpeg_dir')
    except Exception:  # noqa: BLE001 - never let configuration break assembly
        folder = None
    if folder:
        for suffix in ('.exe', ''):
            candidate = Path(folder) / (name + suffix)
            if candidate.is_file():
                return str(candidate)
    found = shutil.which(name)
    if found:
        return found
    if name == 'ffmpeg':
        try:
            import imageio_ffmpeg
            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:  # noqa: BLE001 - fall through to a clear error
            pass
    return name

def assemble_video(
    scene_paths: list[Path],
    audio_path: Path,
    output_path: Path,
    word_timestamps: list[dict],
    music_path: Optional[Path] = None,
    settings: Optional[dict] = None
) -> Path:
    """
    Assemble scenes, audio, and optional music into a final video using FFmpeg.

    Args:
        scene_paths: List of scene image paths in order
        audio_path: Path to voiceover audio (MP3)
        output_path: Path for final video output (MP4)
        word_timestamps: List of word timestamps for captions
        music_path: Optional path to background music
        settings: Settings dict

    Returns:
        Path to assembled video
    """
    settings = settings or load_shorts_settings()
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    from .captions import write_captions
    cfg = settings["assembly"]
    accent = str(cfg.get("accent", "#79efbc")).lstrip("#")
    total_duration = _get_audio_duration(audio_path)
    if not scene_paths:
        raise ValueError("At least one scene is required")
    if not cfg["min_duration"] <= total_duration <= cfg["max_duration"]:
        raise ValueError(f"Voice duration {total_duration:.1f}s outside configured limits")
    output_path = output_path.resolve()
    concat_file = output_path.with_suffix(".concat.txt")
    boundaries = [0.0]
    # A caller that knows when each scene's subject is spoken (a numbered list) can
    # pin the cuts there; otherwise fall back to the fixed single-listing rhythm.
    pinned = cfg.get("scene_starts")
    edges = [float(t) for t in pinned or []] + [total_duration]
    if pinned and len(pinned) == len(scene_paths) and edges[0] == 0 and all(
            b - a >= cfg.get("min_scene_seconds", 0) for a, b in zip(edges, edges[1:])):
        boundaries = edges[:-1]
    for i in range(len(boundaries), len(scene_paths)):
        fractions = [0.10, 0.32, 0.60, 0.85] if len(scene_paths) == 5 else None
        target = total_duration * (fractions[i-1] if fractions else i / len(scene_paths))
        candidates = [float(t["start"]) for t in word_timestamps
                      if boundaries[-1] + cfg["min_scene_seconds"] < float(t["start"]) < total_duration]
        boundaries.append(min(candidates, key=lambda t: abs(t-target)) if candidates else target)
    boundaries.append(total_duration)
    def quoted(path):
        return Path(path).resolve().as_posix().replace("'", "'\\''")
    segments = [(path, boundaries[i+1] - boundaries[i]) for i, path in enumerate(scene_paths)]
    mascot_enabled = cfg.get("mascot_intro", False)
    workspace = None
    animated_segments = []
    for path, duration in segments:
        motion = Path(path).with_suffix(".motion")
        frames = sorted(motion.glob("*.png")) if motion.is_dir() else []
        step = 0.04 if len(frames) == 18 else 0.08
        if frames and duration >= len(frames) * step + 0.04:
            animated_segments.extend((frame, step) for frame in frames)
            duration -= len(frames) * step
        # Cut straight to the next card. Playing the entrance backwards left an empty
        # frame at every change, which reads as the video ending.
        animated_segments.append((path, duration))
    segments = animated_segments
    if mascot_enabled:
        from .render.mascot import host_frames

        workspace = TemporaryDirectory(prefix="mascot-", dir=output_path.parent)
        segments = list(host_frames(segments, audio_path, total_duration, Path(workspace.name),
                                   settings, _binary("ffmpeg"), _NO_WINDOW))
    content = "".join(f"file '{quoted(path)}'\nduration {duration:.6f}\n"
                      for path, duration in segments)
    content += f"file '{quoted(segments[-1][0])}'\n"
    concat_file.write_text(content, encoding="utf-8")
    vf = (f"scale={cfg['width']}:{cfg['height']}:force_original_aspect_ratio=decrease,"
          f"pad={cfg['width']}:{cfg['height']}:(ow-iw)/2:(oh-ih)/2,fps={cfg['fps']}")
    if cfg.get('subtle_motion') and not mascot_enabled:
        vf += (f",zoompan=z='min(zoom+0.00008,1.025)':x='iw/2-iw/zoom/2':"
               f"y='ih/2-ih/zoom/2':d=1:s={cfg['width']}x{cfg['height']}:fps={cfg['fps']}")
    if mascot_enabled and len(boundaries) > 2:
        # A short accent marks each card change without dimming text or captions.
        cuts = "+".join(f"between(t,{cut:.3f},{cut+0.12:.3f})" for cut in boundaries[1:-1])
        vf += f",drawbox=x=0:y=0:w=iw:h=7:color=0x{accent}:t=fill:enable='{cuts}'"
    if cfg.get("ambient_brand") and any(Path(path).with_suffix(".motion").is_dir() for path in scene_paths):
        # Replace only the flat template backdrop. Text, artwork and cards remain opaque.
        rate = cfg["fps"]
        w, h = cfg["width"], cfg["height"]
        glow = "exp(-6*((X/W-.68-.20*sin(T*.30))^2+(Y/H-.55-.23*cos(T*.19))^2))"
        points = "pow(max(0,cos(X*.41+T*.16)*cos(Y*.36-T*.12)),42)"
        vf += (",format=rgba,colorkey=0x101c28:0.012:0[art];"
               f"nullsrc=s=108x192:r={rate},format=gbrp,"
               f"geq=r='14+8*{glow}+6*{points}':g='25+28*{glow}+9*{points}':"
               f"b='39+26*{glow}+10*{points}',scale={w}:{h}:flags=bilinear[ambient];"
               "[ambient][art]overlay=shortest=1")
        # A slim moving rail shows elapsed time above the caption area.
        vf += (f"[scene];color=c=0x{accent}:s={int(w*.77)//2*2}x4:r={rate}[rail];"
               f"[scene][rail]overlay=x='-{int(w*.77)}+{int(w*.77)}*min(t/{total_duration:.4f},1)':"
               f"y={int(h*.126)}:shortest=1")
    if word_timestamps:
        captions = output_path.with_suffix(".ass")
        write_captions(word_timestamps, captions, settings)
        vf += f",ass=filename='{captions.name}'"
    sound_bed = None
    if not music_path and cfg.get("sound_design"):
        from .soundbed import write_bed
        sound_bed = output_path.with_suffix(".bed.wav")
        reveals = [t for t in cfg.get("reveal_times") or [] if t < total_duration]
        write_bed(sound_bed, total_duration, [c for c in boundaries[1:-1] if c not in reveals], reveals)
        music_path = sound_bed
    cmd = [_binary("ffmpeg"), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
           "-i", str(Path(audio_path).resolve())]
    if music_path:
        gain = max(-22, min(-18, cfg["music_duck_db"]))
        cmd += ["-stream_loop", "-1", "-i", str(Path(music_path).resolve()),
                "-filter_complex", f"[1:a]loudnorm=I=-16:TP=-1.5:LRA=11[voice];[2:a]volume={gain}dB[music];[voice][music]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.89:level=0[a]",
                "-map", "0:v", "-map", "[a]"]
    else:
        cmd += ["-map", "0:v", "-map", "1:a", "-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    cmd += ["-vf", vf, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", cfg["preset"],
            "-crf", str(cfg["crf"]), "-c:a", "aac", "-b:a", cfg["audio_bitrate"],
            "-t", str(total_duration), "-movflags", "+faststart", str(output_path)]
    try:
        subprocess.run(cmd, cwd=output_path.parent, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, capture_output=True, check=True, timeout=600)
        if mascot_enabled:
            subprocess.run(
                [_binary("ffmpeg"), "-v", "error", "-y", "-i", str(output_path),
                 "-frames:v", "1", str(output_path.parent / "thumbnail.png")],
                stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, capture_output=True,
                check=True, timeout=30,
            )
    finally:
        if workspace is not None:
            workspace.cleanup()
        concat_file.unlink(missing_ok=True)
        if sound_bed is not None:
            sound_bed.unlink(missing_ok=True)
    return output_path


def _get_audio_duration(audio_path: Path) -> float:
    result = subprocess.run([_binary("ffprobe"), "-v", "error", "-show_entries", "format=duration",
                             "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path)],
                            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, capture_output=True, text=True, check=True)
    duration = float(result.stdout.strip())
    if duration <= 0:
        raise ValueError("Audio duration must be positive")
    return duration


assemble_with_captions = assemble_video


def check_ffmpeg() -> bool:
    """Check if FFmpeg is available on PATH."""
    try:
        subprocess.run([_binary("ffmpeg"), "-version"], stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, capture_output=True, check=True)
        return True
    except (subprocess.CalledProcessError, OSError):
        return False


def check_ffprobe() -> bool:
    """Check if FFprobe is available on PATH."""
    try:
        subprocess.run([_binary("ffprobe"), "-version"], stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, capture_output=True, check=True)
        return True
    except (subprocess.CalledProcessError, OSError):
        return False
