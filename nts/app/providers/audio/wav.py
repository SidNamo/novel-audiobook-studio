"""PCM/WAV helpers and automatic audio checks (§6.2-3, §6.3, AT-11/12)."""
from __future__ import annotations

import io
import wave
from pathlib import Path

import numpy as np


def to_int16(audio: np.ndarray) -> np.ndarray:
    a = np.asarray(audio, dtype=np.float32).reshape(-1)
    a = np.nan_to_num(a)
    return (np.clip(a, -1.0, 1.0) * 32767.0).astype("<i2")


def wav_bytes(audio: np.ndarray, sr: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sr))
        w.writeframes(to_int16(audio).tobytes())
    return buf.getvalue()


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        n = w.getnframes()
        ch = w.getnchannels()
        sw = w.getsampwidth()
        raw = w.readframes(n)
    if sw != 2:
        raise ValueError("only 16-bit PCM WAV supported")
    a = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32767.0
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    return a, sr


def wav_info(path: Path) -> dict:
    with wave.open(str(path), "rb") as w:
        return {"sample_rate": w.getframerate(), "frames": w.getnframes(), "channels": w.getnchannels(),
                "duration_ms": int(round(w.getnframes() * 1000 / w.getframerate()))}


def resample(a: np.ndarray, sr: int, target: int) -> np.ndarray:
    if sr == target or len(a) == 0:
        return a
    n = int(round(len(a) * target / sr))
    x_old = np.linspace(0.0, 1.0, num=len(a), endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n, endpoint=False)
    return np.interp(x_new, x_old, a).astype(np.float32)


def silence(ms: int, sr: int) -> np.ndarray:
    return np.zeros(int(round(sr * ms / 1000)), dtype=np.float32)


def analyze(audio: np.ndarray, sr: int, text: str | None = None, *, silence_db: float = -45.0,
            max_internal_silence_s: float = 3.0) -> dict:
    """Automatic checks: empty/zero-length, silent, long silence, clipping, duration plausibility."""
    a = np.asarray(audio, dtype=np.float32).reshape(-1)
    n = len(a)
    dur = n / sr if sr else 0.0
    res = {"duration_ms": int(round(dur * 1000)), "samples": n, "sample_rate": sr, "issues": []}
    if n == 0 or dur < 0.05:
        res["issues"].append("zero_length")
        return res
    peak = float(np.max(np.abs(a)))
    rms = float(np.sqrt(np.mean(a ** 2)))
    res.update({"peak": round(peak, 4), "rms": round(rms, 5),
                "rms_db": round(20 * np.log10(max(rms, 1e-9)), 1)})
    if rms < 10 ** (silence_db / 20):
        res["issues"].append("silent")
    clip = float(np.mean(np.abs(a) >= 0.999))
    res["clipping_ratio"] = round(clip, 5)
    if clip > 0.01:
        res["issues"].append("clipping")
    win = max(1, int(sr * 0.05))
    frames = len(a) // win
    if frames:
        e = np.sqrt(np.mean(a[: frames * win].reshape(frames, win) ** 2, axis=1))
        quiet = e < 10 ** (silence_db / 20)
        longest = cur = 0
        for q in quiet:
            cur = cur + 1 if q else 0
            longest = max(longest, cur)
        res["longest_silence_ms"] = longest * 50
        # silence the clip already has at its start / end (S9 does not add a pause on top of it, TASK-077)
        lead = next((k for k, q in enumerate(quiet) if not q), len(quiet))
        trail = next((k for k, q in enumerate(quiet[::-1]) if not q), len(quiet))
        res["lead_ms"], res["trail_ms"] = int(lead) * 50, int(trail) * 50
        if longest * 0.05 > max_internal_silence_s:
            res["issues"].append("long_silence")
    if text:
        chars = max(1, len("".join(text.split())))
        cps = chars / dur
        res["chars_per_second"] = round(cps, 2)
        if cps > 40:
            res["issues"].append("too_short_for_text")
        elif cps < 0.8 and dur > 4:
            res["issues"].append("too_long_for_text")
    return res
