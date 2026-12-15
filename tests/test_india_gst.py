"""India GST / e-invoice fields. All invoices, GSTINs and IRNs here are made up."""
import base64
import json
from datetime import datetime, timezone
from pathlib import Path

import jsonschema
import pytest

from app.email_ingest.references import has_po_label
from app.pipeline import qr as qr_module
from app.pipeline.business_rules import run_business_rules
from app.pipeline.doc_classify import _is_title_line
from app.pipeline.grounding import ground_extraction
from app.pipeline.india import (
    correct_extraction,
    gst_payable_by_note,
    gstin_blocks,
    is_india_document,
    normalize_hsn,
    resolve_state,
)
from app.pipeline.llm_structurer import SYSTEM_INSTRUCTIONS, build_prompt
from app.pipeline.normalize import NormalizedDocument
from app.pipeline.qr import EInvoiceQr, parse_einvoice_payload, read_einvoice_qr
from app.pipeline.status import assign_status
from app.pipeline.text_extract import ExtractedLine
from app.pipeline.to_response import build_result
from app.schemas.invoice_schema import InvoiceExtraction
from app.schemas.ollama_json_schema import INDIA_FIELDS, get_invoice_json_schema

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "contract" / "ZFTVIA_OCR_API_SCHEMA_V1.json")
                    .read_text(encoding="utf-8"))
VENDOR, BUYER = "27ABCDE1234F1Z5", "27PQRSX6789K1Z2"
IRN = "0123456789abcdef" * 4
TEXT = f"""TAX INVOICE  Acme Polymers Ltd  Invoice No INV-77  Date 18/09/2026
GSTIN: {VENDOR}   Bill To: LT Foods Ltd   GSTIN: {BUYER}   Place of Supply: Maharashtra (27)
IRN: {IRN}  Ack No 112610000000001  Ack Date 18/09/2026
HSN: 3901 20 00
1  HDPE granules   10 MT   1050.00   10500.00
Cash discount 500.00
Taxable value 10,000.00   Central Tax 9% 900.00   State Tax 9% 900.00
Round off (-) 0.40   Total 11,799.60
"""


def _llm(**header) -> dict:
    return {
        "invoice_header": {
            "invoice_number": "INV-77", "invoice_date": "2026-09-18", "due_date": "2026-09-18",
            "company_code": "LT Foods Ltd", "vendor_name": "Acme Polymers Ltd", "vendor_tax_id": VENDOR,
            "customer_name": "LT Foods Ltd", "currency": "INR", "subtotal": 10000.0, "tax_amount": 1800.0,
            "tax_percent": 18, "total_amount": 11799.60, "document_type": "INVOICE",
            "vendor_gstin": VENDOR, "buyer_gstin": BUYER, "place_of_supply": "Maharashtra (27)",
            "cgst_amount": 900.0, "sgst_amount": 900.0, "round_off": -0.40, "irn": IRN,
            "ack_no": 112610000000001, "ack_date": "2026-09-18", **header,
        },
        "line_items": [{"line_no": "1", "description": "HDPE granules", "quantity": 10, "unit": "MT", "unit_price": 1050.0,
                        "amount": 10500.0, "tax_percent": 18, "hsn_code": "3901 20 00"}],
        "tax_details": [{"tax_type": "CGST", "tax_rate": 9, "tax_amount": 900.0, "taxable_amount": 10000.0},
                        {"tax_type": "State Tax", "tax_rate": 9, "tax_amount": 900.0, "taxable_amount": 10000.0}],
    }


def _run(llm: dict, text: str = TEXT, qr: EInvoiceQr | None = None, blocks=None) -> dict:
    extraction = InvoiceExtraction.model_validate(llm)
    correct_extraction(extraction, text)
    grounding = ground_extraction(extraction, text)
    violations = run_business_rules(extraction, qr, blocks)
    status = assign_status(grounding, violations, NormalizedDocument(text, [], "digital"))
    data = build_result("job", {
        "extraction": extraction, "status": status.status, "flags": status.flags, "grounding_results": grounding,
        "page_count": 1, "model_name": "t", "prompt_version": "t", "extraction_source": "digital", "source_text": text,
        "einvoice_qr": qr, "processing_time_ms": 1, "completed_at": datetime.now(timezone.utc),
    }, "x.pdf", None).model_dump(mode="json")
    jsonschema.Draft202012Validator(SCHEMA).validate(data)
    return data


