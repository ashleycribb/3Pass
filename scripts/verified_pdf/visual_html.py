"""Page-faithful visual HTML for human verification, separate from the AI HTML.

A reviewer needs to SEE each page for context: tables, drawings, images and
sparse marks stay in place on a render of the page, with a selectable text
layer on top. This writer does not replace Docling's reading-order .html.

  write_visual_html(pdf, out_dir, scale, held_boxes=None, ocr_evidence=None)

`scale` is required (the same image_scale already used by the verified-PDF
converter). There is no silent default.

Page rules (no invented thresholds beyond the documented constants below):

* Every PDF page becomes one <section class="pdf-page">, including blank
  pages, which are marked blank and never dropped.
* Born-digital text, including sparse lines shorter than MIN_TEXT_CHARS,
  is drawn as absolutely positioned transparent spans from the pypdfium2
  text layer. This writer does not change MIN_TEXT_CHARS.
* A page is marked data-vector="true" when it has at least VECTOR_OBJECT_MIN
  path or shading objects, counting inside Form XObjects
  (pypdfium2 get_objects max_depth). Otherwise data-vector="false".
* A page with no text layer and at least one image object is scanned: the
  render is shown. Without OCR evidence the marker is exactly
  "scanned page, no text layer". With OCR evidence the text is labelled
  HELD and never verified. A missing OCR bbox is not invented.
* Held boxes are overlay outlines; the page content stays visible.

Uses pypdfium2 (Apache-2.0 OR BSD-3-Clause) and Pillow only.
"""
from __future__ import annotations

import hashlib
import html
import json
from pathlib import Path

import pypdfium2 as pdfium
from pypdfium2.raw import (
    FPDF_PAGEOBJ_IMAGE,
    FPDF_PAGEOBJ_PATH,
    FPDF_PAGEOBJ_SHADING,
)

# Documented: a page is marked as having vector drawing when this many path
# or shading objects are present (forms included via get_objects max_depth).
VECTOR_OBJECT_MIN = 1
# Form XObject recursion depth. pypdfium2's get_objects default is 15; this
# writer states the same value so it is not a silent fallback.
FORM_MAX_DEPTH = 15


class VisualHtmlPackError(Exception):
    """Raised when visual HTML cannot be packed into an S3A archive."""


def _s3a_visual_binding():
    """Return the s3a module if tile 97 write/read is present; else (None, reason)."""
    try:
        import s3a
    except ImportError as e:
        return None, f"s3a module is not available ({e})"
    required = ("write_visual_page", "enable_addon", "ADDON_EDU", "VISUAL_PAGE_TILE_TYPE")
    missing = [n for n in required if not hasattr(s3a, n)]
    if missing:
        return None, (
            "s3a visual_page binding is not available "
            f"(missing {', '.join(missing)})"
        )
    return s3a, None


