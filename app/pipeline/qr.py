"""The signed QR code of an Indian e-invoice.

Its payload is a JWT issued by the government's Invoice Registration Portal, holding the
invoice number, date, total, both GSTINs and the IRN - more reliable than OCR of the same
values, so it is also used to cross-check the printed invoice (business_rules.py).
The JWT's signature is NOT verified: a matching QR is not proof that the invoice is genuine.
"""
import base64
import json
from dataclasses import dataclass
from datetime import datetime

from rapidfuzz import fuzz

from app.logging_conf import get_logger
from app.pipeline.india import compact, normalize_gstin, normalize_irn
from app.pipeline.text_extract import render_page_image

logger = get_logger(__name__)

_RENDER_DPI = 300           # the dense e-invoice QR of a scanned page is not readable at 200
_TOTAL_TOLERANCE = 1.0      # the registered total may be before / after rounding to the rupee
_IRN_SAME_RATIO = 80.0      # OCR misreads a few of the 64 characters; another IRN scores far lower


@dataclass
class EInvoiceQr:
    payload: str            # the QR text exactly as encoded (the signed JWT)
    data: dict              # SellerGstin, BuyerGstin, DocNo, DocDt, TotInvVal, MainHsnCode, Irn, ...

    @property
    def irn(self) -> str | None:
        return normalize_irn(str(self.data.get("Irn") or ""))


def parse_einvoice_payload(text: str) -> EInvoiceQr | None:
    """None for any other QR code (e-way bill, UPI payment link, website ...)."""
    parts = text.strip().split(".")
    if len(parts) != 3:
        return None
    try:
        body = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        data = body["data"]
        data = json.loads(data) if isinstance(data, str) else data
    except (ValueError, KeyError, TypeError):
        return None
    return EInvoiceQr(text.strip(), data) if isinstance(data, dict) and data.get("Irn") else None


def _decode_page(png: bytes) -> list[str]:
    # cv2 comes with PaddleOCR. WeChatQRCode is in its contrib build; the standard
    # QRCodeDetector does not read these dense codes.
    import cv2
    import numpy as np

    image = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_GRAYSCALE)
    texts, _ = cv2.wechat_qrcode_WeChatQRCode().detectAndDecode(image)
    return [t for t in texts if t]


def read_einvoice_qr(pdf_bytes: bytes, page_numbers: list[int], log=None) -> EInvoiceQr | None:
    """The first e-invoice QR on these pages. Never raises: without a readable QR the invoice
    is extracted as usual, only qr_payload stays null."""
    log = log or logger
    try:
        for page_number in page_numbers:
            for text in _decode_page(render_page_image(pdf_bytes, page_number, dpi=_RENDER_DPI)):
                qr = parse_einvoice_payload(text)
                if qr is not None:
                    log.info("einvoice_qr_read", page=page_number, payload_chars=len(qr.payload))
                    return qr
    except Exception as exc:  # noqa: BLE001 - e.g. an OpenCV build without the contrib modules
        log.warning("einvoice_qr_failed", error=f"{type(exc).__name__}: {exc}")
        return None
    log.info("einvoice_qr_not_found", pages=len(page_numbers))
    return None


def _parse_qr_date(value: object) -> datetime | None:
    try:
        return datetime.strptime(str(value).strip(), "%d/%m/%Y")
    except ValueError:
        return None


def qr_mismatches(header, qr: EInvoiceQr) -> list[str]:
    """What the QR says differently from the extracted header (InvoiceHeader), as readable
    texts. A value missing on either side is not a mismatch."""
    from app.pipeline.grounding import parse_date

    data, found = qr.data, []

    def differs(name: str, printed: object, in_qr: object) -> None:
        found.append(f"{name}: printed {printed}, QR {in_qr}")

    if header.invoice_number and data.get("DocNo"):
        if compact(header.invoice_number).upper().lstrip("0") != compact(str(data["DocNo"])).upper().lstrip("0"):
            differs("invoice_number", header.invoice_number, data["DocNo"])
    printed_date, qr_date = parse_date(header.invoice_date or ""), _parse_qr_date(data.get("DocDt"))
    if printed_date and qr_date and printed_date != qr_date:
        differs("invoice_date", printed_date.date(), qr_date.date())
    if header.total_amount and isinstance(data.get("TotInvVal"), (int, float)):
        if abs(abs(header.total_amount) - abs(data["TotInvVal"])) > _TOTAL_TOLERANCE:
            differs("total_amount", header.total_amount, data["TotInvVal"])
    for name, key in (("vendor_gstin", "SellerGstin"), ("buyer_gstin", "BuyerGstin")):
        printed, in_qr = normalize_gstin(getattr(header, name)), normalize_gstin(str(data.get(key) or ""))
        if printed and in_qr and in_qr != "URP" and printed != in_qr:     # URP = unregistered buyer
            differs(name, printed, in_qr)
    printed_irn = normalize_irn(header.irn)
    if printed_irn and qr.irn and fuzz.ratio(printed_irn, qr.irn) < _IRN_SAME_RATIO:
        differs("irn", printed_irn, qr.irn)
    return found
