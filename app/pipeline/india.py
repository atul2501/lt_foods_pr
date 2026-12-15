"""India GST: which documents are Indian, GST state codes, and the header / line values that
are worked out from other fields rather than read off the document.

Only documents is_india_document() recognises get the India prompt rules and the QR scan, so
UK / EU invoices go through exactly the same prompt and steps as before.
"""
import re

from rapidfuzz import fuzz

from app.email_ingest.references import has_po_label
from app.pipeline.text_extract import ExtractedLine
from app.schemas.invoice_schema import InvoiceExtraction

GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
IRN_RE = re.compile(r"^[0-9a-f]{64}$")

# A GSTIN, or a label only Indian GST documents print. Not "HSN" or "GST" alone: UK customs
# papers print HSN codes, and Australia / Singapore have a GST too.
_INDIA_TEXT_RE = re.compile(
    r"(?<![A-Z0-9])\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z](?![A-Z0-9])|\bGSTIN\b|\b[CSI]GST\b|\bUTGST\b")

# GST state code -> (name, other spellings / abbreviations).
_STATES: dict[str, tuple[str, ...]] = {
    "01": ("Jammu and Kashmir", "JK", "Jammu & Kashmir"), "02": ("Himachal Pradesh", "HP"),
    "03": ("Punjab", "PB"), "04": ("Chandigarh", "CH"), "05": ("Uttarakhand", "UK", "UA", "Uttaranchal"),
    "06": ("Haryana", "HR"), "07": ("Delhi", "DL", "New Delhi"), "08": ("Rajasthan", "RJ"),
    "09": ("Uttar Pradesh", "UP"), "10": ("Bihar", "BR"), "11": ("Sikkim", "SK"),
    "12": ("Arunachal Pradesh", "AR"), "13": ("Nagaland", "NL"), "14": ("Manipur", "MN"),
    "15": ("Mizoram", "MZ"), "16": ("Tripura", "TR"), "17": ("Meghalaya", "ML"), "18": ("Assam", "AS"),
    "19": ("West Bengal", "WB"), "20": ("Jharkhand", "JH"), "21": ("Odisha", "OD", "OR", "Orissa"),
    "22": ("Chhattisgarh", "CG", "CT", "Chattisgarh"), "23": ("Madhya Pradesh", "MP"), "24": ("Gujarat", "GJ"),
    "26": ("Dadra and Nagar Haveli and Daman and Diu", "DN", "DD", "DH", "Dadra and Nagar Haveli", "Daman and Diu"),
    "27": ("Maharashtra", "MH"), "29": ("Karnataka", "KA"), "30": ("Goa", "GA"), "31": ("Lakshadweep", "LD"),
    "32": ("Kerala", "KL"), "33": ("Tamil Nadu", "TN", "Tamilnadu"), "34": ("Puducherry", "PY", "Pondicherry"),
    "35": ("Andaman and Nicobar Islands", "AN", "Andaman & Nicobar"), "36": ("Telangana", "TS", "TG"),
    "37": ("Andhra Pradesh", "AP"), "38": ("Ladakh", "LA"), "97": ("Other Territory", "OT"),
}
# Codes that are still valid in a GSTIN but have no place-of-supply name of their own any more.
_LEGACY_STATE_CODES = {"25", "28", "99"}
_STATE_NAMES = sorted(
    ((alias.lower(), code) for code, names in _STATES.items() for alias in names if len(alias) > 2),
    key=lambda pair: -len(pair[0]))
_STATE_ABBREVIATIONS = {alias: code for code, names in _STATES.items() for alias in names if len(alias) == 2}

GST_KINDS = ("cgst", "sgst", "igst", "cess")

_GSTIN_IN_TEXT_RE = re.compile(r"(?<![A-Z0-9])\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z](?![A-Z0-9])")
_PLACE_OF_SUPPLY_RE = re.compile(r"place\s*of\s*supply", re.IGNORECASE)
# "GST payable by consignor", printed in a narrow cell as "GST / Payabl / e by / Consig / nor".
_GST_PAYABLE_BY_RE = re.compile(
    r"(?:gst|tax)(?:is|tobe)?(?:payable|paid)by(?:the)?(?:consignor|consignee|recipient|receiver|servicerec|buyer|customer)",
    re.IGNORECASE)
_BLOCK_LINES = 14           # an address block: name, address, phone, PAN ... down to the GSTIN
_SAME_PARTY_RATIO = 85.0


def is_india_document(text: str | None) -> bool:
    return bool(_INDIA_TEXT_RE.search(text or ""))


