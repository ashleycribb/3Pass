"""Fail-first acceptance tests for the visual-page HTML view.

A human reviewing a PDF needs to SEE each page for context. This view is a
separate artifact from the existing reading-order Markdown/HTML (which stays
for AI use) and must never overwrite it.

Rules this file pins down:

* write_visual_html writes visual/<stem>.visual.html and per-page renders
  under visual/pages/, using pypdfium2 only (no PyMuPDF, no pdf2htmlEX).
  The render scale is a required argument; there is no silent default.
* One <section class="pdf-page"> is emitted for every PDF page, in order.
  Blank pages are still emitted and marked blank; they are never dropped.
  Sparse born-digital text (shorter than MIN_TEXT_CHARS, e.g. a PIN) still
  appears in the visual text layer. This file does not change MIN_TEXT_CHARS
  or any existing triage test.
* Born-digital text is drawn as absolutely positioned, transparent text
  spans over the page render so the page looks like the PDF and the text
  stays selectable.
* Pages with at least one vector path or shading object (including those
  inside Form XObjects, via pypdfium2 get_objects max_depth) are marked
  data-vector="true". Pages with none are data-vector="false".
* A scanned / image-only page always shows the page render. If no OCR
  evidence is supplied, there is no text layer and the page carries the
  exact marker "scanned page, no text layer". If OCR evidence is supplied,
  that text may appear only as HELD (never verified). Missing OCR boxes
  are not invented: the held text is shown as a transcript, not as
  positioned spans.
* Held items are drawn as overlay boxes on the visible page; their content
  is not withheld from the visual view.
* pdf_to_md_html.write_outputs calls write_visual_html and leaves the
  existing semantic .html in place. The review front end (review.html)
  includes a "Visual pages" panel linking to the visual HTML when present.
* Asset hrefs in the HTML use POSIX slashes so the files open on Windows
  and POSIX paths. Filesystem paths are pathlib.Path throughout.
* There is no existing s3a-storage tile or maturin binding for visual HTML.
  pack_visual_for_s3a fails closed and names that gap. visual/ is listed in
  the conversion manifest when write_outputs runs.

Fixtures are invented and generated at test time
(tests/fixtures/verified_pdf/make_visual_html_pdf.py).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.fixtures.verified_pdf.make_visual_html_pdf import (  # noqa: E402
    PIN_TEXT,
    TEXT_PAGE_PHRASE,
    build_visual_kinds_pdf,
)

# The documented image scale already used by the verified-PDF converter
# (pdf_to_md_html images_scale / CROP_SCALE). Tests pass it explicitly.
# write_visual_html must take scale as a required argument.
RENDER_SCALE = 2.0

TEXT_PAGE = 1
VECTOR_PAGE = 2
SCANNED_PAGE = 3
BLANK_PAGE = 4
PIN_PAGE = 5


def _vh():
    from scripts.verified_pdf import visual_html as vh
    return vh


@pytest.fixture
def kinds_pdf(tmp_path):
    return build_visual_kinds_pdf(tmp_path / "visual_kinds.pdf")


@pytest.fixture
def visual_out(kinds_pdf, tmp_path):
    out = tmp_path / "converted" / kinds_pdf.stem
    out.mkdir(parents=True)
    _vh().write_visual_html(kinds_pdf, out, RENDER_SCALE)
    return kinds_pdf, out


def _html(out: Path, stem="visual_kinds") -> str:
    p = out / "visual" / f"{stem}.visual.html"
    assert p.is_file(), f"missing visual HTML at {p}"
    return p.read_text(encoding="utf-8")


def _sections(html: str):
    return re.findall(r"<section\b[^>]*class=\"[^\"]*\bpdf-page\b[^\"]*\"[^>]*>.*?</section>", html, re.S)


def _section_for(html: str, page: int) -> str:
    for s in _sections(html):
        if re.search(rf'data-page="{page}"', s):
            return s
    raise AssertionError(f"no pdf-page section for page {page}")


# ---------------------------------------------------------------- writer output


def test_write_visual_html_requires_scale_and_does_not_overwrite_semantic_html(kinds_pdf, tmp_path):
    vh = _vh()
    out = tmp_path / "converted" / kinds_pdf.stem
    out.mkdir(parents=True)
    semantic = out / f"{kinds_pdf.stem}.html"
    semantic.write_text("<html>semantic-keep</html>", encoding="utf-8")
    with pytest.raises(TypeError):
        vh.write_visual_html(kinds_pdf, out)
    vh.write_visual_html(kinds_pdf, out, RENDER_SCALE)
    assert semantic.read_text(encoding="utf-8") == "<html>semantic-keep</html>"
    assert (out / "visual" / f"{kinds_pdf.stem}.visual.html").is_file()
    assert (out / "visual" / "pages" / f"{kinds_pdf.stem}-page-0001.png").is_file()


def test_one_section_per_page_including_blank_and_sparse_pin(visual_out):
    _pdf, out = visual_out
    html = _html(out)
    sections = _sections(html)
    assert len(sections) == 5
    for n in range(1, 6):
        sec = _section_for(html, n)
        assert re.search(r'<img\b[^>]*class="[^"]*\bpdf-page-render\b', sec)
        src = re.search(r'src="([^"]+)"', sec).group(1)
        assert "\\" not in src
        assert Path(src).as_posix() == src
        assert (out / "visual" / Path(src)).is_file()

    blank = _section_for(html, BLANK_PAGE)
    assert 'data-page-class="blank"' in blank
    assert re.search(r"\bblank\b", blank, re.I)

    pin = _section_for(html, PIN_PAGE)
    assert PIN_TEXT in pin
    assert 'class="pdf-text"' in pin or "class='pdf-text'" in pin


def test_text_layer_is_positioned_and_transparent(visual_out):
    _pdf, out = visual_out
    html = _html(out)
    text = _section_for(html, TEXT_PAGE)
    assert TEXT_PAGE_PHRASE in text
    spans = re.findall(r"<span\b[^>]*class=\"[^\"]*\bpdf-text\b[^\"]*\"[^>]*>", text)
    assert spans, "expected positioned pdf-text spans on the text page"
    assert any("position:absolute" in s.replace(" ", "") or "position: absolute" in s for s in spans)
    assert any("color:transparent" in s.replace(" ", "") or "color: transparent" in s for s in spans)
    # scanned and blank pages must not pick up the text-page phrase
    assert TEXT_PAGE_PHRASE not in _section_for(html, SCANNED_PAGE)
    assert TEXT_PAGE_PHRASE not in _section_for(html, BLANK_PAGE)


def test_vector_pages_are_marked_text_pages_are_not(visual_out):
    _pdf, out = visual_out
    html = _html(out)
    assert 'data-vector="true"' in _section_for(html, VECTOR_PAGE)
    assert 'data-vector="false"' in _section_for(html, TEXT_PAGE)
    assert 'data-vector="false"' in _section_for(html, SCANNED_PAGE)
    assert 'data-vector="false"' in _section_for(html, BLANK_PAGE)
    assert 'data-vector="false"' in _section_for(html, PIN_PAGE)


def test_scanned_page_without_ocr_has_render_and_explicit_marker(visual_out):
    _pdf, out = visual_out
    html = _html(out)
    scanned = _section_for(html, SCANNED_PAGE)
    assert 'data-page-class="scanned"' in scanned
    assert "scanned page, no text layer" in scanned
    assert "pdf-text" not in scanned
    assert re.search(r'<img\b[^>]*class="[^"]*\bpdf-page-render\b', scanned)


def test_ocr_evidence_on_scanned_page_is_held_never_verified(kinds_pdf, tmp_path):
    vh = _vh()
    out = tmp_path / "converted" / kinds_pdf.stem
    out.mkdir(parents=True)
    ocr = [{
        "page": SCANNED_PAGE,
        "text": "HELD OCR TRANSCRIPT",
        "bbox": {"l": 50, "t": 50, "r": 300, "b": 80, "coord_origin": "TOPLEFT"},
    }]
    vh.write_visual_html(kinds_pdf, out, RENDER_SCALE, ocr_evidence=ocr)
    scanned = _section_for(_html(out), SCANNED_PAGE)
    assert "HELD OCR TRANSCRIPT" in scanned
    assert "scanned page, no text layer" not in scanned
    assert "held" in scanned.lower()
    assert not re.search(r'data-status="verified"', scanned)
    # OCR must not be labelled verified
    assert "never verified" in scanned.lower() or 'data-verified="never"' in scanned or 'data-status="held"' in scanned


def test_ocr_without_bbox_is_not_given_invented_positions(kinds_pdf, tmp_path):
    vh = _vh()
    out = tmp_path / "converted" / kinds_pdf.stem
    out.mkdir(parents=True)
    ocr = [{"page": SCANNED_PAGE, "text": "OCR WITHOUT BOX"}]
    vh.write_visual_html(kinds_pdf, out, RENDER_SCALE, ocr_evidence=ocr)
    scanned = _section_for(_html(out), SCANNED_PAGE)
    assert "OCR WITHOUT BOX" in scanned
    # no positioned span was invented for this evidence
    assert not re.search(r'<span\b[^>]*class="[^"]*\bpdf-text\b[^"]*"[^>]*>OCR WITHOUT BOX', scanned)
    assert "held" in scanned.lower()


def test_held_items_are_overlays_not_withheld(kinds_pdf, tmp_path):
    vh = _vh()
    out = tmp_path / "converted" / kinds_pdf.stem
    out.mkdir(parents=True)
    held = [{
        "page": TEXT_PAGE,
        "bbox": {"l": 72, "t": 70, "r": 400, "b": 110, "coord_origin": "TOPLEFT"},
        "reason": "table cell value not found in the cell bbox text layer",
        "block_id": "#/tables/0",
    }]
    vh.write_visual_html(kinds_pdf, out, RENDER_SCALE, held_boxes=held)
    html = _html(out)
    text = _section_for(html, TEXT_PAGE)
    assert TEXT_PAGE_PHRASE in text  # still visible
    assert "held-overlay" in text
    assert re.search(r"position:\s*absolute", text)


# ---------------------------------------------------------------- hooks into existing front end and archive listing


def test_write_outputs_calls_visual_writer_and_keeps_semantic_html():
    # Read the source file so this check does not import Docling.
    src = (ROOT / "scripts" / "verified_pdf" / "pdf_to_md_html.py").read_text(encoding="utf-8")
    start = src.index("def write_outputs")
    nxt = src.find("\ndef ", start + 1)
    body = src[start:nxt if nxt != -1 else None]
    assert "write_visual_html" in body
    assert "visual_html" in body


def test_review_html_includes_visual_pages_panel(kinds_pdf, tmp_path):
    from scripts.verified_pdf import verify_conversion as vc
    out = tmp_path / "converted" / kinds_pdf.stem
    out.mkdir(parents=True)
    _vh().write_visual_html(kinds_pdf, out, RENDER_SCALE)
    (out / "review").mkdir()
    rep = {
        "source_pdf": kinds_pdf.name,
        "status": "NEEDS_REVIEW",
        "checks_passed": {},
        "flag_counts": {},
        "flags": [],
    }
    vc.write_review_html(out, rep)
    review = (out / "review" / "review.html").read_text(encoding="utf-8")
    assert "Visual pages" in review
    assert "visual-pages" in review
    assert f"{kinds_pdf.stem}.visual.html" in review
    href = re.search(r'href="([^"]*visual[^"]*)"', review)
    assert href, "review.html must link to the visual HTML"
    assert "\\" not in href.group(1)
    assert Path(href.group(1)).as_posix() == href.group(1)


def test_pack_visual_for_s3a_fails_closed_without_a_binding(visual_out):
    _pdf, out = visual_out
    vh = _vh()
    with pytest.raises(vh.VisualHtmlPackError) as exc:
        vh.pack_visual_for_s3a(out)
    msg = str(exc.value).lower()
    assert "maturin" in msg or "binding" in msg or "tile" in msg
    assert "visual" in msg


def test_min_text_chars_is_unchanged_and_pin_is_still_below_it():
    """Flag only: visual HTML shows the PIN, but existing T1/triage thresholds stay 20."""
    from scripts.verified_pdf import verify_conversion as vc
    assert vc.MIN_TEXT_CHARS == 20
    assert len(PIN_TEXT) < vc.MIN_TEXT_CHARS
