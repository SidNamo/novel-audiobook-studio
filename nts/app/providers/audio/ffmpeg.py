"""FFmpeg-based deterministic AudioProcessor (§7-4, §12): WAV → MP3 with plain ID3 tags, probing."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from app.providers.base import PermanentError, ResourceUnavailable


class FFmpegAudioProcessor:
    name = "ffmpeg"

    def __init__(self, ffmpeg: str | None = None, ffprobe: str | None = None):
        self.ffmpeg = ffmpeg or shutil.which("ffmpeg")
        self.ffprobe = ffprobe or shutil.which("ffprobe")

    def available(self) -> tuple[bool, str | None]:
        if not self.ffmpeg or not self.ffprobe:
            return False, "ffmpeg/ffprobe not found in PATH"
        return True, None

    def version(self) -> str | None:
        if not self.ffmpeg:
            return None
        try:
            out = subprocess.run([self.ffmpeg, "-version"], capture_output=True, text=True, timeout=20).stdout
            return out.splitlines()[0] if out else None
        except (OSError, subprocess.SubprocessError):
            return None

    def encode_mp3(self, wav: Path, out: Path, *, sample_rate: int, channels: int, bitrate_kbps: int,
                   tags: dict[str, str]) -> None:
        ok, why = self.available()
        if not ok:
            raise ResourceUnavailable(why, code="ffmpeg_missing")
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(wav),
               "-ar", str(sample_rate), "-ac", str(channels), "-codec:a", "libmp3lame", "-b:a", f"{bitrate_kbps}k",
               "-id3v2_version", "3", "-write_xing", "1"]
        for k, v in tags.items():
            cmd += ["-metadata", f"{k}={v}"]
        cmd += ["-f", "mp3", str(out)]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        if p.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            raise PermanentError(f"ffmpeg encode failed (rc={p.returncode}): {p.stderr[-500:]}", code="ffmpeg_failed")

    def probe(self, path: Path) -> dict:
        ok, why = self.available()
        if not ok:
            raise ResourceUnavailable(why, code="ffmpeg_missing")
        p = subprocess.run([self.ffprobe, "-v", "error", "-show_entries",
                            "format=duration,bit_rate:stream=sample_rate,channels,codec_name", "-of", "json", str(path)],
                           capture_output=True, text=True, timeout=120)
        if p.returncode != 0:
            raise PermanentError(f"ffprobe failed: {p.stderr[-300:]}", code="ffprobe_failed")
        data = json.loads(p.stdout or "{}")
        st = (data.get("streams") or [{}])[0]
        dur = float((data.get("format") or {}).get("duration") or 0)
        return {"duration_ms": int(round(dur * 1000)), "sample_rate": int(st.get("sample_rate") or 0),
                "channels": int(st.get("channels") or 0), "codec": st.get("codec_name"),
                "bit_rate": int((data.get("format") or {}).get("bit_rate") or 0)}

    def package(self, audio_segments: list[dict], part_policy: dict) -> dict:  # interface conformance
        raise NotImplementedError("use app.processing.s9_package")