def _same_column(a: ExtractedLine, b: ExtractedLine) -> bool:
    """Do the two lines overlap horizontally by at least half of the narrower one?"""
    overlap = min(a.bbox[2], b.bbox[2]) - max(a.bbox[0], b.bbox[0])
    return overlap > 0 and overlap >= 0.5 * min(a.bbox[2] - a.bbox[0], b.bbox[2] - b.bbox[0])


def gstin_blocks(lines: list[ExtractedLine]) -> list[tuple[str, list[str]]]:
    """(GSTIN, the lines printed above it in the same column, top to bottom), the first two
    places each GSTIN is printed. Supplier and buyer usually stand side by side; in the
    row-by-row source_text their lines are mixed and it can't be seen whose GSTIN is whose."""
    blocks: list[tuple[str, list[str]]] = []
    for line in sorted(lines, key=lambda l: (l.page, l.bbox[1])):
        for match in _GSTIN_IN_TEXT_RE.finditer(line.text):
            if sum(gstin == match.group() for gstin, _ in blocks) >= 2:
                continue
            above = sorted((l for l in lines if l.page == line.page and l is not line
                            and l.bbox[1] < line.bbox[1] and _same_column(l, line)), key=lambda l: l.bbox[1])
            blocks.append((match.group(), [l.text for l in above[-_BLOCK_LINES:]] + [line.text]))
    return blocks


def gst_payable_by_note(lines: list[ExtractedLine]) -> str | None:
    """A "GST payable by <consignor>" note, also when a narrow cell breaks it over many lines."""
    for start in lines:
        if not re.search(r"\b(?:gst|tax)\b", start.text, re.IGNORECASE):
            continue
        below = sorted((l for l in lines if l.page == start.page and l.bbox[1] > start.bbox[1] and _same_column(l, start)),
                       key=lambda l: l.bbox[1])
        text = "".join([start.text] + [l.text for l in below[:8]])
        match = _GST_PAYABLE_BY_RE.search(compact(text))
        if match:
            return match.group()
    return None


def layout_hints(lines: list[ExtractedLine]) -> str:
    """What the row-by-row text loses, for the prompt of an Indian document."""
    hints = []
    blocks = gstin_blocks(lines)
    if blocks:
        hints.append("GSTIN OWNERS - each GSTIN with the text printed above it in the same column, top to bottom. "
                     "Decide from this whose GSTIN it is (the invoice text below mixes columns):")
        hints += [f"- {gstin}: " + " | ".join(text[:70] for text in block) for gstin, block in blocks]
    note = gst_payable_by_note(lines)
    if note:
        hints.append(f"NOTE PRINTED IN ONE NARROW COLUMN (spaces lost): {note}")
    return "\n".join(hints)


def _names_party(block: list[str], name: str | None) -> bool:
    key = compact(name).lower()
    return len(key) >= 4 and fuzz.partial_ratio(key, compact("".join(block)).lower()) >= _SAME_PARTY_RATIO


def swapped_gstins(header, blocks: list[tuple[str, list[str]]]) -> list[str]:
    """GSTINs given to the wrong party: vendor_gstin printed only under the customer's name, or
    buyer_gstin only under the vendor's."""
    found = []
    for field, own, other in (("vendor_gstin", header.vendor_name, header.customer_name),
                              ("buyer_gstin", header.customer_name, header.vendor_name)):
        gstin = normalize_gstin(getattr(header, field))
        own_blocks = [block for value, block in blocks if value == gstin]
        if (gstin and own_blocks and not any(_names_party(b, own) for b in own_blocks)
                and any(_names_party(b, other) for b in own_blocks)):
            found.append(f"{field} {gstin} is printed under {other}")
    return found


