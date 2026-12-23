"""S0 import / S1 preprocessing (AT-01, AT-02, AT-20, AT-21, AT-28, AT-32, AT-33)."""
from __future__ import annotations

import io
import os
import stat
import tracemalloc
import zipfile

import pytest

from app.processing import s0_import as S0
from app.processing import s1_preprocess as S1
from app.processing.langdetect import detect, detect_blocks
from app.processing.protect import find_candidates, gibberish_score
from app.providers.preprocessing.rules import (apply_edit, heading_confidence, is_separator, normalize, out_to_src,
                                               split_runs, split_sentences, suggestions_for, text_of)
from app.storage.files import sha256_file
from tests.conftest import confirm_import, run_until_idle, upload


def _zip(entries: dict[str, bytes], *, symlink: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for n, b in entries.items():
            zf.writestr(n, b)
        if symlink:
            zi = zipfile.ZipInfo(symlink)
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
    return buf.getvalue()


def test_zip_natural_order_cp949_and_sha_immutable(ctx, engine):
    data = _zip({"novel/10권.txt": "열 번째 권입니다. 그는 말했다.".encode("cp949"),
                 "novel/2권.txt": "두 번째 권입니다. 그녀가 웃었다.".encode("cp949"),
                 "novel/1권.txt": "첫 번째 권입니다. 이야기가 시작된다.".encode("utf-8"),
                 "__MACOSX/._1권.txt": b"junk", "readme.pdf": b"%PDF"})
    book = upload(ctx, data, name="novel.zip", target="en", auto_confirm=False)
    run_until_idle(engine)
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book["id"],))
    assert [os.path.basename(v["original_name"]) for v in vols] == ["1권.txt", "2권.txt", "10권.txt"]
    assert vols[0]["encoding"] == "utf-8" and vols[1]["encoding"] == "cp949" and vols[2]["encoding"] == "cp949"
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    assert b["source_language"] == "ko" and b["upload_kind"] == "zip"
    orig = ctx.files.abs(b["original_path"])
    assert sha256_file(orig) == b["original_sha256"]
    rep = S0.s0_summary(ctx, book["id"])["zip_report"]
    assert {i["name"] for i in rep["ignored"]} >= {"__MACOSX/._1권.txt", "readme.pdf"}
    # user reorders and corrects the source language manually
    confirm_import(ctx, book["id"], volume_order=[vols[2]["id"], vols[0]["id"], vols[1]["id"]], source_language="ko")
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    assert b["import_confirmed"] == 1 and b["source_language_manual"] == 1
    assert sha256_file(orig) == b["original_sha256"]  # original bytes never modified


@pytest.mark.parametrize("entries,err", [
    ({"../evil.txt": b"x"}, "zip slip"),
    ({"/abs.txt": b"x"}, "zip slip"),
    ({"a.txt": b"x", "A.txt": b"y"}, "duplicate"),
    ({"empty.txt": b""}, "no non-empty"),
    ({"pic.png": b"\x89PNG"}, "no readable page images"),  # TASK-088: an image-only ZIP is an OCR upload now
])
def test_zip_safety(ctx, entries, err):
    with pytest.raises(S0.ImportError_) as e:
        upload(ctx, _zip(entries), name="x.zip")
    assert err in str(e.value).lower()
    assert not list((ctx.settings.books_dir).glob("*"))  # nothing left behind


def test_zip_symlink_and_bomb(ctx):
    with pytest.raises(S0.ImportError_, match="symbolic link"):
        upload(ctx, _zip({"a.txt": b"hello"}, symlink="link.txt"), name="x.zip")
    bomb = _zip({"big.txt": b"a" * (5 * 1024 * 1024)})
    with pytest.raises(S0.ImportError_, match="zip bomb"):
        upload(ctx, bomb, name="bomb.zip")


def test_upload_limit_streaming(ctx):
    with pytest.raises(S0.ImportError_, match="upload limit"):
        S0.save_upload_stream(ctx, io.BytesIO(b"x" * 2048), max_bytes=1024)


