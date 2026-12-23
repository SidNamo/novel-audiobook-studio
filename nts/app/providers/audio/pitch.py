"""Fundamental frequency (F0) of generated speech and a gender plausibility check (safety net for VoiceDesign).

numpy only (already in every image): frames of 40 ms every 10 ms at 16 kHz, normalised autocorrelation via FFT,
the first lag whose correlation is ≥ 0.85 × the frame maximum (avoids octave-down errors), voiced when ≥ 0.45 and
loud enough. The median over voiced frames is compared with the intended gender/age:

    adult / young adult / middle-aged   male < 165 Hz · 165–185 uncertain · female > 185 Hz
    elderly                              male < 150 Hz · 150–190 uncertain · female > 190 Hz
    teen                                 male < 175 Hz · 175–215 uncertain · female > 215 Hz
    child                                no gender check (children's voices overlap)

(typical speaking F0: adult men ≈ 85–180 Hz, adult women ≈ 165–255 Hz). Too little voiced audio, F0 outside
60–500 Hz, or no intended gender → "uncertain"/"skipped" – never a mismatch.
"""
from __future__ import annotations

import numpy as np

from app.providers.audio.wav import resample

SR = 16000
FMIN, FMAX = 60.0, 500.0
BANDS = {"adult": (165.0, 185.0), "young_adult": (165.0, 185.0), "middle_aged": (160.0, 185.0),
         "elderly": (150.0, 190.0), "teen": (175.0, 215.0), None: (165.0, 185.0)}
MIN_VOICED_FRAMES = 15


def f0_stats(audio: np.ndarray, sr: int) -> dict:
    a = np.asarray(audio, dtype=np.float32).reshape(-1)
    if sr != SR:
        a = resample(a, sr, SR)
    win, hop = int(0.04 * SR), int(0.01 * SR)
    if len(a) < win:
        return {"f0_hz": None, "voiced_frames": 0, "frames": 0}
    n = 1 + (len(a) - win) // hop
    idx = np.arange(win)[None, :] + hop * np.arange(n)[:, None]
    fr = a[idx]
    fr = fr - fr.mean(axis=1, keepdims=True)
    rms = np.sqrt(np.mean(fr ** 2, axis=1))
    loud = rms > max(10 ** (-40 / 20), 0.1 * float(np.percentile(rms, 95)))
    fr = fr * np.hanning(win)[None, :]
    nfft = 1 << int(np.ceil(np.log2(2 * win)))
    spec = np.fft.rfft(fr, n=nfft, axis=1)
    ac = np.fft.irfft(np.abs(spec) ** 2, n=nfft, axis=1)[:, :win]
    ac = ac / np.maximum(ac[:, :1], 1e-12)
    lo, hi = int(SR / FMAX), min(win - 1, int(SR / FMIN))
    seg = ac[:, lo:hi + 1]
    mx = seg.max(axis=1)
    f0s = []
    for i in np.nonzero(loud & (mx >= 0.45))[0]:
        r = seg[i]
        cand = np.nonzero(r >= 0.85 * mx[i])[0]
        k = int(cand[0])
        while k + 1 < len(r) and r[k + 1] > r[k]:  # climb to the local peak
            k += 1
        lag = k + lo
        if 0 < k < len(r) - 1:  # parabolic interpolation
            y0, y1, y2 = r[k - 1], r[k], r[k + 1]
            d = y0 - 2 * y1 + y2
            if d:
                lag = lag + 0.5 * (y0 - y2) / d
        f0s.append(SR / lag)
    if len(f0s) < MIN_VOICED_FRAMES:
        return {"f0_hz": None, "voiced_frames": len(f0s), "frames": int(n)}
    return {"f0_hz": round(float(np.median(f0s)), 1), "voiced_frames": len(f0s), "frames": int(n),
            "f0_p10": round(float(np.percentile(f0s, 10)), 1), "f0_p90": round(float(np.percentile(f0s, 90)), 1)}


def judge(f0: float | None, gender: str | None, age: str | None) -> str:
    """match | mismatch | uncertain | skipped (no male/female target or a child)."""
    if gender not in ("male", "female") or age == "child":
        return "skipped"
    if f0 is None or not (FMIN <= f0 <= FMAX):
        return "uncertain"
    lo, hi = BANDS.get(age, BANDS[None])
    if lo <= f0 <= hi:
        return "uncertain"
    is_male = f0 < lo
    return "match" if is_male == (gender == "male") else "mismatch"


def check(audio: np.ndarray, sr: int, gender: str | None, age: str | None) -> dict:
    st = f0_stats(audio, sr)
    return {**st, "expected_gender": gender, "expected_age": age, "verdict": judge(st["f0_hz"], gender, age),
            "band_hz": list(BANDS.get(age, BANDS[None]))}
