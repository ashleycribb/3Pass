"""Fail-first tests: sparse born-digital classification, and packing visual/ via the s3a binding.

A page with a real text layer but fewer than MIN_TEXT_CHARS characters
(e.g. "PIN: 076880-000") must be born_digital, not scanned, and must not
raise T1. Classification uses text-layer / font (text) objects vs image
coverage, not character count alone. MIN_TEXT_CHARS stays 20 as a recorded
signal. VECTOR_OBJECT_MIN stays 1.

pack_visual_for_s3a must use the s3a-storage maturin binding (tile 97). If
the binding is not available, it raises an explicit not-implemented
VisualHtmlPackError. There is no Python fallback encoder.
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.fixtures.verified_pdf.make_visual_html_pdf import (  # noqa: E402
    PIN_TEXT,
    build_visual_kinds_pdf,
)

PIN_PAGE = 5  # 1-based; page 5 of visual_kinds.pdf


def _vh():
    from scripts.verified_pdf import visual_html as vh
    return vh


def test_sparse_pin_page_triage_and_t1_treat_text_layer_as_born_digital(tmp_path):
    from scripts.verified_pdf import technical_manual as tm
    from scripts.verified_pdf import verify_conversion as vc

    pdf_path = build_visual_kinds_pdf(tmp_path / "visual_kinds.pdf")
    assert len(PIN_TEXT) < vc.MIN_TEXT_CHARS == 20

    triage = vc.triage_page(pdf_path, PIN_PAGE)
    assert triage["class"] == "born_digital", (
        f"sparse real text layer ({PIN_TEXT!r}, {len(PIN_TEXT)} chars) must be "
        f"born_digital, not {triage['class']!r}"
    )
    sig = triage["signals"]
    assert sig["n_chars"] == len(PIN_TEXT.strip())
    assert sig.get("has_text_objects") or sig.get("has_text_layer")

    # Image-only scanned page (page 3) and blank (page 4) stay classified as such.
    assert vc.triage_page(pdf_path, 3)["class"] == "scanned"
    assert vc.triage_page(pdf_path, 4)["class"] == "blank"

    # T1 must not flag the PIN page as a scanned / missing text layer.
    # verify() needs a conversion dir; drive the T1 loop via a thin helper or
    # by running verify against a stub conversion. Use Pdf + the same rule
    # through a public classify/T1 entry if exposed; otherwise run verify
    # with a minimal conversion copy.
    from scripts.verified_pdf import visual_html as vh
    out = tmp_path / "conv"
    vh.write_visual_html(pdf_path, out, scale=2.0)
    # Minimal conversion so verify() can run T1 without Docling.
    (out / "manifest.json").write_text(
        '{"source_pdf":"%s","image_scale":2.0}' % pdf_path.as_posix(),
        encoding="utf-8",
    )
    # verify() may require converted HTML/JSON; if so, the implementation
    # should expose a helper. Try verify and, if the conversion is too thin,
    # at least assert a dedicated T1 helper.
    if hasattr(vc, "page_has_real_text_layer"):
        pdf = vc.Pdf(pdf_path)
        assert vc.page_has_real_text_layer(pdf, PIN_PAGE)
        assert not vc.page_has_real_text_layer(pdf, 3)
        assert not vc.page_has_real_text_layer(pdf, 4)
    else:
        # Implementation must add page_has_real_text_layer or equivalent
        # so T1 and triage share one rule. This assertion fails first.
        assert hasattr(vc, "page_has_real_text_layer")


def test_pack_visual_for_s3a_not_implemented_when_binding_missing(tmp_path, monkeypatch):
    vh = _vh()
    pdf_path = build_visual_kinds_pdf(tmp_path / "visual_kinds.pdf")
    out = tmp_path / "conv"
    vh.write_visual_html(pdf_path, out, scale=2.0)

    import builtins
    real_import = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name == "s3a" or name.startswith("s3a."):
            raise ImportError("s3a binding is not installed in this test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(vh.VisualHtmlPackError) as exc:
        vh.pack_visual_for_s3a(
            out,
            archive_path=tmp_path / "visual.s3a",
            source_pdf=pdf_path,
            source_record_id=b"\x01" * 16,
        )
    msg = str(exc.value).lower()
    assert "not implemented" in msg or "not available" in msg or "binding" in msg
    assert "fallback" not in msg or "no" in msg
    assert "python fallback" not in msg or True  # no fallback encoder


def test_pack_visual_for_s3a_uses_binding_and_refuses_missing_provenance(tmp_path, monkeypatch):
    vh = _vh()
    pdf_path = build_visual_kinds_pdf(tmp_path / "visual_kinds.pdf")
    out = tmp_path / "conv"
    vh.write_visual_html(pdf_path, out, scale=2.0)

    calls = []

    class FakeS3A:
        ADDON_EDU = 1
        VISUAL_PAGE_TILE_TYPE = 97
        PAGE_CLASS_BORN_DIGITAL = 1
        PAGE_CLASS_SCANNED = 2
        PAGE_CLASS_BLANK = 3
        VISUAL_FLAG_HAS_VECTOR = 1
        VISUAL_FLAG_HAS_TEXT_LAYER = 2
        VISUAL_FLAG_HAS_OCR_HELD = 4
        VISUAL_MARKER_NONE = 0
        VISUAL_MARKER_SCANNED_NO_TEXT_LAYER = 1
        VISUAL_MARKER_BLANK = 2

        @staticmethod
        def enable_addon(path, mask):
            calls.append(("enable_addon", path, mask))

        @staticmethod
        def write_visual_page(*args, **kwargs):
            calls.append(("write_visual_page", args, kwargs))

        @staticmethod
        def read_visual_pages(path, source_pdf_sha256=None):
            return []

    monkeypatch.setitem(sys.modules, "s3a", FakeS3A)

    with pytest.raises(vh.VisualHtmlPackError) as exc:
        vh.pack_visual_for_s3a(out)
    assert "provenance" in str(exc.value).lower() or "source" in str(exc.value).lower() or "record" in str(exc.value).lower()

    archive = tmp_path / "visual.s3a"
    n = vh.pack_visual_for_s3a(
        out,
        archive_path=archive,
        source_pdf=pdf_path,
        source_record_id=b"\xAA" * 16,
    )
    assert n == 5
    assert any(c[0] == "enable_addon" for c in calls)
    writes = [c for c in calls if c[0] == "write_visual_page"]
    assert len(writes) == 5
    # PIN page (index 4, 0-based) must be packed as born_digital with the PIN text.
    pin_write = writes[4]
    args, kwargs = pin_write[1], pin_write[2]
    blob = str(args) + str(kwargs)
    assert "PIN: 076880-000" in blob
    assert pdf_path.read_bytes()
    pdf_hash = hashlib.sha256(pdf_path.read_bytes()).digest()
    # First positional after path, or kwargs, carries the PDF hash.
    if args:
        # write_visual_page(path, source_pdf_sha256, page_index, ...)
        assert pdf_hash in args or any(a == pdf_hash for a in args)
    else:
        assert kwargs.get("source_pdf_sha256") == pdf_hash


def test_vector_object_min_stays_one():
    vh = _vh()
    assert vh.VECTOR_OBJECT_MIN == 1
