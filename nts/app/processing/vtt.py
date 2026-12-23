"""WebVTT serialization + a strict parser used to validate every generated file (§7.1-2, AT-35)."""
from __future__ import annotations

import html
import re

_TS = re.compile(r"^(\d{2,}):([0-5]\d):([0-5]\d)\.(\d{3})$")
_TS_SHORT = re.compile(r"^([0-5]\d):([0-5]\d)\.(\d{3})$")


def ts(ms: int) -> str:
    ms = max(0, int(ms))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, milli = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{milli:03d}"


def escape_text(text: str) -> str:
    t = " ".join(text.split())  # no blank lines / line terminators inside a cue payload
    t = t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return t


def unescape_text(text: str) -> str:
    return html.unescape(text)


def safe_cue_id(cid: str) -> str:
    cid = cid.replace("\n", " ").replace("\r", " ")
    return cid.replace("-->", "--_")


def build(cues: list[dict]) -> str:
    """cues: [{id, start_ms, end_ms, text}] in order."""
    out = ["WEBVTT", ""]
    for c in cues:
        out.append(safe_cue_id(c["id"]))
        out.append(f"{ts(c['start_ms'])} --> {ts(c['end_ms'])}")
        out.append(escape_text(c["text"]))
        out.append("")
    return "\n".join(out) + "\n"


def _parse_ts(s: str) -> int:
    m = _TS.match(s)
    if m:
        h, mi, se, ms = (int(x) for x in m.groups())
        return ((h * 60 + mi) * 60 + se) * 1000 + ms
    m = _TS_SHORT.match(s)
    if m:
        mi, se, ms = (int(x) for x in m.groups())
        return (mi * 60 + se) * 1000 + ms
    raise ValueError(f"bad timestamp {s!r}")


def parse(content: str) -> list[dict]:
    """Strict-enough WebVTT parser (signature, cue timings, payload rules). Raises ValueError."""
    if content.startswith("﻿"):
        content = content[1:]
    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or not (lines[0] == "WEBVTT" or lines[0].startswith("WEBVTT ") or lines[0].startswith("WEBVTT\t")):
        raise ValueError("missing WEBVTT signature")
    i = 1
    while i < len(lines) and lines[i].strip():
        i += 1  # header block
    cues = []
    while i < len(lines):
        while i < len(lines) and not lines[i].strip():
            i += 1
        if i >= len(lines):
            break
        block = []
        while i < len(lines) and lines[i].strip():
            block.append(lines[i])
            i += 1
        if block[0].startswith("NOTE") or block[0] in ("STYLE", "REGION"):
            continue
        cid = None
        if "-->" not in block[0]:
            cid = block[0]
            block = block[1:]
        if not block or "-->" not in block[0]:
            raise ValueError(f"cue without timing line near {cid!r}")
        a, _, b = block[0].partition("-->")
        start = _parse_ts(a.strip())
        end = _parse_ts(b.strip().split(" ")[0])
        if end <= start:
            raise ValueError(f"cue {cid!r}: end <= start")
        payload = block[1:]
        for p in payload:
            if "-->" in p:
                raise ValueError(f"cue {cid!r}: payload contains '-->'")
        cues.append({"id": cid, "start_ms": start, "end_ms": end, "text": unescape_text("\n".join(payload))})
    return cues


def validate(content: str, expected: list[dict], duration_ms: int, tolerance_ms: int = 60) -> list[str]:
    """Check VTT against the cues we meant to write (order/text/times) and the MP3 duration."""
    problems = []
    try:
        cues = parse(content)
    except ValueError as e:
        return [f"parse error: {e}"]
    if len(cues) != len(expected):
        problems.append(f"cue count {len(cues)} != expected {len(expected)}")
    prev = -1
    for c, e in zip(cues, expected):
        if c["id"] != safe_cue_id(e["id"]):
            problems.append(f"cue id mismatch {c['id']} != {e['id']}")
        if " ".join(c["text"].split()) != " ".join(e["text"].split()):
            problems.append(f"cue text mismatch at {e['id']}")
        if c["start_ms"] < prev:
            problems.append(f"cue {e['id']} out of order")
        prev = c["start_ms"]
        if c["end_ms"] > duration_ms + tolerance_ms:
            problems.append(f"cue {e['id']} ends after file end ({c['end_ms']} > {duration_ms})")
        if c["start_ms"] < 0:
            problems.append("negative time")
    if cues and cues[0]["start_ms"] > 5000:
        problems.append("first cue starts unexpectedly late")
    return problems
