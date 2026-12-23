"""Handwriting: reading a scanned page from its image with the Ollama model.

PaddleOCR is trained on printed text. On a handwritten cash memo it reads the printed parts
(shop name, address, labels) correctly but turns the handwriting into nonsense - "Sinarest"
becomes "Sioaroest", 135.88 loses its paise, the date 3/12/26 becomes "31226" - and the LLM
can only structure what OCR gives it. A model that accepts images (e.g. gemma4) reads the
same page correctly, so for such pages its transcription is added next to the OCR text.

Which pages: settings.vision_transcribe - "auto" picks scanned pages where PaddleOCR is
unsure of many lines (handwriting is exactly where it is; it stays sure of printed text, so a
clean printed scan does not qualify), "always" every scanned page, "off" none.
"""
import io

from PIL import Image

from app.config import settings
from app.pipeline.text_extract import ExtractedLine, render_page_image
from app.services.ollama_client import OllamaClient

# The model resizes images internally; a smaller upload is faster and loses nothing it uses.
_MAX_IMAGE_SIDE = 1600

TRANSCRIBE_PROMPT = (
    "Transcribe ALL text on this document page exactly as written, printed and handwritten, "
    "top to bottom. Keep each table row on one line with its cells separated by 3 spaces. "
    "Write numbers exactly as written, including the paise/cents or decimal column. "
    "Do not correct, translate, summarise or add anything. Output only the text."
)


def needs_transcription(lines: list[ExtractedLine]) -> bool:
    """lines: PaddleOCR's lines of one scanned page."""
    mode = settings.vision_transcribe.strip().lower()
    if mode == "always":
        return True
    if mode != "auto" or not lines:
        return False
    unsure = sum(1 for line in lines if line.confidence < settings.ocr_min_confidence)
    return unsure / len(lines) >= settings.vision_low_confidence_share


def page_image_for_model(pdf_bytes: bytes, page_number: int) -> bytes:
    """The page as a JPEG of at most _MAX_IMAGE_SIDE pixels per side."""
    image = Image.open(io.BytesIO(render_page_image(pdf_bytes, page_number))).convert("RGB")
    image.thumbnail((_MAX_IMAGE_SIDE, _MAX_IMAGE_SIDE))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=90)
    return buffer.getvalue()


def transcribe_page(pdf_bytes: bytes, page_number: int, client: OllamaClient | None = None) -> str:
    client = client or OllamaClient()
    return client.generate_text(TRANSCRIBE_PROMPT, images=[page_image_for_model(pdf_bytes, page_number)]).strip()


def transcription_block(transcriptions: dict[int, str]) -> str:
    """{page number (0-based): text} -> the text given to the LLM and to grounding."""
    return "\n".join(f"=== page {page + 1} ===\n{text}" for page, text in sorted(transcriptions.items()) if text)
