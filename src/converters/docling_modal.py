"""Docling converter that forwards requests to a Modal-hosted endpoint."""

import logging
from pathlib import Path

import requests
from fastapi import HTTPException

from src.config import get_settings
from src.core import get_rate_limiter
from src.models import ConversionResponse

from .base import BaseConverter

logger = logging.getLogger(__name__)


class DoclingModalConverter(BaseConverter):
    """Convert documents by calling a GPU-backed Docling service on Modal.

    The converter uploads files to the Modal FastAPI endpoint, observes
    per-model rate limits, and surfaces HTTP errors through FastAPI.
    """

    def __init__(self):
        """Prepare configuration and retrieve the modal rate limiter."""
        self.settings = get_settings()
        self.rate_limiter = get_rate_limiter("docling-modal")

    async def convert_from_file(
        self, file_path: Path, include_images: bool = False, **kwargs
    ) -> ConversionResponse:
        """Upload a document to Modal and return the resulting markdown.

        Args:
            file_path (Path): File to upload to the Modal endpoint.
            include_images (bool): Ignored; Modal endpoint currently returns text only.
            **kwargs: Additional options ignored by this converter.

        Returns:
            ConversionResponse: Markdown, page count, and model identifier.

        Raises:
            SystemExit: If the requested file cannot be opened or the response is not JSON.
            HTTPException: If the Modal endpoint cannot be contacted successfully.
        """
        await self.rate_limiter.acquire()

        try:
            endpoint = self.settings.DOCLING_MODAL_FILE_ENDPOINT
            raw_cap = kwargs.get("cap_pages_at")
            ocr_bitmaps = kwargs.get("ocr_bitmaps", False)
            bitmap_threshold_arg = kwargs.get("bitmap_threshold")
            use_vlm = kwargs.get("use_vlm")
            vlm_model = kwargs.get("vlm_model")
            system_prompt = kwargs.get("system_prompt")
            try:
                max_num_pages = int(raw_cap) if raw_cap is not None else None
            except (TypeError, ValueError):
                max_num_pages = None
            try:
                bitmap_threshold = (
                    float(bitmap_threshold_arg)
                    if bitmap_threshold_arg is not None
                    else self.settings.BITMAP_THRESHOLD_DEFAULT
                )
            except (TypeError, ValueError):
                bitmap_threshold = self.settings.BITMAP_THRESHOLD_DEFAULT

            if not file_path.exists():
                raise SystemExit(f"sample PDF not found at {file_path}")

            filename = file_path.name
            try:
                size_bytes = file_path.stat().st_size
            except OSError:
                size_bytes = -1

            job_dir = file_path.parent.name

            logger.info(
                "Submitting file to modal: dir=%s name=%s size_bytes=%s cap_pages_at=%s ocr_bitmaps=%s bitmap_threshold=%s",
                job_dir,
                filename,
                size_bytes,
                max_num_pages,
                ocr_bitmaps,
                bitmap_threshold,
            )
            params = {}
            if max_num_pages is not None:
                params["cap_pages_at"] = max_num_pages
            if ocr_bitmaps is not None:
                params["ocr_bitmaps"] = str(bool(ocr_bitmaps)).lower()
            if bitmap_threshold_arg is not None:
                params["bitmap_threshold"] = bitmap_threshold
            if use_vlm is not None:
                params["use_vlm"] = str(bool(use_vlm)).lower()
            if use_vlm:
                vlm_model = vlm_model or get_settings().VLM_DEFAULT_MODEL
                params["vlm_model"] = vlm_model
            if system_prompt:
                params["system_prompt"] = system_prompt
            with file_path.open("rb") as file_handle:
                response = requests.post(
                    endpoint,
                    params=params,
                    files={"file": (filename, file_handle, "application/pdf")},
                    timeout=self.settings.MODAL_REQUEST_TIMEOUT,
                )

            if response.status_code >= 400:
                try:
                    err_detail = response.json().get("detail", response.text)
                except ValueError:
                    err_detail = response.text
                raise HTTPException(status_code=response.status_code, detail=err_detail)

            try:
                result = response.json()

                model_used = result.get("model_used", "docling-modal")
                metadata = result.get("metadata") or {}
                reason = result.get("reason")
                if reason and "reason" not in metadata:
                    metadata["reason"] = reason
                return ConversionResponse(
                    markdown=result["markdown"],
                    pages=result.get("pages"),
                    model_used=model_used,
                    metadata=metadata,
                )
            except ValueError:
                raise HTTPException(
                    status_code=502,
                    detail=f"Upload succeeded but response was not JSON: {response.text}",
                )

        except requests.exceptions.RequestException as e:
            raise HTTPException(
                status_code=500,
                detail=(
                    f"Error connecting to Modal endpoint: {str(e)}. "
                    "Modal serve is auto-managed; ensure the modal CLI is installed "
                    "and credentials are configured."
                ),
            )

        finally:
            self.rate_limiter.release()
