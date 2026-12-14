import threading
from dataclasses import dataclass
import fitz  # PyMuPDF

# PyMuPDF/MuPDF is not thread-safe (https://pymupdf.readthedocs.io/en/latest/recipes-multiprocessing.html),
# but PDFs are opened from several threads at once: upload jobs, the OCR page pool and the
# email poller. Every fitz call goes through this lock, so two threads never run MuPDF
# together and corrupt its shared state (seen as "Illegal dimensions for pixmap 0 -128").
FITZ_LOCK = threading.RLock()

# Text only: the default "dict" flags also decode every image on the page into a pixmap,
# which the pipeline never uses - and which can fail on a logo even though the text is fine.
_TEXT_FLAGS = fitz.TEXTFLAGS_TEXT


@dataclass
class ExtractedLine:
    page: int
    text: str
    bbox: tuple[float, float, float, float]
    confidence: float = 1.0  # digital text extraction is character-exact, not a guess


def extract_digital_page_text(pdf_bytes: bytes, page_number: int) -> list[ExtractedLine]:
    with FITZ_LOCK:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            page = doc[page_number]
            lines: list[ExtractedLine] = []
            data = page.get_text("dict", flags=_TEXT_FLAGS)
            for block in data.get("blocks", []):
                for line in block.get("lines", []):
                    text = "".join(span.get("text", "") for span in line.get("spans", [])).strip()
                    if not text:
                        continue
                    bbox = tuple(line.get("bbox", (0.0, 0.0, 0.0, 0.0)))
                    lines.append(ExtractedLine(page=page_number, text=text, bbox=bbox, confidence=1.0))
            return lines
        finally:
            doc.close()


def render_page_image(pdf_bytes: bytes, page_number: int, dpi: int = 300) -> bytes:
    with FITZ_LOCK:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            page = doc[page_number]
            pix = page.get_pixmap(dpi=dpi)
            return pix.tobytes("png")
        finally:
            doc.close()