def pack_visual_for_s3a(conv_dir, archive_path=None, source_pdf=None, source_record_id=None):
    """Pack visual/ pages into an S3A archive through the maturin binding.

    Uses s3a.write_visual_page (tile 97). If that binding is not released
    or not installed, raises VisualHtmlPackError with an explicit
    not-implemented / not-available message. There is no Python fallback
    encoder. archive_path, source_pdf, and source_record_id (16 bytes)
    are required provenance; they are not invented.
    """
    conv_dir = Path(conv_dir)
    s3a, why = _s3a_visual_binding()
    if s3a is None:
        raise VisualHtmlPackError(
            "s3a visual_page binding is not implemented or not available: "
            f"{why}. No Python fallback encoder exists. Install s3a from "
            "s3a-storage (tile 97 write_visual_page maturin binding) and retry."
        )
    if archive_path is None or source_pdf is None or source_record_id is None:
        raise VisualHtmlPackError(
            "pack_visual_for_s3a requires archive_path, source_pdf, and "
            "source_record_id provenance; none of these is invented"
        )
    archive_path = Path(archive_path)
    source_pdf = Path(source_pdf)
    if isinstance(source_record_id, str):
        source_record_id = source_record_id.encode("utf-8")
    source_record_id = bytes(source_record_id)
    if len(source_record_id) != 16:
        raise VisualHtmlPackError(
            f"source_record_id must be 16 bytes, got {len(source_record_id)}"
        )
    if not source_pdf.is_file():
        raise VisualHtmlPackError(f"source PDF not found: {source_pdf}")
    visual_dir = conv_dir / "visual"
    pages_dir = visual_dir / "pages"
    if not pages_dir.is_dir():
        raise VisualHtmlPackError(f"visual/pages is missing under {conv_dir}")

    scale = _scale_from_conversion(conv_dir, source_pdf, pages_dir)
    pdf_hash = hashlib.sha256(source_pdf.read_bytes()).digest()
    stem = source_pdf.stem
    doc = pdfium.PdfDocument(source_pdf)
    try:
        s3a.enable_addon(str(archive_path), s3a.ADDON_EDU)
        n_pages = len(doc)
        for i, page in enumerate(doc):
            page_no = i + 1
            png_path = pages_dir / f"{stem}-page-{page_no:04d}.png"
            if not png_path.is_file():
                raise VisualHtmlPackError(f"missing visual render {png_path.name}")
            image = png_path.read_bytes()
            if not image:
                raise VisualHtmlPackError(f"empty visual render {png_path.name}")
            width_px, height_px = _png_size(image)
            klass, flags, marker, spans, held = _page_pack_fields(page, doc, page_no)
            s3a.write_visual_page(
                str(archive_path),
                pdf_hash,
                i,
                source_record_id,
                klass,
                flags,
                marker,
                width_px,
                height_px,
                int(round(scale * 1000)),
                image,
                spans,
                held,
            )
        return n_pages
    finally:
        doc.close()


def _scale_from_conversion(conv_dir: Path, source_pdf: Path, pages_dir: Path) -> float:
    manifest_path = conv_dir / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if "image_scale" not in manifest or manifest["image_scale"] is None:
            raise VisualHtmlPackError(
                "conversion manifest is missing image_scale; no render-scale default"
            )
        scale = float(manifest["image_scale"])
        if scale <= 0:
            raise VisualHtmlPackError(f"image_scale must be positive, got {scale}")
        return scale
    # Derive scale from the first render vs the PDF page size (evidence, not a default).
    pngs = sorted(pages_dir.glob(f"{source_pdf.stem}-page-*.png"))
    if not pngs:
        raise VisualHtmlPackError("no visual page renders and no manifest image_scale")
    width_px, _ = _png_size(pngs[0].read_bytes())
    doc = pdfium.PdfDocument(source_pdf)
    try:
        width_pt = doc[0].get_width()
    finally:
        doc.close()
    if width_pt <= 0:
        raise VisualHtmlPackError("source PDF page width is not positive")
    scale = width_px / float(width_pt)
    if scale <= 0:
        raise VisualHtmlPackError("could not derive a positive render scale from visual/pages")
    return scale


def _png_size(image: bytes) -> tuple[int, int]:
    from io import BytesIO
    from PIL import Image
    with Image.open(BytesIO(image)) as im:
        return im.size