def correct_extraction(extraction: InvoiceExtraction, source_text: str) -> None:
    """Corrections that need no judgement, made before grounding and the business rules."""
    header = extraction.invoice_header
    if not _PLACE_OF_SUPPLY_RE.search(source_text):
        header.place_of_supply = None       # no such label: it was guessed from an address
    if not has_po_label(source_text):
        header.po_number = None             # the supplier's own order number; never sent as PO anyway
    ship_to = normalize_gstin(header.ship_to_gstin)
    if ship_to and ship_to == normalize_gstin(header.vendor_gstin) != normalize_gstin(header.buyer_gstin):
        header.ship_to_gstin = None         # goods aren't shipped to their supplier: a copied value
    for item in extraction.line_items:
        # "Qty 7200 | Unit 100 | Amount 720000": that Unit column holds the price.
        if (item.unit_price is None and item.quantity and re.fullmatch(r"\d+(\.\d+)?", (item.unit or "").strip())
                and abs(item.quantity * float(item.unit) - item.amount) <= 0.01):
            item.unit_price, item.unit = float(item.unit), None
    if len(extraction.line_items) != 1:
        return
    # One line, and the difference to the taxable value is a printed amount (the cash discount
    # below the goods): the contract's net line value is the one after discount.
    line = extraction.line_items[0]
    discount = round((line.amount or 0.0) - header.subtotal, 2)
    printed = {float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*\.\d{2}(?!\d)", source_text)}
    if header.subtotal and discount > 0 and discount in printed and re.search(r"discount|rebate", source_text, re.IGNORECASE):
        line.amount = header.subtotal
    if line.amount == header.subtotal and (header.cgst_amount or header.sgst_amount or header.igst_amount):
        line.tax_amount = header.tax_amount


def compact(value: str | None) -> str:
    """Letters and digits only - codes are printed with spaces ("3901 20 00") and OCR adds more."""
    return re.sub(r"[^A-Za-z0-9]", "", value or "")


def normalize_gstin(value: str | None) -> str | None:
    return compact(value).upper() or None


def normalize_irn(value: str | None) -> str | None:
    return compact(value).lower() or None


def normalize_hsn(value: str | None) -> str | None:
    """"3901 20 00" / "3901.20.00" -> "39012000"; anything that isn't a plain code is kept."""
    text = (value or "").strip()
    digits = re.sub(r"[\s.]", "", text)
    return (digits if digits.isdigit() else text) or None


def state_code_from_gstin(gstin: str | None) -> str | None:
    if not gstin or not GSTIN_RE.match(gstin):
        return None
    code = gstin[:2]
    return code if code in _STATES or code in _LEGACY_STATE_CODES else None


def resolve_state(text: str | None) -> tuple[str | None, str | None]:
    """(code, name) of the state in a printed place of supply: "MH", "27", "27-Maharashtra",
    "Maharashtra (27)" -> ("27", "Maharashtra"). (None, None) when no state is recognised."""
    text = (text or "").strip()
    code = next((c for name, c in _STATE_NAMES if re.search(rf"\b{re.escape(name)}\b", text.lower())), None)
    if code is None:
        code = _STATE_ABBREVIATIONS.get(text.upper())
    if code is None:
        numbers = [n.zfill(2) for n in re.findall(r"(?<!\d)\d{1,2}(?!\d)", text)]
        code = next((n for n in numbers if n in _STATES), None)
    return (code, _STATES[code][0]) if code else (None, None)


def gst_type(cgst: float | None, sgst: float | None, igst: float | None) -> str | None:
    """INTRA when CGST / SGST is charged, INTER when IGST is. None when neither (or both) is -
    SAP then derives it from the state codes."""
    intra, inter = bool(cgst or sgst), bool(igst)
    if intra == inter:
        return None
    return "INTRA" if intra else "INTER"


def fill_header_amounts(header: dict, tax_details: list) -> None:
    """CGST / SGST / IGST / cess amounts missing in the header, summed from tax_details."""
    for kind in GST_KINDS:
        key = f"{kind}_amount"
        types = {"SGST", "UTGST"} if kind == "sgst" else {kind.upper()}
        amounts = [t.tax_amount for t in tax_details if t.tax_type in types and t.tax_amount is not None]
        if header.get(key) is None and amounts:
            header[key] = round(sum(amounts), 2)


def fill_line_gst(lines: list[dict], header: dict, tax_details: list) -> None:
    """GST of the lines. With one line the invoice's GST totals are that line's GST; with
    several, only what is printed per line is kept - nothing is split up. gst_rate is the sum
    of the line's CGST + SGST or its IGST rate when it isn't printed itself."""
    if len(lines) == 1:
        line = lines[0]
        for kind in GST_KINDS:
            if line.get(f"{kind}_amount") is None:
                line[f"{kind}_amount"] = header.get(f"{kind}_amount")
            types = {"SGST", "UTGST"} if kind == "sgst" else {kind.upper()}
            rates = {t.tax_rate for t in tax_details if t.tax_type in types and t.tax_rate is not None}
            if line.get(f"{kind}_rate") is None and len(rates) == 1:
                line[f"{kind}_rate"] = rates.pop()
    codes = {line["hsn_code"] for line in lines if line.get("hsn_code")}
    for tax in tax_details:
        if tax.hsn_code is None and len(codes) == 1 and all(line.get("hsn_code") for line in lines):
            tax.hsn_code = next(iter(codes))
    for line in lines:
        rates = [line.get(f"{kind}_rate") for kind in ("cgst", "sgst", "igst")]
        if line.get("gst_rate") is None and any(rates):
            line["gst_rate"] = round(sum(r or 0 for r in rates), 3)