def _flags(data: dict) -> dict[str, str]:
    return {f["reason"]: f["field"] for f in data["metadata"]["flags"] if f["severity"] != "info"}


def _qr(**changes) -> EInvoiceQr:
    data = {"SellerGstin": VENDOR, "BuyerGstin": BUYER, "DocNo": "INV-77", "DocTyp": "INV", "DocDt": "18/09/2026",
            "TotInvVal": 11799.60, "ItemCnt": 1, "MainHsnCode": "39012000", "Irn": IRN, **changes}
    body = base64.urlsafe_b64encode(json.dumps({"iss": "NIC", "data": json.dumps(data)}).encode()).decode().rstrip("=")
    return parse_einvoice_payload(f"eyJhbGciOiJSUzI1NiJ9.{body}.c2ln")


# --- response ---

def test_intra_state_invoice():
    data = _run(_llm())
    h, line = data["invoice_header"], data["line_items"][0]
    assert (h["gst_type"], h["vendor_state_code"], h["buyer_state_code"]) == ("INTRA", "27", "27")
    assert (h["place_of_supply"], h["place_of_supply_name"]) == ("27", "Maharashtra")
    assert (h["round_off"], h["ack_no"], h["irn"], h["einvoice_applicable"]) == (-0.4, "112610000000001", IRN, True)
    assert (line["hsn_code"], line["gst_rate"], line["cgst_rate"], line["sgst_amount"]) == ("39012000", 18, 9, 900)
    assert line["amount"] == 10000          # taxable value: the printed cash discount is taken off
    assert [t["tax_type"] for t in data["tax_details"]] == ["CGST", "SGST"]
    assert {t["hsn_code"] for t in data["tax_details"]} == {"39012000"}
    assert {"field_name": "IRN", "field_value": IRN} in data["additional_fields"]
    assert {"field_name": "HSN/SAC", "field_value": "39012000"} in data["additional_fields"]
    # 18% and 1800.00 are not printed, only 9% + 9% and 900.00 + 900.00
    assert data["status"] == "success" and data["confidence"]["tax_amount"] == 1.0


def test_wrong_tax_sum_is_still_flagged():
    data = _run(_llm(tax_amount=1850.0, total_amount=11849.60))
    assert "ungrounded" in _flags(data)


def test_inter_state_invoice_fills_header_from_tax_details():
    llm = _llm(cgst_amount=None, sgst_amount=None)
    llm["tax_details"] = [{"tax_type": "Integrated Tax", "tax_rate": 18, "tax_amount": 1800.0, "taxable_amount": 10000.0}]
    h = _run(llm, TEXT.replace("Central Tax 9% 900.00   State Tax 9% 900.00", "IGST 18% 1800.00"))["invoice_header"]
    assert (h["gst_type"], h["igst_amount"], h["cgst_amount"]) == ("INTER", 1800, None)


def test_tcs_and_round_off_are_part_of_the_total():
    text = TEXT.replace("Round off (-) 0.40   Total 11,799.60", "TCS 600.00  Round off (-) 0.40   Total 12,399.60")
    assert "arithmetic_mismatch" not in _flags(_run(_llm(tcs_amount=600.0, total_amount=12399.60), text))
    assert "arithmetic_mismatch" in _flags(_run(_llm(total_amount=12399.60), text))