def _page_pack_fields(page, doc, page_no):
    try:
        from . import technical_manual as tm
        from . import verify_conversion as vc
    except ImportError:
        import technical_manual as tm
        import verify_conversion as vc
    # Build a temporary Pdf wrapper for triage/layer signals when possible.
    # Avoid opening a second document: use pypdfium2 objects directly plus
    # the same rules as triage.
    tp = page.get_textpage()
    raw = (tp.get_text_range() or "")
    n_chars = len(raw.strip())
    klass_name = _page_class(page, n_chars)
    flags = 0
    if _vector_count(page) >= VECTOR_OBJECT_MIN:
        flags |= 1  # VISUAL_FLAG_HAS_VECTOR
    spans = []
    width_pt = page.get_width()
    height_pt = page.get_height()
    if n_chars:
        flags |= 2  # VISUAL_FLAG_HAS_TEXT_LAYER
        for line, box in _lines(tp):
            if box is None or width_pt <= 0 or height_pt <= 0:
                continue
            l, b, r, t = box
            spans.append(
                (
                    int(round(1_000_000 * l / width_pt)),
                    int(round(1_000_000 * (height_pt - t) / height_pt)),
                    int(round(1_000_000 * r / width_pt)),
                    int(round(1_000_000 * (height_pt - b) / height_pt)),
                    0,
                    line,
                )
            )
    if klass_name == "scanned":
        klass = 2
        marker = 1  # scanned, no text layer
    elif klass_name == "blank":
        klass = 3
        marker = 2
    else:
        klass = 1
        marker = 0
    held = []
    # Silence unused imports if triage is used later.
    _ = (tm, vc)
    return klass, flags, marker, spans, held


def write_visual_html(pdf_path, out_dir, scale, held_boxes=None, ocr_evidence=None, document_type=None):
    """Write visual/<stem>.visual.html and visual/pages/* renders under out_dir.

    Does not write or overwrite out_dir/<stem>.html (the semantic conversion).
    document_type is the record from document_type.py (or None); it is marked on <body> as
    data-document-type and data-detection-status. Per-page markers are unchanged.
    """
    if scale is None:
        raise TypeError("scale is required; there is no silent default")
    scale = float(scale)
    if scale <= 0:
        raise ValueError("scale must be a positive number")

    pdf_path = Path(pdf_path)
    out_dir = Path(out_dir)
    visual_dir = out_dir / "visual"
    pages_dir = visual_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    held_boxes = list(held_boxes or [])
    ocr_by_page: dict[int, list] = {}
    for item in ocr_evidence or []:
        ocr_by_page.setdefault(int(item["page"]), []).append(item)

    doc = pdfium.PdfDocument(str(pdf_path))
    sections = []
    try:
        for index in range(len(doc)):
            page_no = index + 1
            page = doc[index]
            sections.append(
                _render_page(
                    pdf_path.stem,
                    page,
                    page_no,
                    scale,
                    pages_dir,
                    [h for h in held_boxes if int(h["page"]) == page_no],
                    ocr_by_page.get(page_no, []),
                )
            )
    finally:
        doc.close()

    html_path = visual_dir / f"{pdf_path.stem}.visual.html"
    html_path.write_text(_document(pdf_path.name, sections, document_type), encoding="utf-8")
    return html_path


def refresh_from_conversion(pdf_path, conv_dir, view=None):
    """Rebuild visual HTML using image_scale from manifest.json and any held/OCR evidence.

    Fails closed if the manifest is missing image_scale (no silent default).
    """
    conv_dir = Path(conv_dir)
    manifest_path = conv_dir / "manifest.json"
    if not manifest_path.is_file():
        raise VisualHtmlPackError("manifest.json is missing; image_scale cannot be invented")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if "image_scale" not in manifest:
        raise VisualHtmlPackError("manifest.json has no image_scale; a scale cannot be invented")
    held, ocr = _evidence_from_view(view, conv_dir)
    return write_visual_html(pdf_path, conv_dir, manifest["image_scale"], held_boxes=held, ocr_evidence=ocr,
                             document_type=manifest.get("document_type"))


def _evidence_from_view(view, conv_dir: Path):
    held = []
    ocr = []
    held_path = Path(conv_dir) / "verified" / "held_blocks.json"
    if held_path.is_file():
        for block in json.loads(held_path.read_text(encoding="utf-8")):
            if block.get("bbox") and block.get("page"):
                held.append({
                    "page": block["page"],
                    "bbox": block["bbox"],
                    "reason": block.get("held_reason") or "",
                    "block_id": block.get("block_id") or "",
                })
    if not view:
        return held, ocr
    for b in view.get("blocks") or []:
        pages = b.get("pages") or ([b["page"]] if b.get("page") else [])
        if b.get("status") == "held" and b.get("bbox"):
            for p in pages:
                held.append({
                    "page": p,
                    "bbox": b["bbox"],
                    "reason": "; ".join(b.get("held_reason") or []) if isinstance(b.get("held_reason"), list) else (b.get("held_reason") or ""),
                    "block_id": b.get("id") or b.get("block_id") or "",
                })
        if b.get("ocr"):
            for p in pages:
                for engine in b["ocr"]:
                    item = {"page": p, "text": engine.get("text") or "", "status": "held"}
                    if b.get("bbox"):
                        item["bbox"] = b["bbox"]
                    ocr.append(item)
    return held, ocr


