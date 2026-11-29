"""Content-only document fingerprints used to reject duplicate uploads."""

import hashlib
import logging
import re
import unicodedata
from pathlib import Path
from typing import Tuple

from document_processor import DocumentProcessor

logger = logging.getLogger(__name__)


def normalize_fingerprint_text(text: str) -> str:
    """Canonicalize whitespace and Unicode without changing meaningful text."""
    normalized = unicodedata.normalize("NFC", text or "")
    return re.sub(r"\s+", " ", normalized).strip()


def sha256_file(file_path: str) -> str:
    digest = hashlib.sha256()
    with open(file_path, "rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def document_fingerprints(file_path: str) -> Tuple[str, str]:
    """Return byte and normalized searchable-text SHA-256 fingerprints."""
    extension = Path(file_path).suffix.lower()
    if extension not in {".pdf", ".docx", ".txt", ".json"}:
        raise ValueError(f"Unsupported file format: {extension}")

    text, _ = DocumentProcessor.process_document(file_path)
    if extension == ".docx":
        try:
            footnotes = DocumentProcessor.extract_footnotes_from_docx(file_path)
            clean_text, _, _ = DocumentProcessor.build_text_and_chunk_footnote_map(
                file_path, footnotes
            )
            if clean_text:
                text = clean_text
        except Exception as exc:
            logger.warning(
                "DOCX footnote extraction skipped during fingerprinting (%s)",
                type(exc).__name__,
            )

    normalized_text = normalize_fingerprint_text(text)
    if not normalized_text:
        raise ValueError("Document has no searchable text to fingerprint")
    return sha256_file(file_path), hashlib.sha256(
        normalized_text.encode("utf-8")
    ).hexdigest()