def test_reverse_charge_freight_bill():
    text = f"TAX INVOICE No 944 18/09/2026 Acme Transport GSTIN {VENDOR} LT Foods Ltd {BUYER} SAC 996511 Freight 30000"
    llm = _llm(invoice_number="944", vendor_name="Acme Transport", subtotal=30000, tax_amount=0, tax_percent=0, total_amount=30000,
               place_of_supply="Maharashtra", reverse_charge="Yes", cgst_amount=None, sgst_amount=None, round_off=None,
               irn=None, ack_no=None, ack_date=None)
    llm["line_items"] = [{"description": "Freight", "amount": 30000, "hsn_code": 996511}]
    llm["tax_details"] = [{"tax_type": "REVERSE_CHARGE", "tax_rate": 0, "tax_amount": 0}]
    data = _run(llm, text)
    h = data["invoice_header"]
    assert (h["reverse_charge"], h["gst_type"], h["einvoice_applicable"]) == (True, None, None)
    assert h["place_of_supply"] is None     # the text has no "place of supply": it was guessed
    assert data["line_items"][0]["hsn_code"] == "996511" and _flags(data) == {}


def test_several_lines_are_not_given_the_invoice_gst():
    llm = _llm()
    llm["line_items"] = [{"description": "A", "amount": 4000, "hsn_code": "1"}, {"description": "B", "amount": 6000, "hsn_code": "2"}]
    data = _run(llm)
    assert all(line["cgst_amount"] is None and line["gst_rate"] is None for line in data["line_items"])
    assert all(t["hsn_code"] is None for t in data["tax_details"])


def test_price_in_unit_column_and_copied_ship_to():
    llm = _llm(ship_to_gstin=VENDOR)
    llm["line_items"][0].update(quantity=100, unit="100", unit_price=None, amount=10000)
    data = _run(llm)
    assert (data["line_items"][0]["unit_price"], data["line_items"][0]["unit"]) == (100, None)
    assert data["invoice_header"]["ship_to_gstin"] is None


# --- e-invoice QR ---

def test_matching_qr_corrects_a_misread_irn():
    data = _run(_llm(irn=IRN[:30] + IRN[34:]), qr=_qr())
    assert data["invoice_header"]["irn"] == IRN and data["invoice_header"]["qr_payload"].startswith("eyJ")
    assert not {"einvoice_qr_mismatch", "irn_format"} & _flags(data).keys()


@pytest.mark.parametrize("changes, text", [
    ({"DocNo": "2024276"}, "invoice_number"), ({"DocDt": "09/01/2025"}, "invoice_date"), ({"TotInvVal": 99.0}, "total_amount"),
    ({"SellerGstin": "09ABCDE1234F1Z5"}, "vendor_gstin"), ({"BuyerGstin": "06PQRSX6789K1Z2"}, "buyer_gstin"),
    ({"Irn": "fedcba9876543210" * 4}, "irn"),
])
def test_qr_of_another_invoice_is_critical(changes, text):
    data = _run(_llm(), qr=_qr(**changes))
    flag = next(f for f in data["metadata"]["flags"] if f["reason"] == "einvoice_qr_mismatch")
    assert flag["severity"] == "critical" and text in flag["detail"] and data["status"] == "needs_review"


@pytest.mark.parametrize("text", ["282171590256/27ABCDE1234F1Z5/30/03/2026", "upi://pay?pa=x@y", "a.b.c", ""])
def test_other_qr_codes_are_ignored(text):
    assert parse_einvoice_payload(text) is None


def test_unreadable_qr_never_fails_the_invoice(monkeypatch):
    def broken(*args, **kwargs):
        raise AttributeError("module 'cv2' has no attribute 'wechat_qrcode_WeChatQRCode'")
    monkeypatch.setattr(qr_module, "render_page_image", lambda *a, **k: b"")
    monkeypatch.setattr(qr_module, "_decode_page", broken)
    assert read_einvoice_qr(b"", [0]) is None


# --- whose GSTIN is whose: supplier and buyer printed side by side ---

def _line(text, x0, y0, x1):
    return ExtractedLine(0, text, (x0, y0, x1, y0 + 10))


