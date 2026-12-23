"""Synthetic sample novel generator (no copyrighted text) – `python -m app.tools.sample_data --out samples`.

Produces:
  sample_en.txt              English single-volume novel (dialogue, thoughts, system window, spell string)
  sample_ko_cp949.txt        Korean novel encoded in CP949
  sample_series.zip          one work split into 1권/2권/10권 TXT files (natural-order test)
  sample_mixed_en_ko.txt     English novel with Korean passages and alien speech (mixed-language test)
"""
from __future__ import annotations

import argparse
import io
import random
import zipfile
from pathlib import Path

EN_NAMES = ["Mira", "Joon", "Elias", "Captain Rhee"]
KO_NAMES = ["서연", "민준", "도윤", "하늘"]


def en_chapter(i: int, rnd: random.Random, paragraphs: int) -> str:
    out = [f"Chapter {i}: The {rnd.choice(['Gate', 'River', 'Storm', 'Tower'])}", ""]
    for p in range(paragraphs):
        a, b = rnd.sample(EN_NAMES, 2)
        out.append(f"{a} looked at {b} for a long moment. The wind carried the smell of rain across the square.")
        out.append(f"\"We have {rnd.randint(2, 99)} minutes,\" {a} said. \"Maybe less.\"")
        out.append(f"'Why does it always end like this?' {b} thought.")
        if p % 4 == 1:
            out.append("[System: Quest updated. Reward +300 EXP]")
        if p % 5 == 2:
            out.append("The stranger whispered \"Vrakh'tul zenn-ora\", and the lamps went dark.")
        if p % 6 == 3:
            out.append("BOOM! The door shook.")
        out.append("")
    out.append("* * *")
    return "\n".join(out)


def ko_chapter(i: int, rnd: random.Random, paragraphs: int) -> str:
    out = [f"제{i}화 {rnd.choice(['시작', '폭풍', '성문', '강가'])}", ""]
    for p in range(paragraphs):
        a, b = rnd.sample(KO_NAMES, 2)
        out.append(f"{a}은(는) {b}을(를) 한참 바라보았다. 바람이 광장을 가로질러 비 냄새를 실어 왔다.")
        out.append(f"\"남은 시간은 {rnd.randint(2, 99)}분이야.\" {a}이(가) 말했다.")
        out.append(f"'왜 늘 이렇게 끝나는 걸까?' {b}은(는) 생각했다.")
        if p % 4 == 1:
            out.append("[시스템: 퀘스트가 갱신되었습니다. 보상 +300 EXP]")
        if p % 5 == 2:
            out.append("낯선 이가 \"asdfi3n312rfsda\"라고 중얼거리자 등불이 꺼졌다.")
        if p % 6 == 3:
            out.append("쾅! 문이 흔들렸다.")
        out.append("")
    return "\n".join(out)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="samples")
    ap.add_argument("--chapters", type=int, default=3)
    ap.add_argument("--paragraphs", type=int, default=8)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args(argv)
    rnd = random.Random(a.seed)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    en = "\n\n".join(en_chapter(i, rnd, a.paragraphs) for i in range(1, a.chapters + 1))
    (out / "sample_en.txt").write_text(en, encoding="utf-8")
    ko = "\n\n".join(ko_chapter(i, rnd, a.paragraphs) for i in range(1, a.chapters + 1))
    (out / "sample_ko_cp949.txt").write_bytes(ko.encode("cp949"))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for n in (1, 2, 10):
            zf.writestr(f"series/{n}권.txt", "\n\n".join(ko_chapter(n * 10 + i, rnd, a.paragraphs) for i in range(1, 3)))
    (out / "sample_series.zip").write_bytes(buf.getvalue())
    mixed = en + "\n\n그날 밤, 서연은 조용히 창밖을 바라보았다. 아무 말도 하지 않았다.\n\nThe alien said \"asdfi3n312rfsda\".\n"
    (out / "sample_mixed_en_ko.txt").write_text(mixed, encoding="utf-8")
    print(f"samples written to {out}")


if __name__ == "__main__":
    main()
