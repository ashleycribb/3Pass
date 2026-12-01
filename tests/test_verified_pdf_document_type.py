"""Fail-first acceptance tests for document-type detection (first step of ingest).

3Pass handles more than academic papers. Before an extraction profile runs it
must name the document TYPE of the whole file, or stop and ask a person. Page
class (born_digital / scanned / blank / broken_text_layer) is a different,
per-page label and is not changed here.

Rules this file pins down:

* scripts/verified_pdf/document_type.py exposes detect_document_type(pdf) ->
  {"type", "status", "signals", "conflicts", "reasons", "question", "profile"}.
  There is no numeric confidence score and no numeric cutoff anywhere.
* status "accepted": exactly one type's required signals are all present and no
  other type's required signals are present. Otherwise status "abstained",
  type None, and the human question is returned. Detection never guesses.
* Required signals (documented in the module, no silent extras):
  academic_paper     a lone "Abstract" or "References" heading line in a text layer
  technical_manual   a manual identifier ("TM <n>-<n>" or "TO <n>-<n>") inside the
                     header or footer band (technical_manual.FOLIO_BAND_FRACTION)
  form               a PDF form field (widget annotation) on some page
  slide_deck, financial_statement, other: never auto-accepted. Human answer only.
* A human answer is --profile (academic | technical_manual) or --document-type
  with --reviewer. --document-type without a reviewer is rejected. A human answer
  is used as given; detection does not run and nothing overrides it.
* ingest with an abstained type does NOT convert, does NOT run GROBID, does NOT
  build a verified view, and does NOT fall back to the academic profile. It writes
  the visual HTML, a manifest and a review page with the question.
* A recognised type that has no extraction profile yet (form, slide_deck,
  financial_statement, other) writes the visual HTML and holds structured
  extraction. It does not run the academic path.
* The type is recorded in manifest.json ("document_type"), in the review page
  (a banner) and in the visual HTML (data-document-type on <body>).
* Hrefs and manifest paths use POSIX slashes. Paths are pathlib.Path.

Fixtures are invented and generated at test time
(tests/fixtures/verified_pdf/make_document_type_pdf.py plus the existing
sample_paper.pdf and make_technical_manual_pdf.py, which are only read).
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "fixtures" / "verified_pdf"))

from scripts.verified_pdf import agent_tool as at  # noqa: E402
from make_document_type_pdf import (  # noqa: E402
    build_financial, build_folio_pages_without_identifier, build_form,
    build_form_lookalike, build_letter, build_manual_id_mid_page_only,
    build_one_page_header, build_page_number_footers_with_abstract,
    build_repeating_footer, build_repeating_header, build_running_header_only,
    build_scholarly_and_manual, build_slides,
)
from make_technical_manual_pdf import build_manual, build_scanned  # noqa: E402

SAMPLE_PAPER = ROOT / "tests" / "fixtures" / "verified_pdf" / "sample_paper.pdf"
QUESTION_HEAD = "What type of document is this PDF?"
DOCLING = importlib.util.find_spec("docling") is not None


class _LazyModule:
    """Imports the module under test on first attribute access, so on current main every test
    fails in its own body (not in fixture setup)."""

    def __getattr__(self, name):
        return getattr(importlib.import_module("scripts.verified_pdf.document_type"), name)

    def __setattr__(self, name, value):
        setattr(importlib.import_module("scripts.verified_pdf.document_type"), name, value)


@pytest.fixture
def dt():
    return _LazyModule()


@pytest.fixture
def manual_pdf(tmp_path):
    return build_manual(tmp_path / "manual")["pdf"]


def _walk(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _walk(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _walk(v)
    else:
        yield value


# ------------------------------------------------------------ detector API

def test_detector_returns_status_signals_and_question_not_a_bare_guess(dt):
    rec = dt.detect_document_type(SAMPLE_PAPER)
    for key in ("type", "status", "signals", "conflicts", "reasons", "question", "profile"):
        assert key in rec, f"missing {key}"
    assert rec["status"] in ("accepted", "abstained")


def test_record_has_no_numeric_confidence(dt, tmp_path):
    for pdf in (SAMPLE_PAPER, build_letter(tmp_path)):
        rec = dt.detect_document_type(pdf)
        flat = list(_walk(rec))
        assert not any(isinstance(v, float) for v in flat), "no float score or ratio may be recorded"
        assert not any(isinstance(k, str) and ("confidence" in k or "score" in k) for k in flat)


def test_academic_fixture_is_accepted_as_academic_paper(dt):
    rec = dt.detect_document_type(SAMPLE_PAPER)
    assert rec["status"] == "accepted"
    assert rec["type"] == "academic_paper"
    assert rec["profile"] == "academic"
    assert rec["question"] is None
    assert [h["text"] for h in rec["signals"]["scholarly_headings"]] == ["Abstract", "References"]


def test_technical_manual_fixture_is_accepted_as_technical_manual(dt, manual_pdf):
    rec = dt.detect_document_type(manual_pdf)
    assert rec["status"] == "accepted"
    assert rec["type"] == "technical_manual"
    assert rec["profile"] == "technical_manual"
    ids = rec["signals"]["manual_identifiers"]
    assert {i["text"] for i in ids} == {"TM 99-01"}
    assert {i["band"] for i in ids} == {"header"}
    assert [i["page"] for i in ids] == [1, 2, 3]


def test_different_input_gives_different_output(dt, manual_pdf):
    academic = dt.detect_document_type(SAMPLE_PAPER)
    manual = dt.detect_document_type(manual_pdf)
    assert academic["type"] != manual["type"]
    assert academic["profile"] != manual["profile"]
    assert academic["signals"] != manual["signals"]


def test_form_field_is_accepted_as_form_without_a_profile(dt, tmp_path):
    rec = dt.detect_document_type(build_form(tmp_path))
    assert rec["status"] == "accepted"
    assert rec["type"] == "form"
    assert rec["profile"] is None
    assert rec["signals"]["form_fields"] == [{"page": 1, "count": 1}]


def test_a_table_of_labels_without_a_form_field_is_not_a_form(dt, tmp_path):
    rec = dt.detect_document_type(build_form_lookalike(tmp_path))
    assert rec["status"] == "abstained"
    assert rec["type"] is None


def test_running_header_plus_scholarly_heading_abstains(dt, tmp_path):
    """A repeating header is a technical_manual signal; with a scholarly heading the types conflict.

    Flagged edit of test_running_header_text_alone_is_not_a_manual_signal. Ashley approved
    repeating header/footer bands as a technical_manual signal, so this fixture (a journal-style
    running header plus Abstract) is no longer accepted as academic_paper. The assertion that
    there is no TM/TO identifier is kept. The type must not be guessed; both types are named.
    """
    rec = dt.detect_document_type(build_running_header_only(tmp_path))
    assert rec["status"] == "abstained"
    assert rec["type"] is None
    assert rec["signals"]["manual_identifiers"] == []
    assert rec["signals"]["running_folios"]
    assert {hit["text"] for hit in rec["signals"]["running_folios"]} == {"Journal of Invented Results"}
    assert rec["conflicts"] == ["academic_paper", "technical_manual"]


def test_manual_identifier_outside_the_folio_bands_is_not_a_signal(dt, tmp_path):
    rec = dt.detect_document_type(build_manual_id_mid_page_only(tmp_path))
    assert rec["signals"]["manual_identifiers"] == []
    assert rec["status"] == "abstained"


# ------------------------------------------------------------ abstain / ask

@pytest.mark.parametrize("builder", [
    build_letter,              # no required signal at all
    build_slides,              # slide-like layout is never auto-accepted
    build_financial,           # numeric lines are never auto-accepted
    build_scholarly_and_manual,  # two types' required signals both present
    build_scanned,             # image-only: no text layer to read
])
def test_unrecognised_or_conflicting_input_abstains_and_asks(dt, tmp_path, builder):
    rec = dt.detect_document_type(builder(tmp_path))
    assert rec["status"] == "abstained"
    assert rec["type"] is None, "abstain must not return a type"
    assert rec["profile"] is None
    assert rec["reasons"], "the reason for abstaining must be recorded"
    q = rec["question"]
    assert q.startswith(QUESTION_HEAD)
    assert "will not guess" in q
    for doc_type in dt.DOCUMENT_TYPES:
        assert f"--document-type {doc_type}" in q
    assert "--profile" in q and "--reviewer" in q
    assert "Why 3Pass is unsure:" in q


def test_conflict_names_both_types(dt, tmp_path):
    rec = dt.detect_document_type(build_scholarly_and_manual(tmp_path))
    assert rec["conflicts"] == ["academic_paper", "technical_manual"]
    assert rec["type"] is None


def test_scanned_file_does_not_come_back_as_academic(dt, tmp_path):
    rec = dt.detect_document_type(build_scanned(tmp_path))
    assert rec["type"] != "academic_paper"
    assert rec["signals"]["text_layer_pages"] == 0


# ------------------------------------------------------------ human answers

def test_profile_is_a_valid_human_answer_without_running_detection(dt, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("detection must not run when a human has answered")
    monkeypatch.setattr("scripts.verified_pdf.document_type.detect_document_type", boom)
    rec = dt.resolve_document_type(build_letter(tmp_path), profile="technical_manual")
    assert rec["status"] == "human_set"
    assert rec["type"] == "technical_manual"
    assert rec["profile"] == "technical_manual"
    rec = dt.resolve_document_type(build_letter(tmp_path), profile="academic")
    assert (rec["status"], rec["type"], rec["profile"]) == ("human_set", "academic_paper", "academic")


def test_document_type_answer_requires_a_reviewer(dt, tmp_path):
    pdf = build_letter(tmp_path)
    for reviewer in (None, "", "   "):
        with pytest.raises(dt.DocumentTypeError, match="reviewer"):
            dt.resolve_document_type(pdf, document_type="form", reviewer=reviewer)


def test_document_type_answer_with_reviewer_is_recorded(dt, tmp_path):
    rec = dt.resolve_document_type(build_letter(tmp_path), document_type="slide_deck", reviewer="A. Reviewer")
    assert rec["status"] == "human_set"
    assert rec["type"] == "slide_deck"
    assert rec["profile"] is None
    assert rec["reviewer"] == "A. Reviewer"
    assert re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", rec["reviewed_at"])


def test_invalid_or_contradictory_human_answers_are_rejected(dt, tmp_path):
    pdf = build_letter(tmp_path)
    with pytest.raises(dt.DocumentTypeError):
        dt.resolve_document_type(pdf, document_type="novel", reviewer="A. Reviewer")
    with pytest.raises(dt.DocumentTypeError):
        dt.resolve_document_type(pdf, profile="form")
    with pytest.raises(dt.DocumentTypeError, match="conflict"):
        dt.resolve_document_type(pdf, document_type="form", profile="academic", reviewer="A. Reviewer")


def test_resolve_without_a_human_answer_returns_the_detection(dt, manual_pdf):
    assert dt.resolve_document_type(manual_pdf) == dt.detect_document_type(manual_pdf)


def test_cli_accepts_document_type_and_reviewer():
    ns = at.build_parser().parse_args(
        ["ingest", "x.pdf", "--document-type", "form", "--reviewer", "A. Reviewer"])
    assert (ns.document_type, ns.reviewer) == ("form", "A. Reviewer")
    ns = at.build_parser().parse_args(["ingest", "x.pdf"])
    assert (ns.document_type, ns.reviewer, ns.profile) == (None, None, None)
    with pytest.raises(SystemExit):
        at.build_parser().parse_args(["ingest", "x.pdf", "--document-type", "novel"])


# ------------------------------------------------------------ ingest wiring

class _Pipeline:
    """Stands in for Docling, GROBID and the verified view so ingest wiring is tested without them."""

    def __init__(self, monkeypatch, allowed=True):
        self.convert_calls, self.view_calls, self.shard_calls = [], [], []
        pipeline = self

        def convert(pdf, out, **kw):
            if not allowed:
                raise AssertionError("conversion must not run for this input")
            pipeline.convert_calls.append(dict(kw, pdf=pdf))

        def run_shards(pdf, out, **kw):
            if not allowed:
                raise AssertionError("conversion must not run for this input")
            pipeline.shard_calls.append(dict(kw, pdf=pdf))
            return {"view": _view()}

        def build_view(pdf, conv_dir, **kw):
            if not allowed:
                raise AssertionError("verified view must not be built for this input")
            pipeline.view_calls.append(dict(kw, pdf=pdf))
            return _view()

        conv = types.ModuleType("scripts.verified_pdf.pdf_to_md_html")
        conv.convert = convert
        par = types.ModuleType("scripts.verified_pdf.parallel")
        par.run_shards = run_shards
        pkg = sys.modules["scripts.verified_pdf"]
        for name, mod in (("pdf_to_md_html", conv), ("parallel", par)):
            monkeypatch.setitem(sys.modules, f"scripts.verified_pdf.{name}", mod)
            monkeypatch.setattr(pkg, name, mod, raising=False)
        monkeypatch.setattr(at, "build_verified_view", build_view)


def _view():
    return {"document_status": "stub", "counts": {}, "reading_order_verified": False, "pages": []}


def _conv_dir(tmp_path, pdf):
    return tmp_path / "out" / Path(pdf).stem


def _read_manifest(tmp_path, pdf):
    return json.loads((_conv_dir(tmp_path, pdf) / "manifest.json").read_text(encoding="utf-8"))


def test_unknown_type_does_not_convert_run_grobid_or_fall_back_to_academic(tmp_path, monkeypatch):
    pipe = _Pipeline(monkeypatch, allowed=False)
    pdf = build_letter(tmp_path / "in")
    (res,) = at.ingest([pdf], tmp_path / "out", grobid="http://grobid.invalid")
    assert res["status"] == "NEEDS_DOCUMENT_TYPE"
    assert res["question"].startswith(QUESTION_HEAD)
    conv_dir = _conv_dir(tmp_path, pdf)
    assert not (conv_dir / "verified").exists()
    assert not list(conv_dir.rglob("*.verified.json"))
    assert not list(conv_dir.rglob("*.docling.json"))
    assert not (pipe.convert_calls or pipe.view_calls or pipe.shard_calls)


def test_unknown_type_still_writes_visual_html_manifest_and_review_with_the_question(tmp_path, monkeypatch):
    _Pipeline(monkeypatch, allowed=False)
    pdf = build_letter(tmp_path / "in")
    at.ingest([pdf], tmp_path / "out")
    conv_dir = _conv_dir(tmp_path, pdf)
    visual = (conv_dir / "visual" / "letter.visual.html").read_text(encoding="utf-8")
    assert 'data-document-type="unresolved"' in visual
    assert 'data-detection-status="abstained"' in visual
    manifest = _read_manifest(tmp_path, pdf)
    assert manifest["document_type"]["status"] == "abstained"
    assert manifest["document_type"]["type"] is None
    assert manifest["structured_extraction"] == "held"
    review = (conv_dir / "review" / "review.html").read_text(encoding="utf-8")
    assert QUESTION_HEAD in review
    assert "visual/letter.visual.html" in review


def test_unknown_type_ingest_applies_to_the_parallel_path_too(tmp_path, monkeypatch):
    pipe = _Pipeline(monkeypatch, allowed=False)
    pdf = build_letter(tmp_path / "in")
    (res,) = at.ingest([pdf], tmp_path / "out", parallel=True, workers=2)
    assert res["status"] == "NEEDS_DOCUMENT_TYPE"
    assert not pipe.shard_calls


def test_recognised_type_without_a_profile_holds_structured_extraction_and_keeps_the_visual_html(
        tmp_path, monkeypatch):
    pipe = _Pipeline(monkeypatch, allowed=False)
    pdf = build_form(tmp_path / "in")
    (res,) = at.ingest([pdf], tmp_path / "out")
    assert res["status"] == "STRUCTURED_EXTRACTION_HELD"
    assert res["document_type"]["type"] == "form"
    conv_dir = _conv_dir(tmp_path, pdf)
    visual = (conv_dir / "visual" / "form.visual.html").read_text(encoding="utf-8")
    assert 'data-document-type="form"' in visual
    assert 'data-detection-status="accepted"' in visual
    assert visual.count('class="pdf-page"') == 1
    manifest = _read_manifest(tmp_path, pdf)
    assert manifest["document_type"]["type"] == "form"
    assert manifest["structured_extraction"] == "held"
    review = (conv_dir / "review" / "review.html").read_text(encoding="utf-8")
    assert 'data-document-type="form"' in review
    assert "structured extraction is held" in review
    assert not (pipe.convert_calls or pipe.view_calls)
    assert not (conv_dir / "verified").exists()


@pytest.mark.parametrize("answer", ["slide_deck", "financial_statement", "other"])
def test_human_document_type_without_a_profile_holds_and_records_the_reviewer(tmp_path, monkeypatch, answer):
    _Pipeline(monkeypatch, allowed=False)
    pdf = build_letter(tmp_path / "in")
    (res,) = at.ingest([pdf], tmp_path / "out", document_type=answer, reviewer="A. Reviewer")
    assert res["status"] == "STRUCTURED_EXTRACTION_HELD"
    doc_type = _read_manifest(tmp_path, pdf)["document_type"]
    assert (doc_type["type"], doc_type["status"], doc_type["reviewer"]) == (answer, "human_set", "A. Reviewer")
    visual = (_conv_dir(tmp_path, pdf) / "visual" / "letter.visual.html").read_text(encoding="utf-8")
    assert f'data-document-type="{answer}"' in visual
    assert 'data-detection-status="human_set"' in visual


def test_profile_flag_is_a_human_answer_that_runs_that_profile_on_an_undetectable_file(tmp_path, monkeypatch):
    pipe = _Pipeline(monkeypatch)
    pdf = build_letter(tmp_path / "in")   # detection alone would abstain on this file
    at.ingest([pdf], tmp_path / "out", profile="technical_manual")
    (call,) = pipe.view_calls
    assert call["profile"] == "technical_manual"
    (conv,) = pipe.convert_calls
    assert conv["document_type"]["status"] == "human_set"
    assert conv["document_type"]["type"] == "technical_manual"


def test_accepted_academic_runs_the_academic_profile_explicitly(tmp_path, monkeypatch):
    pipe = _Pipeline(monkeypatch)
    at.ingest([SAMPLE_PAPER], tmp_path / "out")
    (call,) = pipe.view_calls
    assert call["profile"] == "academic"
    (conv,) = pipe.convert_calls
    assert conv["document_type"]["type"] == "academic_paper"
    assert conv["document_type"]["status"] == "accepted"


def test_accepted_manual_runs_the_technical_manual_profile(tmp_path, monkeypatch, manual_pdf):
    pipe = _Pipeline(monkeypatch)
    at.ingest([manual_pdf], tmp_path / "out")
    (call,) = pipe.view_calls
    assert call["profile"] == "technical_manual"


def test_parallel_path_receives_profile_and_document_type(tmp_path, monkeypatch, manual_pdf):
    pipe = _Pipeline(monkeypatch)
    at.ingest([manual_pdf], tmp_path / "out", parallel=True, workers=2)
    (call,) = pipe.shard_calls
    assert call["profile"] == "technical_manual"
    assert call["document_type"]["type"] == "technical_manual"
    assert call["workers"] == 2


def test_ingest_stops_on_a_document_type_answer_without_a_reviewer(tmp_path, monkeypatch):
    pipe = _Pipeline(monkeypatch, allowed=False)
    pdf = build_letter(tmp_path / "in")
    (res,) = at.ingest([pdf], tmp_path / "out", document_type="form")
    assert res["status"] == "FAILED"
    assert "reviewer" in res["error"]
    assert not pipe.convert_calls


def test_detection_failure_stops_ingest_and_does_not_choose_a_profile(tmp_path, monkeypatch):
    pipe = _Pipeline(monkeypatch, allowed=False)
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    (res,) = at.ingest([bad], tmp_path / "out")
    assert res["status"] == "FAILED"
    assert "document type detection failed" in res["error"]
    assert not (pipe.convert_calls or pipe.view_calls)


# ------------------------------------------------------------ rebuild

def test_rebuild_uses_the_recorded_profile_and_refuses_held_types(tmp_path, dt):
    conv_dir = tmp_path / "conv"
    conv_dir.mkdir()

    def write(record):
        (conv_dir / "manifest.json").write_text(json.dumps({"document_type": record}), encoding="utf-8")

    write({"type": "technical_manual", "status": "accepted", "profile": "technical_manual"})
    assert at.resolve_rebuild_profile(conv_dir, None) == "technical_manual"
    assert at.resolve_rebuild_profile(conv_dir, "academic") == "academic"
    write({"type": "form", "status": "accepted", "profile": None})
    with pytest.raises(dt.DocumentTypeError, match="held"):
        at.resolve_rebuild_profile(conv_dir, None)
    write({"type": None, "status": "abstained", "profile": None})
    with pytest.raises(dt.DocumentTypeError, match="document type"):
        at.resolve_rebuild_profile(conv_dir, None)


# ------------------------------------------------------------ visual html / review / manifest (real converter)

def test_visual_html_marks_the_document_type_on_body_and_keeps_every_page(tmp_path, dt, manual_pdf):
    from scripts.verified_pdf import visual_html as vh
    rec = dt.detect_document_type(manual_pdf)
    vh.write_visual_html(manual_pdf, tmp_path, 2.0, document_type=rec)
    html = (tmp_path / "visual" / "manual.visual.html").read_text(encoding="utf-8")
    body = re.search(r"<body[^>]*>", html).group(0)
    assert 'data-document-type="technical_manual"' in body
    assert 'data-detection-status="accepted"' in body
    assert html.count('class="pdf-page"') == 3
    assert 'data-page-class="born_digital"' in html


@pytest.mark.skipif(not DOCLING, reason="needs the optional Docling converter")
def test_type_is_written_to_manifest_review_and_visual_html_after_real_conversion(tmp_path):
    (res,) = at.ingest([SAMPLE_PAPER], tmp_path / "out")
    assert res["status"] != "FAILED", res
    conv_dir = tmp_path / "out" / "sample_paper"
    manifest = json.loads((conv_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["document_type"]["type"] == "academic_paper"
    assert manifest["document_type"]["status"] == "accepted"
    assert manifest["document_type"]["profile"] == "academic"
    review = (conv_dir / "review" / "review.html").read_text(encoding="utf-8")
    assert 'data-document-type="academic_paper"' in review
    visual = (conv_dir / "visual" / "sample_paper.visual.html").read_text(encoding="utf-8")
    assert 'data-document-type="academic_paper"' in visual


# ------------------------------------------------------------ Windows-safe output

def test_hrefs_and_manifest_paths_use_posix_slashes(tmp_path, monkeypatch):
    _Pipeline(monkeypatch, allowed=False)
    pdf = build_form(tmp_path / "in")
    at.ingest([pdf], tmp_path / "out")
    conv_dir = _conv_dir(tmp_path, pdf)
    for html_file in (conv_dir / "review" / "review.html", conv_dir / "visual" / "form.visual.html"):
        text = html_file.read_text(encoding="utf-8")
        for href in re.findall(r'(?:href|src)="([^"]*)"', text):
            assert "\\" not in href, href
    manifest_text = (conv_dir / "manifest.json").read_text(encoding="utf-8")
    assert "\\\\" not in manifest_text


# ------------------------------------------------------------ repeating folios (approved signal)

def test_repeating_header_in_folio_bands_is_accepted_as_technical_manual(dt, tmp_path):
    rec = dt.detect_document_type(build_repeating_header(tmp_path))
    assert rec["status"] == "accepted"
    assert rec["type"] == "technical_manual"
    assert rec["profile"] == "technical_manual"
    assert rec["signals"]["manual_identifiers"] == []
    hits = rec["signals"]["running_folios"]
    assert {h["band"] for h in hits} == {"header"}
    assert {h["text"] for h in hits} == {"OPERATOR'S MANUAL"}
    assert [h["page"] for h in hits] == [1, 2]


def test_repeating_footer_in_folio_bands_is_accepted_as_technical_manual(dt, tmp_path):
    rec = dt.detect_document_type(build_repeating_footer(tmp_path))
    assert rec["status"] == "accepted"
    assert rec["type"] == "technical_manual"
    assert rec["signals"]["manual_identifiers"] == []
    hits = rec["signals"]["running_folios"]
    assert {h["band"] for h in hits} == {"footer"}
    assert {h["text"] for h in hits} == {"Change 1"}
    assert [h["page"] for h in hits] == [1, 2]


def test_one_page_header_is_not_a_repeating_folio(dt, tmp_path):
    rec = dt.detect_document_type(build_one_page_header(tmp_path))
    assert rec["signals"]["running_folios"] == []
    assert rec["status"] == "abstained"
    assert rec["type"] is None


def test_changing_page_number_footers_are_not_a_repeating_folio(dt, tmp_path):
    rec = dt.detect_document_type(build_page_number_footers_with_abstract(tmp_path))
    assert rec["signals"]["running_folios"] == []
    assert rec["status"] == "accepted"
    assert rec["type"] == "academic_paper"


def test_folio_pages_without_an_identifier_are_accepted_as_technical_manual(dt, tmp_path):
    """Stand-in for a manual's last leaves that have a running header but no TM/TO id.

    The real TM-9 801-802 extract is not used here (license of that file is not settled).
    That extract also has no text in the folio bands, so this fixture supplies the header
    the extract is missing.
    """
    rec = dt.detect_document_type(build_folio_pages_without_identifier(tmp_path))
    assert rec["status"] == "accepted"
    assert rec["type"] == "technical_manual"
    assert rec["signals"]["manual_identifiers"] == []
    assert {h["text"] for h in rec["signals"]["running_folios"]} == {"OPERATOR'S MANUAL"}


# ------------------------------------------------------------ declarative templates

def _write_templates(dir: Path, templates: list) -> Path:
    """Write a templates directory (index.json + one file per type) and return it."""
    dir = Path(dir)
    dir.mkdir(parents=True, exist_ok=True)
    names = [t["type"] for t in templates]
    (dir / "index.json").write_text(json.dumps(names), encoding="utf-8")
    for tmpl in templates:
        (dir / f"{tmpl['type']}.json").write_text(json.dumps(tmpl, indent=2), encoding="utf-8")
    return dir


def _stock_templates():
    return [
        {"type": "academic_paper", "label": "Academic paper", "profile": "academic",
         "auto_accept": True, "required_signals": ["scholarly_heading"], "required_match": "all",
         "conflicting_signals": ["manual_identifier", "running_folio", "form_field"]},
        {"type": "technical_manual", "label": "Technical or military manual", "profile": "technical_manual",
         "auto_accept": True, "required_signals": ["manual_identifier", "running_folio"],
         "required_match": "any",
         "conflicting_signals": ["scholarly_heading", "form_field"]},
        {"type": "form", "label": "Form", "profile": None, "auto_accept": True,
         "required_signals": ["form_field"], "required_match": "all",
         "conflicting_signals": ["scholarly_heading", "manual_identifier", "running_folio"]},
        {"type": "slide_deck", "label": "Slide deck", "profile": None, "auto_accept": False,
         "required_signals": [], "required_match": "any", "conflicting_signals": []},
        {"type": "financial_statement", "label": "Financial statement", "profile": None,
         "auto_accept": False, "required_signals": [], "required_match": "any",
         "conflicting_signals": []},
        {"type": "other", "label": "Other", "profile": None, "auto_accept": False,
         "required_signals": [], "required_match": "any", "conflicting_signals": []},
    ]


def test_templates_are_loaded_from_a_pathlib_directory(dt):
    templates = dt.load_templates()
    names = [t["type"] for t in templates]
    assert names == list(dt.DOCUMENT_TYPES)
    assert dt.TEMPLATES_DIR == Path(dt.TEMPLATES_DIR)
    assert (dt.TEMPLATES_DIR / "index.json").is_file()
    for tmpl in templates:
        path = dt.TEMPLATES_DIR / f"{tmpl['type']}.json"
        assert path.is_file(), path
        assert "required_signals" in tmpl and "conflicting_signals" in tmpl
        assert "required_match" in tmpl and "auto_accept" in tmpl
        assert chr(92) not in path.as_posix()


def test_new_type_is_added_by_adding_a_template(dt, tmp_path):
    templates = [{
        "type": "parts_list", "label": "Parts list", "profile": None, "auto_accept": True,
        "required_signals": ["running_folio"], "required_match": "all",
        "conflicting_signals": [],
    }]
    tdir = _write_templates(tmp_path / "templates", templates)
    loaded = dt.load_templates(tdir)
    assert [t["type"] for t in loaded] == ["parts_list"]
    rec = dt.detect_document_type(build_repeating_header(tmp_path / "pdf"), templates_dir=tdir)
    assert rec["status"] == "accepted"
    assert rec["type"] == "parts_list"
    assert rec["profile"] is None


def test_detection_uses_the_loaded_templates_not_a_hardcoded_list(dt, tmp_path):
    """If academic_paper is not auto-accepted in the loaded templates, the scholarly fixture abstains."""
    templates = _stock_templates()
    for tmpl in templates:
        if tmpl["type"] == "academic_paper":
            tmpl["auto_accept"] = False
    tdir = _write_templates(tmp_path / "templates", templates)
    rec = dt.detect_document_type(SAMPLE_PAPER, templates_dir=tdir)
    assert rec["status"] == "abstained"
    assert rec["type"] is None


def test_missing_templates_directory_fails_closed(dt, tmp_path):
    missing = tmp_path / "no_such_templates"
    with pytest.raises(dt.DocumentTypeError, match="template"):
        dt.load_templates(missing)
    with pytest.raises(dt.DocumentTypeError, match="template"):
        dt.detect_document_type(SAMPLE_PAPER, templates_dir=missing)


def test_empty_templates_index_fails_closed(dt, tmp_path):
    tdir = tmp_path / "empty"
    tdir.mkdir()
    (tdir / "index.json").write_text("[]", encoding="utf-8")
    with pytest.raises(dt.DocumentTypeError, match="template"):
        dt.load_templates(tdir)
    with pytest.raises(dt.DocumentTypeError, match="template"):
        dt.detect_document_type(SAMPLE_PAPER, templates_dir=tdir)


def test_unknown_signal_name_in_a_template_fails_closed(dt, tmp_path):
    templates = [{
        "type": "academic_paper", "label": "Academic paper", "profile": "academic",
        "auto_accept": True, "required_signals": ["made_up_signal"], "required_match": "all",
        "conflicting_signals": [],
    }]
    tdir = _write_templates(tmp_path / "templates", templates)
    with pytest.raises(dt.DocumentTypeError, match="signal"):
        dt.load_templates(tdir)