SIDE_BY_SIDE = [
    _line("Acme Polymers Ltd", 10, 0, 120), _line("LT Foods Ltd", 300, 0, 400),
    _line(f"GST No: {BUYER}", 300, 20, 440), _line(f"GST No: {VENDOR}", 10, 40, 150),
]


def test_gstin_blocks_follow_the_column():
    assert gstin_blocks(SIDE_BY_SIDE) == [
        (BUYER, ["LT Foods Ltd", f"GST No: {BUYER}"]), (VENDOR, ["Acme Polymers Ltd", f"GST No: {VENDOR}"])]


def test_swapped_gstins_are_critical():
    blocks = gstin_blocks(SIDE_BY_SIDE)
    assert "gstin_party_mismatch" not in _flags(_run(_llm(), blocks=blocks))
    data = _run(_llm(vendor_gstin=BUYER, vendor_tax_id=BUYER, buyer_gstin=VENDOR), blocks=blocks)
    assert _flags(data)["gstin_party_mismatch"] == "invoice_header.vendor_tax_id"
    assert data["confidence"]["vendor_tax_id"] == 0.5


def test_gst_payable_note_in_a_narrow_cell():
    words = ["GST", "Payabl", "e by", "Consig", "nor"]
    assert gst_payable_by_note([_line(w, 100, 20 * i, 130) for i, w in enumerate(words)]) == "GSTPayablebyConsignor"
    assert gst_payable_by_note([_line("GST No: 27", 0, 0, 50)]) is None


# --- helpers ---

@pytest.mark.parametrize("text, expected", [
    ("MH", ("27", "Maharashtra")), ("27", ("27", "Maharashtra")), ("Maharashtra (27)", ("27", "Maharashtra")),
    ("09-Uttar Pradesh", ("09", "Uttar Pradesh")), ("7", ("07", "Delhi")), ("ANDHRA PRADESH", ("37", "Andhra Pradesh")),
    ("Tamilnadu", ("33", "Tamil Nadu")), ("Patna", (None, None)), ("", (None, None)), (None, (None, None)),
])
def test_resolve_state(text, expected):
    assert resolve_state(text) == expected


def test_normalize_hsn():
    assert [normalize_hsn(v) for v in ("3901 20 00", "3901.20.00", "SAC 9965", None)] == ["39012000", "39012000", "SAC 9965", None]


UK_TEXT = "TAX INVOICE Acme Ltd VAT GB123456789 HSN code 39012000 GST free Total 10.00"


def test_uk_invoice_keeps_its_prompt_schema_and_nulls():
    assert not is_india_document(UK_TEXT) and is_india_document(TEXT)
    assert build_prompt(UK_TEXT) == f"{SYSTEM_INSTRUCTIONS}\n\n--- INVOICE TEXT START ---\n{UK_TEXT}\n--- INVOICE TEXT END ---\n"
    assert "INDIAN GST" in build_prompt(TEXT)
    for model, fields in INDIA_FIELDS.items():
        assert not set(fields) & set(get_invoice_json_schema()["$defs"][model]["properties"])
        assert set(fields) <= set(get_invoice_json_schema(india=True)["$defs"][model]["properties"])


@pytest.mark.parametrize("text, expected", [
    ("PO No: 4500113266", True), ("P.O. 4500", True), ("Customer PO\n4500", True), ("PO   Date", True), ("Purchase Order", True),
    ("P.O.DAHEJ, TALUKA VAGRA", False), ("P.O. Dahej", False), ("P.O Box: 261118", False), ("PO BOX 4833, SLOUGH", False),
])
def test_po_label_is_not_a_post_office(text, expected):
    assert has_po_label(text) is expected


@pytest.mark.parametrize("line, expected", [
    ("Tax Invoice No:", True), ("Tax Invoice/Bill of Supply/Cash Memo", True), ("BILL OF SUPPLY", True),
    ("Tax Invoice - 27183012177290", False), ("Invoice No: 1", False),     # e-way bill / packing list
])
def test_indian_invoice_titles(line, expected):
    assert _is_title_line(line) is expected