def _page_class(page, n_chars: int) -> str:
    """Classify a page for the visual view without applying MIN_TEXT_CHARS."""
    has_image = any(
        obj.type == FPDF_PAGEOBJ_IMAGE
        for obj in page.get_objects(filter=[FPDF_PAGEOBJ_IMAGE], max_depth=FORM_MAX_DEPTH)
    )
    if n_chars == 0 and _is_blank_render(page):
        return "blank"
    if n_chars == 0 and has_image:
        return "scanned"
    return "born_digital"


def _is_blank_render(page, probe_scale=0.25) -> bool:
    """True when the page renders as a single colour (matches verify_conversion.is_blank's render test)."""
    img = page.render(scale=probe_scale).to_pil().convert("L")
    lo, hi = img.getextrema()
    return lo == hi


def _vector_count(page) -> int:
    return sum(
        1
        for _ in page.get_objects(
            filter=[FPDF_PAGEOBJ_PATH, FPDF_PAGEOBJ_SHADING],
            max_depth=FORM_MAX_DEPTH,
        )
    )


def _render_page(stem, page, page_no, scale, pages_dir: Path, held_boxes, ocr_items) -> str:
    width_pt = page.get_width()
    height_pt = page.get_height()
    pil = page.render(scale=scale).to_pil()
    image_name = f"{stem}-page-{page_no:04d}.png"
    pil.save(pages_dir / image_name)
    src = (Path("pages") / image_name).as_posix()
    w_px, h_px = pil.size

    tp = page.get_textpage()
    raw_text = (tp.get_text_range() or "")
    n_chars = len(raw_text.strip())
    klass = _page_class(page, n_chars)
    vector = "true" if _vector_count(page) >= VECTOR_OBJECT_MIN else "false"

    layers = [
        f'<img class="pdf-page-render" src="{html.escape(src)}" alt="Page {page_no}" '
        f'width="{w_px}" height="{h_px}">'
    ]
    if n_chars:
        layers.append(_text_layer(tp, width_pt, height_pt))
    if klass == "scanned":
        layers.extend(_scanned_text(ocr_items, width_pt, height_pt))
    for box in held_boxes:
        overlay = _box_style(box.get("bbox") or {}, width_pt, height_pt)
        if overlay is None:
            continue
        reason = html.escape(str(box.get("reason") or "held"))
        bid = html.escape(str(box.get("block_id") or ""))
        layers.append(
            f'<div class="held-overlay" data-block-id="{bid}" title="held: {reason}" style="{overlay}"></div>'
        )
    if klass == "blank":
        layers.append('<div class="pdf-page-marker">blank</div>')

    return (
        f'<section class="pdf-page" data-page="{page_no}" data-page-class="{klass}" '
        f'data-vector="{vector}" style="position:relative;width:{w_px}px;height:{h_px}px">'
        + "".join(layers)
        + "</section>"
    )


def _text_layer(tp, width_pt, height_pt) -> str:
    spans = []
    for line, box in _lines(tp):
        style = _css_box(box, width_pt, height_pt, origin="BOTTOMLEFT")
        if style is None:
            continue
        spans.append(
            f'<span class="pdf-text" style="position:absolute;{style}color:transparent">'
            f"{html.escape(line)}</span>"
        )
    if not spans:
        return ""
    return '<div class="pdf-text-layer">' + "".join(spans) + "</div>"


