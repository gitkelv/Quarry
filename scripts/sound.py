#!/usr/bin/env python3
"""Builds Quarry's demo-film soundtrack: the voiceover plus a synthesised
sound-effects bed.

Everything here is generated, not sampled, which keeps the whole soundtrack
reproducible from the repository and licence-free. The design brief is
restraint: the effects should be felt rather than noticed, so nothing peaks
above roughly -20 dBFS and every element is low-passed to sit beneath the
voice rather than compete with its consonants.

    python3 scripts/sound.py <voiceover.mp3> <out.wav>
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np

SR = 44100
DURATION = 35.6  # the film is 35.4s; a little tail avoids a hard cut

# --- scene boundaries, straight from src/theme.ts -------------------------
T_ACT2, T_ACT3, T_END = 6.96, 20.47, 31.60


def seconds(n: float) -> int:
    return int(n * SR)


def envelope(n: int, attack: float, release: float, curve: float = 2.0) -> np.ndarray:
    """Click-free amplitude envelope."""
    a, r = max(1, seconds(attack)), max(1, seconds(release))
    if a + r > n:
        a, r = n // 3, n - n // 3
    hold = max(0, n - a - r)
    return np.concatenate([
        np.linspace(0, 1, a) ** curve,
        np.ones(hold),
        np.linspace(1, 0, r) ** curve,
    ])[:n]


def lowpass(x: np.ndarray, cutoff: float) -> np.ndarray:
    """One-pole lowpass. Crude, but these are short and quiet."""
    alpha = 1.0 - np.exp(-2.0 * np.pi * cutoff / SR)
    out = np.empty_like(x)
    acc = 0.0
    for i, v in enumerate(x):
        acc += alpha * (v - acc)
        out[i] = acc
    return out


def highpass(x: np.ndarray, cutoff: float) -> np.ndarray:
    return x - lowpass(x, cutoff)


def sine(freq: float, dur: float, phase: float = 0.0) -> np.ndarray:
    t = np.arange(seconds(dur)) / SR
    return np.sin(2 * np.pi * freq * t + phase)


def noise(dur: float, seed: int) -> np.ndarray:
    return np.random.default_rng(seed).standard_normal(seconds(dur))


# --- the individual effects -----------------------------------------------
def woosh(dur: float = 0.62, seed: int = 1) -> np.ndarray:
    """Scene transition: a soft breath of filtered air, no hiss."""
    n = seconds(dur)
    body = lowpass(noise(dur, seed), 900)
    sweep = np.linspace(0.3, 1.0, n) ** 2  # opens up as it passes
    sub = sine(58, dur) * 0.5 * np.linspace(1, 0, n) ** 2
    return (body * sweep + sub) * envelope(n, 0.18, 0.40, 1.6)


def key_tick(seed: int) -> np.ndarray:
    """A keystroke, felt as a soft woody tap rather than a mechanical clack."""
    dur = 0.035
    n = seconds(dur)
    click = highpass(lowpass(noise(dur, seed), 3200), 700)
    body = sine(430 + (seed % 7) * 14, dur) * 0.35
    return (click + body) * envelope(n, 0.001, 0.032, 3.0)


def confirm_pip() -> np.ndarray:
    """A line of output resolving. Two quiet partials, quickly gone."""
    dur = 0.16
    n = seconds(dur)
    tone = sine(1180, dur) * 0.6 + sine(1770, dur) * 0.22
    return lowpass(tone, 4000) * envelope(n, 0.004, 0.15, 2.4)


def stamp() -> np.ndarray:
    """The no-credentials proof landing: a low, soft thud with a little body."""
    dur = 0.5
    n = seconds(dur)
    t = np.arange(n) / SR
    thud = np.sin(2 * np.pi * (96 - 34 * t / dur) * t) * 0.9
    tap = highpass(lowpass(noise(0.03, 9), 2600), 500)
    out = thud * envelope(n, 0.004, 0.46, 2.2)
    out[: len(tap)] += tap * envelope(len(tap), 0.001, 0.028, 3.0) * 0.5
    return out


def row_tick(seed: int) -> np.ndarray:
    """A queue row settling into place."""
    dur = 0.12
    n = seconds(dur)
    tone = sine(620 - seed * 40, dur) * 0.7 + sine(930 - seed * 50, dur) * 0.15
    return lowpass(tone, 3000) * envelope(n, 0.003, 0.11, 2.6)


def resolve() -> np.ndarray:
    """End card: a quiet open fifth, allowed to ring."""
    dur = 2.6
    n = seconds(dur)
    tone = sine(196, dur) * 0.5 + sine(294, dur) * 0.34 + sine(392, dur) * 0.14
    return lowpass(tone, 2200) * envelope(n, 0.05, 2.4, 1.5)


def bed() -> np.ndarray:
    """A barely-there room tone so the silences do not feel dead."""
    n = seconds(DURATION)
    warm = lowpass(np.random.default_rng(77).standard_normal(n), 180)
    warm /= np.max(np.abs(warm)) or 1.0
    drift = 0.6 + 0.4 * np.sin(np.linspace(0, 3 * np.pi, n))
    return warm * drift * envelope(n, 1.2, 1.8, 1.0)


# --- arrangement ----------------------------------------------------------
def place(track: np.ndarray, clip: np.ndarray, at: float, gain: float) -> None:
    start = seconds(at)
    end = min(len(track), start + len(clip))
    if start >= len(track) or end <= start:
        return
    track[start:end] += clip[: end - start] * gain


def typing(track: np.ndarray, at: float, chars: int, gain: float, seed: int) -> None:
    """Sparse ticks under a typed line: every third character, so it reads as
    typing without turning into a machine-gun."""
    frames = chars / 2.6  # Terminal.tsx reveals 2.6 characters per frame
    for i in range(0, chars, 3):
        offset = (i / 2.6) / 30.0
        jitter = ((seed * 31 + i * 17) % 11 - 5) / 1400.0
        place(track, key_tick(seed + i), at + offset + jitter, gain)
    _ = frames


def build_sfx() -> np.ndarray:
    track = np.zeros(seconds(DURATION))

    place(track, bed(), 0.0, 0.055)

    # Scene transitions
    for i, t in enumerate((T_ACT2, T_ACT3, T_END)):
        place(track, woosh(seed=11 + i), t - 0.22, 0.30)

    # Act 2 — the terminal. Times are scene-local frames / 30, offset by T_ACT2.
    # Terminal mounts at local frame 52; command lines start at +0, +22, +64, +94.
    cmds = [(0, len("sprite create quarry")),
            (22, len("curl -s api.sprites.dev/v1/gateway/list")),
            (64, len("sprite-env services create quarry --http-port 8080")),
            (94, len("curl -s $SPRITE_URL/healthz"))]
    for seed, (frame, chars) in enumerate(cmds):
        typing(track, T_ACT2 + (52 + frame) / 30.0, chars, 0.085, 101 + seed * 13)

    for frame in (16, 58, 88, 124):  # the ✓ output lines
        place(track, confirm_pip(), T_ACT2 + (52 + frame) / 30.0, 0.075)

    place(track, stamp(), T_ACT2 + 364 / 30.0, 0.26)  # the proof badge

    # Act 3 — queue rows at local 56/82/108, hook rows at 196/218/240.
    for i, frame in enumerate((56, 82, 108)):
        place(track, row_tick(i), T_ACT3 + frame / 30.0, 0.13)
    for i, frame in enumerate((196, 218, 240)):
        place(track, row_tick(i + 1), T_ACT3 + frame / 30.0, 0.075)

    place(track, resolve(), T_END + 0.1, 0.17)

    peak = float(np.max(np.abs(track))) or 1.0
    return track / peak * 0.11  # ≈ -19 dBFS: present, never in front


def read_audio(path: Path) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(SR),
         "-f", "f32le", "-"],
        check=True, capture_output=True).stdout
    return np.frombuffer(raw, dtype="<f4").astype(np.float64)


def main() -> None:
    vo_path, out_path = Path(sys.argv[1]), Path(sys.argv[2])
    vo = read_audio(vo_path)

    total = seconds(DURATION)
    if len(vo) < total:
        vo = np.pad(vo, (0, total - len(vo)))
    vo = vo[:total]

    mix = vo * 0.92 + build_sfx()

    # Gentle ceiling rather than hard clipping, then leave 1 dB of headroom.
    mix = np.tanh(mix * 1.04) * 0.97
    peak = float(np.max(np.abs(mix))) or 1.0
    mix *= min(1.0, 0.89 / peak)

    pcm = (np.clip(mix, -1, 1) * 32767).astype("<i2")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", str(SR), "-ac", "1",
         "-i", "-", "-c:a", "pcm_s16le", str(out_path)],
        input=pcm.tobytes(), check=True)
    print(f"wrote {out_path} ({len(mix)/SR:.2f}s, peak {20*np.log10(peak):.1f} dBFS pre-trim)")


if __name__ == "__main__":
    main()
