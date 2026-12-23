"""Render the Unemployer host throughout the video using narration amplitude."""
from array import array
from math import ceil, sqrt
from pathlib import Path
import subprocess

from PIL import Image


def host_frames(segments, audio, duration, directory, settings, ffmpeg, creationflags):
    sheet = Path(settings["paths"]["assets_dir"]) / "mascot" / "scout-female.png"
    if not sheet.is_file():
        raise FileNotFoundError(f"Unemployer mascot artwork is missing: {sheet}")

    # 80 ms cells align with the concat demuxer's default 25 fps time base.
    step = 0.08
    count = max(1, ceil(duration / step))
    sample_rate = 8000
    samples = array("h")
    samples.frombytes(subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(Path(audio).resolve()), "-t", str(duration),
         "-vn", "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "pipe:1"],
        stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30,
        creationflags=creationflags,
    ).stdout)
    levels = []
    width = int(sample_rate * step)
    for index in range(count):
        window = samples[index * width:(index + 1) * width]
        levels.append(sqrt(sum(value * value for value in window) / max(1, len(window))))
    reference = sorted(levels)[int((count - 1) * 0.85)]
    reference = max(reference, 200)

    with Image.open(segments[0][0]) as image:
        background_width = image.width
    with Image.open(sheet) as image:
        art = image.convert("RGBA")
    poses = []
    for index in range(3):
        cell = art.crop((index * art.width // 3, 0, (index + 1) * art.width // 3, art.height))
        cell = cell.crop(cell.getchannel("A").getbbox())
        side = round(background_width * 0.31)
        poses.append(cell.resize((side, round(cell.height * side / cell.width)), Image.Resampling.LANCZOS))

    rendered = {}
    position = 0.0
    elapsed = 0.0
    for scene, length in segments:
        elapsed += length
        end = round(elapsed / 0.04) * 0.04
        while end - position > 0.00001:
            index = min(count - 1, int((position + 0.00001) / step))
            level = levels[index]
            pose = 0 if index == 0 or level < reference * 0.16 else 1 if level < reference * 0.7 else 2
            key = (scene, pose)
            if key not in rendered:
                with Image.open(scene) as image:
                    frame = image.convert("RGBA")
                sprite = poses[pose]
                frame.alpha_composite(sprite, (0, frame.height - sprite.height))
                path = directory / f"host-{len(rendered):03d}.png"
                frame.convert("RGB").save(path, compress_level=1)
                rendered[key] = path
            next_position = min(end, (index + 1) * step) if index < count - 1 else end
            yield rendered[key], next_position - position
            position = next_position
