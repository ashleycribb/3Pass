"""Build synthetic PDFs for the visual-page HTML acceptance tests.

Invented content only (no real manuals). Pages are written as raw PDF 1.4
bytes so this fixture does not depend on PyMuPDF. Regenerate at test time
by calling the builders; nothing is committed as a binary.
"""
from __future__ import annotations

import struct
from pathlib import Path

from PIL import Image


PIN_TEXT = "PIN: 076880-000"
TEXT_PAGE_PHRASE = "THE METRIC SYSTEM AND EQUIVALENTS"


def _pdf(objects: list[bytes]) -> bytes:
    """Assemble a PDF 1.4 file from object bodies (already including 'N 0 obj' ... 'endobj')."""
    header = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
    parts = [header]
    offsets = [0]
    pos = len(header)
    for body in objects:
        offsets.append(pos)
        parts.append(body)
        pos += len(body)
        if not body.endswith(b"\n"):
            parts.append(b"\n")
            pos += 1
    xref_start = pos
    n = len(objects) + 1
    xref = [f"xref\n0 {n}\n0000000000 65535 f \n".encode()]
    for off in offsets[1:]:
        xref.append(f"{off:010d} 00000 n \n".encode())
    trailer = (
        f"trailer\n<< /Size {n} /Root 1 0 R >>\nstartxref\n{xref_start}\n%%EOF\n".encode()
    )
    return b"".join(parts + xref + [trailer])


def _obj(n: int, body: bytes) -> bytes:
    if not body.endswith(b"\n"):
        body += b"\n"
    return f"{n} 0 obj\n".encode() + body + b"endobj\n"


def _stream(n: int, content: bytes, extra: bytes = b"") -> bytes:
    dict_bytes = f"<< /Length {len(content)} {extra.decode() if extra else ''}>>".encode()
    # extra should be raw dict entries without brackets if provided; keep simple.
    if extra:
        dict_bytes = b"<< /Length " + str(len(content)).encode() + b" " + extra + b" >>"
    else:
        dict_bytes = f"<< /Length {len(content)} >>".encode()
    return f"{n} 0 obj\n".encode() + dict_bytes + b"\nstream\n" + content + b"\nendstream\nendobj\n"


def build_visual_kinds_pdf(path: Path) -> Path:
    """Write a 5-page PDF: text, vector-only, image-only (scanned), blank, sparse PIN."""
    path = Path(path)
    img = Image.new("RGB", (60, 80), (30, 30, 30))
    for y in range(80):
        for x in range(60):
            img.putpixel((x, y), (40 + (x * 3) % 200, 50, 60 + (y * 2) % 180))
    img_bytes = img.tobytes()  # raw RGB, 60*80*3
    # Flate would need zlib; raw /DeviceRGB /BitsPerComponent 8 is fine.
    import zlib
    img_filtered = zlib.compress(img_bytes)

    # Object map:
    # 1 Catalog, 2 Pages, 3-7 page dicts, 8-12 contents, 13 Font, 14 Image
    font = _obj(13, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    image = _stream(
        14,
        img_filtered,
        extra=b"/Type /XObject /Subtype /Image /Width 60 /Height 80 "
        b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode",
    )

    text_content = (
        b"BT /F1 18 Tf 72 700 Td (" + TEXT_PAGE_PHRASE.encode("ascii") + b") Tj ET\n"
    )
    # A closed triangle and a stroked rectangle — path objects, no text.
    vector_content = b"100 200 m 500 200 l 300 600 l s\n150 120 200 40 re S\n"
    # Image only: scale the 60x80 image to fill the letter page. No text operators.
    scanned_content = b"q 612 0 0 792 0 0 cm /Im0 Do Q\n"
    blank_content = b""
    pin_content = b"BT /F1 12 Tf 400 72 Td (" + PIN_TEXT.encode("ascii") + b") Tj ET\n"

    contents = [
        _stream(8, text_content),
        _stream(9, vector_content),
        _stream(10, scanned_content),
        _stream(11, blank_content),
        _stream(12, pin_content),
    ]

    def page_dict(n: int, contents_n: int, resources: bytes) -> bytes:
        return _obj(
            n,
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents "
            + f"{contents_n} 0 R".encode()
            + b" /Resources "
            + resources
            + b" >>",
        )

    font_res = b"<< /Font << /F1 13 0 R >> >>"
    scan_res = b"<< /XObject << /Im0 14 0 R >> >>"
    empty_res = b"<< >>"
    pages_objs = [
        page_dict(3, 8, font_res),
        page_dict(4, 9, empty_res),
        page_dict(5, 10, scan_res),
        page_dict(6, 11, empty_res),
        page_dict(7, 12, font_res),
    ]
    kids = b"[3 0 R 4 0 R 5 0 R 6 0 R 7 0 R]"
    catalog = _obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    pages = _obj(2, b"<< /Type /Pages /Kids " + kids + b" /Count 5 >>")
    data = _pdf([catalog, pages, *pages_objs, *contents, font, image])
    path.write_bytes(data)
    return path