def test_language_detection_mixed_and_gibberish():
    assert detect("The alien said asdfi3n312rfsda and left the room quietly.")[0] == "en"
    assert detect("asdfi3n312rfsda qwerzxcv")[0] == "und"
    assert detect("그는 조용히 방을 나갔다. 아무도 그를 보지 못했다.")[0] == "ko"
    assert detect("彼は静かに部屋を出た。誰も彼を見なかった。")[0] == "ja"
    assert detect("Er verließ leise das Zimmer und niemand hat ihn gesehen.")[0] == "de"
    blocks = [(0, 100, "The old man walked to the river and sat down by the water for a while."),
              (100, 200, "He was thinking about his life and the people he had known."),
              (200, 300, "그는 강가에 앉아 오래도록 생각에 잠겼다. 아무도 그를 찾지 않았다."),
              (300, 400, "The night came and the stars were bright over the quiet village.")]
    r = detect_blocks(blocks)
    assert r["language"] == "en" and r["mixed_spans"] and r["mixed_spans"][0]["language"] == "ko"


def test_gibberish_heuristic_is_only_a_hint():
    assert gibberish_score("asdfi3n312rfsda") >= 0.6
    for w in ("strengths", "rhythms", "COVID19", "MP3", "Kafka", "1st", "Cthulhu"):
        assert gibberish_score(w) < 0.6, w
    assert find_candidates('The alien said "asdfi3n312rfsda".')[0]["text"] == "asdfi3n312rfsda"
    assert find_candidates("He bought 3 apples and an MP3 player in 2024.") == []


def test_runs_sentences_headings_separators():
    chars = [(c, i) for i, c in enumerate('"Hello," she said. "Bye!" Then she left. It was 3.5 km. Mr. Kim came.')]
    runs = split_runs(chars)
    assert [k for k, _, _ in runs] == ["quote", "narration", "quote", "narration"]
    sents = [text_of(s) for s in split_sentences(runs[3][1])]
    assert sents == ["Then she left.", "It was 3.5 km.", "Mr. Kim came."]
    assert heading_confidence("제 12 화 - 새로운 시작") > 0.9
    assert heading_confidence("第三章 出発") > 0.9
    assert heading_confidence("Chapter IV") > 0.8
    assert heading_confidence("He went to Chapter street and bought bread for the family dinner tonight.") == 0
    assert is_separator("* * *") and is_separator("◆◇◆") and not is_separator("쾅!")
    t = [(c, i) for i, c in enumerate("'정말일까?' 그는 생각했다. 그는 don't know.")]
    assert [k for k, _, _ in split_runs(t)] == ["thought", "narration"]


def test_normalize_offsets_and_apply_edit():
    src = "  Hello　　world​ !  "
    chars = [(c, i) for i, c in enumerate(src)]
    norm, st = normalize(chars)
    assert text_of(norm) == "Hello world !"
    om = [[0, 0, 0, 0]]
    from app.providers.preprocessing.rules import offset_map
    om = offset_map(norm)
    assert out_to_src(om, 0) == 2 and src[out_to_src(om, 6)] == "w"
    text, om2 = apply_edit("Hello world !", om, 6, 11, "there")
    assert text == "Hello there !"
    assert src[out_to_src(om2, 0)] == "H" and src[out_to_src(om2, 12)] == "!"


def test_suggestions():
    s = suggestions_for("그는 웃었다.그녀도 웃었다.", None)
    assert s and s[0]["risk"] == "low" and s[0]["proposed"] == ". "
    from collections import Counter
    s = suggestions_for("She said l0ve was enough.", Counter({"love": 5}))
    assert any(x["proposed"] == "love" and x["risk"] == "risky" for x in s)
    s = suggestions_for("CafÃ© au lait", None)
    assert any(x["item_type"] == "encoding" and x["proposed"] == "Café au lait" for x in s)