def _lines(tp):
    """Yield each text line (spaces kept, so a phrase stays contiguous) and its union box."""
    cur, box = [], None
    for i in range(tp.count_chars()):
        ch = tp.get_text_range(i, 1)
        if ch in "\r\n":
            if cur:
                yield "".join(cur), box
                cur, box = [], None
            continue
        l, b, r, t = tp.get_charbox(i)
        cur.append(ch)
        if ch.strip():
            box = _union(box, (l, b, r, t))
    if cur:
        yield "".join(cur), box


def _union(box, nxt):
    l, b, r, t = nxt
    if box is None:
        return (l, b, r, t)
    return (min(box[0], l), min(box[1], b), max(box[2], r), max(box[3], t))


def _scanned_text(ocr_items, width_pt, height_pt) -> list[str]:
    if not ocr_items:
        return ['<div class="pdf-page-marker">scanned page, no text layer</div>']
    parts = []
    for item in ocr_items:
        text = item.get("text") or ""
        bbox = item.get("bbox")
        style = _box_style(bbox, width_pt, height_pt) if bbox else None
        if style is not None:
            parts.append(
                f'<span class="pdf-text ocr-held" data-status="held" data-verified="never" '
                f'style="position:absolute;{style}color:transparent">{html.escape(text)}</span>'
            )
        else:
            parts.append(
                '<div class="ocr-held-transcript" data-status="held" data-verified="never">'
                f"HELD (OCR, never verified): {html.escape(text)}</div>"
            )
    return parts


def _box_style(bbox, width_pt, height_pt) -> str | None:
    if not bbox:
        return None
    origin = bbox.get("coord_origin")
    if origin is None and all(k in bbox for k in ("l", "t", "r", "b")):
        # A bbox without a declared origin is not positioned; coordinates are not invented.
        return None
    if origin not in {"TOPLEFT", "BOTTOMLEFT"}:
        return None
    return _css_box((bbox["l"], bbox["t"], bbox["r"], bbox["b"]), width_pt, height_pt, origin)


def _css_box(box, width_pt, height_pt, origin: str) -> str | None:
    if box is None or width_pt <= 0 or height_pt <= 0:
        return None
    if origin == "BOTTOMLEFT":
        l, b, r, t = box
        top_pt = height_pt - t
        height = t - b
    else:
        l, t, r, b = box
        top_pt = t
        height = b - t
    width = r - l
    if width <= 0 or height <= 0:
        return None
    left_pct = 100.0 * l / width_pt
    top_pct = 100.0 * top_pt / height_pt
    width_pct = 100.0 * width / width_pt
    height_pct = 100.0 * height / height_pt
    return (
        f"left:{left_pct:.4f}%;top:{top_pct:.4f}%;"
        f"width:{width_pct:.4f}%;height:{height_pct:.4f}%;"
    )


def _document(title: str, sections: list[str], document_type=None) -> str:
    body = "\n".join(sections)
    body_attrs = ""
    if document_type is not None:
        try:
            from . import document_type as dt
        except ImportError:
            import document_type as dt
        body_attrs = " " + dt.attributes(document_type)
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<title>Visual pages: {html.escape(title)}</title>
<style>
body{{margin:0;background:#5c5c5c;font-family:system-ui,sans-serif;color:#111}}
.pdf-page{{margin:1.5rem auto;background:#fff;box-shadow:0 0 8px #0008;overflow:hidden}}
.pdf-page-render{{display:block;width:100%;height:auto}}
.pdf-text-layer{{position:absolute;inset:0}}
.pdf-text{{white-space:pre;line-height:1}}
.held-overlay{{border:2px solid #d97706;background:rgba(217,119,6,.12);pointer-events:none;box-sizing:border-box;position:absolute}}
.pdf-page-marker,.ocr-held-transcript{{position:absolute;left:8px;bottom:8px;background:#fff4e5;border-left:4px solid #d97706;padding:.3rem .6rem;font-size:14px}}
</style>
</head>
<body{body_attrs}>
{body}
</body></html>
"""
