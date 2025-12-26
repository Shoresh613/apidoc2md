"""Docling converter that executes locally on the API or worker host."""

import logging
import os
import zipfile
from pathlib import Path

import pymupdf
from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import (
    PdfPipelineOptions,
    TesseractOcrOptions,
    PictureDescriptionApiOptions,
)

from docling.document_converter import DocumentConverter, PdfFormatOption
from docling.datamodel.settings import settings
from dotenv import load_dotenv
from fastapi import HTTPException

load_dotenv()

from src.config import get_settings
from src.core import get_rate_limiter
from src.models import ConversionResponse
from src.utils import check_qt4_pdf

from .base import BaseConverter

logger = logging.getLogger(__name__)
settings.perf.page_batch_size = 30  # Process up to 30 pages in one 'wave'


def openrouter_vlm_options(model: str | None = None, system_prompt: str | None = None):
    """Configure OpenRouter VLM options for Docling picture descriptions."""
    load_dotenv()
    settings = get_settings()
    api_key = os.environ.get("OPENROUTER_API_KEY")
    model = (
        model or os.environ.get("OPENROUTER_VLM_MODEL") or settings.VLM_DEFAULT_MODEL
    )  # Use a stable vision model name
    base_url = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")

    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY must be set for OpenRouter VLM usage.")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "HTTP-Referer": os.environ.get("OPENROUTER_REFERER", "http://localhost:8000"),
        "X-Title": os.environ.get("OPENROUTER_TITLE", "Docling-Converter"),
    }

    # Combined instructions for the VLM
    # Since Docling sends the image as a 'user' message,
    # put your specific 'how-to' instructions here.
    full_prompt = system_prompt or settings.VLM_SYSTEM_PROMPT

    # Note: 'params' should only contain model-level settings.
    # Docling will automatically append the image to the request.
    params = {
        "model": model,
        "temperature": 0.1,  # Keep it low for structural accuracy
    }

    return PictureDescriptionApiOptions(
        url=f"{base_url.rstrip('/')}/chat/completions",
        params=params,
        headers=headers,
        prompt=full_prompt,  # Docling uses this to build the 'text' part of the message
        timeout=120,
        concurrency=5,
    )


