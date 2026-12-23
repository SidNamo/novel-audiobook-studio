"""Small PDFs / page images / image ZIPs for the OCR import tests (TASK-088) – made here, no binary fixtures."""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

FONT_KO = "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"
FONT_JA = "/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf"


def _esc(t: str) -> str:
    return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def text_pdf(pages: list[list[str]]) -> bytes:
    """A PDF whose pages carry a real text layer (Helvetica, ASCII lines) – what a born-digital PDF looks like."""
    objs: list[bytes] = []
    n = len(pages)
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    font_id = 3 + 2 * n
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    for i, lines in enumerate(pages):
        ops = ["BT", "/F1 12 Tf", "14 TL", "72 760 Td"]
        for ln in lines:
            ops.append(f"({_esc(ln)}) Tj T*")
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 {font_id} 0 R "
                    f">> >> /Contents {4 + 2 * i} 0 R >>".encode())
        objs.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = bytearray(b"%PDF-1.4\n")
    offs = []
    for i, o in enumerate(objs, start=1):
        offs.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for o in offs:
        out += f"{o:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def page_image(lines: list[str], *, font: str = FONT_KO, size=(1240, 1754), fs: int = 40, top: int = 120,
               left: int = 110, step: int = 70, indent: set[int] | None = None, footer: str | None = None):
    """A clean scanned-looking page (white, black text) – lines starting with '　' / listed in `indent` are indented."""
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("L", size, 255)
    d = ImageDraw.Draw(im)
    try:
        f = ImageFont.truetype(font, fs)
    except OSError:
        f = ImageFont.load_default()
    y = top
    for i, ln in enumerate(lines):
        x = left + (fs * 1.2 if (indent and i in indent) else 0)
        d.text((x, y), ln, font=f, fill=0)
        y += step
    if footer:
        d.text((size[0] // 2 - fs, size[1] - 120), footer, font=f, fill=0)
    return im


def png_bytes(im) -> bytes:
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def image_pdf(images) -> bytes:
    """A scanned PDF: image pages only, no text layer."""
    b = io.BytesIO()
    ims = [i.convert("RGB") for i in images]
    ims[0].save(b, "PDF", save_all=True, append_images=ims[1:], resolution=150)
    return b.getvalue()


def image_zip(entries: dict[str, bytes], path: Path, dates: dict[str, tuple] | None = None) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zi = zipfile.ZipInfo(name, date_time=(dates or {}).get(name, (2024, 1, 1, 0, 0, 0)))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, data)
    return path


def blank_png(w: int = 60, h: int = 80, shade: int = 255) -> bytes:
    from PIL import Image
    return png_bytes(Image.new("L", (w, h), shade))