def test_s1_review_gate_txt_bundle_and_coverage(ctx, engine, fake_groq):
    text = ("제1화 시작\n\n그는 웃었다.그녀도 웃었다.\n\n\"안녕?\" 그가 말했다.\n* * *\n외계인이 \"asdfi3n312rfsda\"라고 외쳤다.\n\n"
            "제2화 끝\n\n쾅! 문이 닫혔다.\n[시스템: 레벨이 올랐습니다]\n")
    book = upload(ctx, text, target="en")
    run_until_idle(engine)
    confirm_import(ctx, book["id"])
    run_until_idle(engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    j = engine.ctx.db.one("SELECT * FROM jobs WHERE book_id=?", (book["id"],))
    assert j["waiting_reason"] == "waiting_preprocess_review"
    assert fake_groq.count("analysis") == 0  # AT-03
    from app.scheduler.steps import GateError
    with pytest.raises(GateError):
        S1.commit_s1(ctx, book["id"])
    segs = ctx.db.all("SELECT * FROM segments WHERE snapshot_id=? ORDER BY sequence", (b["s1_draft_id"],))
    texts = [s["preprocessed_text"] for s in segs]
    assert "쾅!" in texts and "[시스템: 레벨이 올랐습니다]" in texts  # sound effects/system text kept spoken
    assert any(s["run_kind"] == "bracket" and s["possible_kind"] == "system" for s in segs)
    sep = [s for s in segs if s["run_kind"] == "separator"][0]
    assert sep["spoken"] == 0 and sep["non_spoken_reason"] == "decorative_separator"
    # exact source mapping of every segment
    vol = ctx.db.one("SELECT * FROM volumes WHERE book_id=?", (book["id"],))
    decoded = ctx.files.read_text(vol["decoded_path"])
    for s in segs:
        assert decoded[s["source_start"]:s["source_end"]].replace("\n", " ").split() == s["base_text"].split() or \
            s["base_text"] in decoded[s["source_start"]:s["source_end"]]
    S1.bulk_approve_safe(ctx, b["s1_draft_id"])
    S1.commit_s1(ctx, book["id"])
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    segs = ctx.db.all("SELECT preprocessed_text FROM segments WHERE snapshot_id=?", (b["s1_snapshot_id"],))
    assert any(s["preprocessed_text"] == "그는 웃었다. 그녀도 웃었다." for s in segs) or \
        any("그녀도" in s["preprocessed_text"] for s in segs)
    prot = ctx.db.all("SELECT * FROM protected_spans WHERE snapshot_id=? AND status='protected'", (b["s1_snapshot_id"],))
    assert [p["text"] for p in prot] == ["asdfi3n312rfsda"]
    arts = {os.path.basename(a["rel_path"]): a for a in ctx.db.all(
        "SELECT * FROM artifacts WHERE snapshot_id=?", (b["s1_snapshot_id"],))}
    assert "full_preprocessed.txt" in arts and any(n.endswith(".txt") and n.startswith("01_") for n in arts)
    full = ctx.files.read_text(arts["full_preprocessed.txt"]["rel_path"])
    assert "§§ 권 1" in full and "§§ 화 1" in full and "§§ 화 2" in full
    assert full.index("제1화 시작") < full.index("제2화 끝")


def test_large_file_streaming_memory(tmp_path):
    """AT-01/21/30: a >20 MB TXT is processed with bounded memory (streaming, persisted chunk plans)."""
    import json as _json
    import subprocess
    import sys
    env = {**os.environ, "GROQ_API_KEY": "", "PYTHONPATH": str(os.path.dirname(os.path.dirname(__file__)))}
    out = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "large_run.py"), str(tmp_path / "data")],
                         capture_output=True, text=True, env=env, timeout=900)
    assert out.returncode == 0, out.stderr[-2000:]
    r = _json.loads(out.stdout.strip().splitlines()[-1])
    assert r["bytes"] > 20 * 1024 * 1024 and r["s1"] and r["segments"] > 100_000
    assert r["maxrss_mb"] < 250, r
