"""Utility helpers for inspecting PDFs before conversion."""

from pathlib import Path

try:
    import pymupdf

    PYMUPDF_AVAILABLE = True
except ImportError:
    PYMUPDF_AVAILABLE = False


def check_qt4_pdf(file_path: Path) -> bool:
    """Detect whether a PDF was produced by Qt 4.

    Qt 4 PDFs routinely fail inside Docling, so the calling code can use
    this helper to trigger a fallback converter.

    Args:
        file_path (Path): Location of the PDF file on disk.

    Returns:
        bool: True when the PDF metadata shows `producer` containing "Qt 4".

    Notes:
        Returns False if `pymupdf` is unavailable or the metadata cannot
        be read for any reason.
    """
    if not PYMUPDF_AVAILABLE:
        # If pymupdf is not installed, we can't check, assume it's not Qt 4
        return False

    try:
        doc = pymupdf.open(str(file_path))
        producer = doc.metadata.get("producer", "")
        doc.close()

        return "Qt 4" in producer
    except Exception:
        # If we can't read the PDF metadata, assume it's not Qt 4
        return False
