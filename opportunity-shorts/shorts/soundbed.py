"""An original, synthesised music bed with cut accents: no licences, no downloads.

Everything here is generated from sine waves and filtered noise, so a Short can carry
sound design without a Content ID risk. The bed is quiet by design; assembly mixes it
well under the narrator.
"""
from pathlib import Path
import wave

import numpy as np

RATE = 44100
BPM = 104
# A minor-ish four chord loop, voiced low so it stays clear of the speech band.
CHORDS = [(110.0, 164.81, 261.63), (87.31, 130.81, 220.0),
          (130.81, 196.0, 329.63), (98.0, 146.83, 246.94)]


def _place(track, sound, at, gain=1.0):
    start = int(max(0.0, at) * RATE)
    end = min(len(track), start + len(sound))
    if end > start:
        track[start:end] += sound[:end - start] * gain


def _kick():
    t = np.arange(int(0.22 * RATE)) / RATE
    return np.sin(2 * np.pi * (48 * t + 14 * (1 - np.exp(-t * 32)) / 3.2)) * np.exp(-t * 17)


def _hat(rng):
    t = np.arange(int(0.05 * RATE)) / RATE
    return np.diff(rng.standard_normal(len(t)), prepend=0) * np.exp(-t * 90) * 0.4


def _pluck(frequency):
    t = np.arange(int(0.42 * RATE)) / RATE
    return (np.sin(2 * np.pi * frequency * t) + 0.35 * np.sin(4 * np.pi * frequency * t)) * np.exp(-t * 9)


def _whoosh(rng):
    n = int(0.30 * RATE)
    noise = rng.standard_normal(n)
    noise = np.convolve(noise, np.ones(14) / 14, 'same')  # Soften the top end.
    return noise * np.sin(np.pi * np.linspace(0, 1, n)) ** 3


def _chime():
    t = np.arange(int(0.7 * RATE)) / RATE
    first = np.sin(2 * np.pi * 1046.5 * t) * np.exp(-t * 7)
    late = np.maximum(t - 0.08, 0)
    second = np.sin(2 * np.pi * 1568.0 * late) * np.exp(-late * 6) * (t >= 0.08)
    return 0.5 * first + 0.6 * second


def write_bed(path, duration, cuts=(), reveals=()):
    """Write a stereo WAV: a soft beat, a whoosh on each cut, a chime on each reveal."""
    rng = np.random.default_rng(7)  # Deterministic, so rebuilds are reproducible.
    track = np.zeros(int(duration * RATE) + 1)
    beat = 60 / BPM
    kick, hat, whoosh, chime = _kick(), _hat(rng), _whoosh(rng), _chime()
    bar = beat * 4
    for index in range(int(duration / bar) + 1):
        chord = CHORDS[index % 4]
        t = np.arange(int(bar * RATE)) / RATE
        swell = np.minimum(1, t / 0.25) * np.minimum(1, (bar - t) / 0.25)
        pad = sum(np.sin(2 * np.pi * f * t) for f in chord) * swell
        _place(track, pad, index * bar, 0.10)
        for step in range(8):
            _place(track, _pluck(chord[(step * 2) % 3] * 2), index * bar + step * beat / 2, 0.13)
            _place(track, hat, index * bar + (step + 0.5) * beat / 2, 0.10)
        for step in range(4):
            _place(track, kick, index * bar + step * beat, 0.42)
    for cut in cuts:
        _place(track, whoosh, cut - 0.14, 1.5)  # Peak on the cut, not after it.
    for reveal in reveals:
        _place(track, chime, reveal, 0.75)
    fade = min(len(track), int(0.6 * RATE))
    track[-fade:] *= np.linspace(1, 0, fade)
    track = np.tanh(track)
    samples = (track * 0.85 * 32767).astype('<i2')
    path = Path(path)
    with wave.open(str(path), 'wb') as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(np.repeat(samples, 2).tobytes())
    return path
