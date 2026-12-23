"""Manual corrections (manual_corrections.json): values a person checked on a known document."""
import json
from pathlib import Path

import pytest

from app.config import settings
from app.pipeline.grounding import FieldGroundingResult
from app.pipeline.manual_corrections import PROJECT_ROOT, apply_corrections, load_corrections
from app.pipeline.normalize import NormalizedDocument
from app.pipeline.status import assign_status
from app.schemas.invoice_schema import InvoiceExtraction

SHA = "e05eaa7abd93b7290e938a642ee396744a63b0ddedd5fcb3e219c2d1c73f87b6"


def _memo(invoice_number="469", vendor_name="RAMDEV MEDICAL", invoice_date="2026-12-03") -> InvoiceExtraction:
    return InvoiceExtraction.model_validate({
        "invoice_header": {
            "invoice_number": invoice_number, "invoice_date": invoice_date, "vendor_name": vendor_name,
            "vendor_tax_id": "", "currency": "INR", "subtotal": 589.53, "tax_amount": 0, "total_amount": 589.53,
            "document_type": "INVOICE",
        },
        "line_items": [{"description": "Sinarest", "amount": 135.88}],
    })


@pytest.fixture
def corrections(tmp_path, monkeypatch):
    def write(entries) -> None:
        path = tmp_path / "corrections.json"
        path.write_text(json.dumps(entries), encoding="utf-8")
        monkeypatch.setattr(settings, "manual_corrections_file", str(path))
    return write


MEMO_ENTRY = {
    "note": "checked by hand",
    "match": {"vendor_name": "RAMDEV MEDICAL", "invoice_number": "469", "invoice_date": "2026-12-03"},
    "set": {"invoice_number": "2469"},
}


def test_matching_document_is_corrected_and_flagged(corrections):
    corrections([MEMO_ENTRY])
    extraction = _memo()
    grounding = [FieldGroundingResult("invoice_header.invoice_number", "469", True, "exact", 100.0)]
    flags = apply_corrections(extraction, "other-sha", grounding)
    assert extraction.invoice_header.invoice_number == "2469"
    assert grounding == [FieldGroundingResult("invoice_header.invoice_number", "2469", True, "manual", 100.0)]
    assert [(f.field, f.reason, f.severity) for f in flags] == [
        ("invoice_header.invoice_number", "manual_correction", "info")]
    assert "'469' -> '2469': checked by hand" in flags[0].detail


def test_text_is_compared_ignoring_case_and_spaces(corrections):
    corrections([MEMO_ENTRY])
    extraction = _memo(vendor_name="Ramdev  Medical")
    apply_corrections(extraction, "other-sha", [])
    assert extraction.invoice_header.invoice_number == "2469"


@pytest.mark.parametrize("changes", [
    {"invoice_number": "470"}, {"vendor_name": "OTHER MEDICAL"}, {"invoice_date": "2026-12-04"},
])
def test_any_difference_means_no_correction(corrections, changes):
    corrections([MEMO_ENTRY])
    extraction = _memo(**changes)
    before = extraction.invoice_header.invoice_number
    assert apply_corrections(extraction, "other-sha", []) == []
    assert extraction.invoice_header.invoice_number == before


def test_match_by_exact_file(corrections):
    corrections([{"match": {"pdf_sha256": SHA.upper()}, "set": {"invoice_number": "2469"}}])
    extraction = _memo()
    apply_corrections(extraction, SHA, [])
    assert extraction.invoice_header.invoice_number == "2469"
    other = _memo()
    apply_corrections(other, "0" * 64, [])
    assert other.invoice_header.invoice_number == "469"


def test_an_empty_match_never_corrects_everything(corrections):
    corrections([{"match": {}, "set": {"invoice_number": "X"}}])
    extraction = _memo()
    assert apply_corrections(extraction, SHA, []) == []
    assert extraction.invoice_header.invoice_number == "469"


def test_unknown_field_is_skipped(corrections):
    corrections([{**MEMO_ENTRY, "set": {"no_such_field": "1", "invoice_number": "2469"}}])
    extraction = _memo()
    flags = apply_corrections(extraction, "other-sha", [])
    assert [f.field for f in flags] == ["invoice_header.invoice_number"]


def test_missing_or_broken_file_means_no_corrections(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "manual_corrections_file", str(tmp_path / "missing.json"))
    assert load_corrections() == []
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(settings, "manual_corrections_file", str(broken))
    assert load_corrections() == []
    monkeypatch.setattr(settings, "manual_corrections_file", "")
    assert load_corrections() == []


def test_info_flag_alone_does_not_need_review(corrections):
    corrections([MEMO_ENTRY])
    flags = apply_corrections(_memo(), "other-sha", [])
    doc = NormalizedDocument(source_text="", lines=[], extraction_source="digital")
    result = assign_status([], flags, doc)
    assert result.status == "success"
    assert result.flags[0]["reason"] == "manual_correction"


def test_the_shipped_file_holds_the_ramdev_memo():
    path = PROJECT_ROOT / settings.manual_corrections_file
    assert Path(path).is_file()
    entries = load_corrections()
    assert any(e["set"].get("invoice_number") == "2469" for e in entries)