class DoclingLocalConverter(BaseConverter):
    """Convert documents with a local Docling installation.

    The converter inspects PDF metadata to detect Qt 4 sources and fails
    over to the Mistral converter automatically when necessary.

    Attributes:
        _converter (DocumentConverter): Underlying Docling converter instance.
        _mistral_converter (Optional[MistralConverter]): Cached fallback converter.
    """

    def __init__(self):
        """Configure Docling and register the docling-local rate limiter."""
        self.settings = get_settings()
        self.rate_limiter = get_rate_limiter("docling-local")
        self._converters: dict[
            tuple[bool, float, bool, str, str | None], DocumentConverter
        ] = {}

        self._mistral_converter = None

    def _build_converter(
        self,
        do_ocr: bool,
        bitmap_threshold: float,
        use_vlm: bool,
        vlm_model: str,
        system_prompt: str | None,
    ) -> DocumentConverter:
        """Construct a Docling converter with or without OCR."""
        accelerator_options = AcceleratorOptions(
            device=AcceleratorDevice.CUDA,
        )
        ocr_options = TesseractOcrOptions(
            lang=[
                "swe",
                "eng",
                "nor",
                "dan",
                "fin",
                "fra",
                "deu",
                "isl",
                "lit",
                "est",
                "nld",
                "chi_sim",
                "lav",
                "spa",
                "por",
                "ita",
                "jpn",
                "kor",
                "msa",
                "ind",
                "tha",
                "heb",
                "rus",
                "pol",
                "ara",
                "tur",
                "ces",
                "hun",
                "slk",
                "slv",
                "vie",
                "hin",
                "ell",
                "ron",
                "bul",
            ],
            bitmap_area_threshold=bitmap_threshold,
        )
        pdf_options = PdfPipelineOptions(
            ocr_options=ocr_options,
            do_ocr=do_ocr,
            accelerator_options=accelerator_options,
            enable_remote_services=use_vlm,
        )
        pdf_options.do_picture_description = bool(use_vlm)
        pdf_options.ocr_batch_size = 20  # Number of concurrent VLM/OCR calls

        if use_vlm:
            pdf_options.picture_description_options = openrouter_vlm_options(
                model=vlm_model, system_prompt=system_prompt
            )
        return DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_options)
            }
        )

    def _get_converter(
        self,
        ocr_bitmaps: bool,
        bitmap_threshold: float,
        use_vlm: bool,
        vlm_model: str,
        system_prompt: str | None,
    ):
        """Return a Docling converter configured for OCR or pure text."""
        key = (ocr_bitmaps, bitmap_threshold, use_vlm, vlm_model, system_prompt)
        if key not in self._converters:
            self._converters[key] = self._build_converter(
                do_ocr=ocr_bitmaps,
                bitmap_threshold=bitmap_threshold,
                use_vlm=use_vlm,
                vlm_model=vlm_model,
                system_prompt=system_prompt,
            )
        return self._converters[key]

    def _get_mistral_converter(self):
        """Instantiate the Mistral converter the first time it is needed.

        Returns:
            MistralConverter: Converter used when Docling cannot process a PDF.
        """
        if self._mistral_converter is None:
            from .mistral import MistralConverter

            self._mistral_converter = MistralConverter()
        return self._mistral_converter

    async def _fallback_to_mistral(
        self,
        file_path: Path,
        reason: str,
    ) -> ConversionResponse:
        """Delegate conversion to Mistral when Docling cannot handle the PDF.

        Args:
            file_path (Path): Path to the document file.
            url (Optional[str]): Optional metadata (unused but kept for parity).

        Returns:
            ConversionResponse: Result returned by the Mistral converter.
        """
        mistral = self._get_mistral_converter()
        result = await mistral.convert_from_file(
            file_path=file_path,
            fallback_reason=reason,
            include_images=False,
        )
        return result

    async def convert_from_file(
        self, file_path: Path, include_images: bool = False, **kwargs
    ) -> ConversionResponse:
        """Convert document from file using local Docling.

        Automatically falls back to Mistral for Qt 4 PDFs.

        Args:
            file_path (Path): Location of the document file.
            include_images (bool): Ignored; Docling-local does not embed images.
            **kwargs: Additional unused options.

        Returns:
            ConversionResponse: Markdown, page count, and metadata (if any).

        Raises:
            HTTPException: If both Docling and Mistral fail to convert the file.
        """
        await self.rate_limiter.acquire()
        limiter_released = False

        try:
            suffix = Path(file_path).suffix.lower()
            if suffix == ".pdf":
                try:
                    doc = pymupdf.open(file_path)
                    if doc.is_encrypted:
                        doc.close()
                        raise HTTPException(
                            status_code=400,
                            detail="Password-protected PDFs are not supported",
                        )
                    doc.close()
                except HTTPException:
                    raise
                except Exception as e:
                    logger.warning("Uploaded file is not a valid PDF: %s", e)
                    raise HTTPException(status_code=400, detail="Invalid PDF file")
            elif suffix in {".docx", ".xlsx", ".pptx"}:
                if not zipfile.is_zipfile(file_path):
                    logger.warning(
                        "Uploaded OOXML file is not a valid zip package (fast check failed)"
                    )
                    raise HTTPException(
                        status_code=400, detail="Invalid Office document"
                    )

                main_parts = {
                    ".docx": "word/document.xml",
                    ".xlsx": "xl/workbook.xml",
                    ".pptx": "ppt/presentation.xml",
                }
                required_parts = ("[Content_Types].xml", main_parts[suffix])

                try:
                    with zipfile.ZipFile(file_path, "r") as zf:
                        names = set(zf.namelist())

                        missing = [part for part in required_parts if part not in names]
                        if missing:
                            logger.warning(
                                "Uploaded OOXML file missing required parts: %s",
                                missing,
                            )
                            raise HTTPException(
                                status_code=400,
                                detail="Invalid Office document structure",
                            )

                        if any(
                            name in names
                            for name in ("EncryptedPackage", "EncryptionInfo")
                        ):
                            raise HTTPException(
                                status_code=400,
                                detail="Password-protected Office documents are not supported",
                            )
                except HTTPException:
                    raise

            # Check if it's a Qt 4 PDF
            if suffix == ".pdf":
                if check_qt4_pdf(file_path):
                    self.rate_limiter.release()
                    limiter_released = True
                    return await self._fallback_to_mistral(
                        file_path, "Qt 4 PDF - Docling compatibility workaround"
                    )

            # Normal Docling processing
            ocr_bitmaps = bool(kwargs.get("ocr_bitmaps", False))
            raw_threshold = kwargs.get("bitmap_threshold")
            bitmap_threshold = (
                float(raw_threshold)
                if raw_threshold is not None
                else self.settings.BITMAP_THRESHOLD_DEFAULT
            )
            use_vlm = bool(kwargs.get("use_vlm", False))
            vlm_model = kwargs.get("vlm_model")
            system_prompt = kwargs.get("system_prompt")
            if use_vlm:
                vlm_model = vlm_model or self.settings.VLM_DEFAULT_MODEL
            else:
                vlm_model = ""
            converter = self._get_converter(
                ocr_bitmaps, bitmap_threshold, use_vlm, vlm_model, system_prompt
            )
            max_num_pages = kwargs.get("cap_pages_at")
            logger.info(
                "Converting file %s with Docling local (max pages: %s, ocr_bitmaps=%s, bitmap_threshold=%s, use_vlm=%s, vlm_model=%s, system_prompt=%s)",
                file_path,
                max_num_pages,
                ocr_bitmaps,
                bitmap_threshold,
                use_vlm,
                vlm_model or None,
                bool(system_prompt),
            )
            if max_num_pages:
                result = converter.convert(
                    str(file_path),
                    page_range=(1, max_num_pages),
                )
            else:
                result = converter.convert(str(file_path))
            markdown_content = result.document.export_to_markdown(
                include_annotations=True
            )
            pages = len(result.document.pages)

            metadata = {
                "ocr_bitmaps": ocr_bitmaps,
                "use_vlm": use_vlm,
                "vlm_model": vlm_model or None,
                "bitmap_threshold": bitmap_threshold,
                "cap_pages_at": max_num_pages,
                "system_prompt": system_prompt or None,
            }

            return ConversionResponse(
                markdown=markdown_content,
                pages=pages,
                model_used="docling-local",
                metadata=metadata,
            )
        except Exception as e:
            error_msg = str(e)

            if isinstance(e, HTTPException):
                if not limiter_released:
                    self.rate_limiter.release()
                    limiter_released = True
                raise

            if not limiter_released:
                self.rate_limiter.release()
                limiter_released = True

                if Path(file_path).suffix.lower() == ".pdf":
                    logger.warning(
                        "Docling internal error detected: %s. Attempting fallback to Mistral...",
                        error_msg,
                    )

                    return await self._fallback_to_mistral(
                        file_path,
                        f"Docling internal error ({error_msg})",
                    )
                else:
                    logger.warning(
                        "Docling internal error detected: %s. Non-PDF file; falling back to Mistral not possible.",
                        error_msg,
                    )

            raise HTTPException(
                status_code=500,
                detail=f"Error converting with Docling local: {error_msg}",
            )
        finally:
            if not limiter_released:
                self.rate_limiter.release()
