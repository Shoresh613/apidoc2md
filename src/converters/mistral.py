"""Converter that sends documents to the Mistral OCR API."""

import logging
from pathlib import Path
from typing import Optional
from fastapi import HTTPException
from mistralai import Mistral
from mistralai.models import DocumentURLChunk

from src.config import get_settings
from src.core import get_rate_limiter
from src.models import ConversionResponse

from .base import BaseConverter

logger = logging.getLogger(__name__)


class MistralConverter(BaseConverter):
    """Convert documents by calling Mistral's OCR service.

    Features:
        * Supports files up to the configured 50 MB limit.
        * Optionally embeds page images as base64 strings.
        * Falls back to Docling-local when the API cannot handle the file.

    Attributes:
        _client (Mistral): Lazily constructed API client.
        _docling_local_converter (Optional[DoclingLocalConverter]): Cached fallback.
    """

    def __init__(self):
        """Validate API credentials and initialize the rate limiter."""
        self.settings = get_settings()
        self.rate_limiter = get_rate_limiter("mistral")

        # Initialize Mistral client
        api_key = self.settings.MISTRAL_API_KEY
        if not api_key:
            raise HTTPException(
                status_code=500,
                detail="MISTRAL_API_KEY environment variable not set",
            )
        self._client = Mistral(api_key=api_key)
        self._docling_local_converter = None

    def _get_client(self):
        """Return the lazily constructed Mistral API client.

        Returns:
            Mistral: Configured SDK client bound to the API key.
        """
        return self._client

    def _get_docling_local_converter(self):
        """Instantiate the Docling-local converter on first use.

        Returns:
            DoclingLocalConverter: Converter used for the fallback scenario.
        """
        if self._docling_local_converter is None:
            from .docling_local import DoclingLocalConverter

            self._docling_local_converter = DoclingLocalConverter()
        return self._docling_local_converter

    def _combine_markdown(self, ocr_response, include_images: bool) -> str:
        """Combine OCR text and optionally inline the returned images.

        Args:
            ocr_response (Any): Response object returned by `client.ocr.process`.
            include_images (bool): Whether to embed base64 image content.

        Returns:
            str: Markdown assembled across all pages.
        """
        markdowns = []

        for page in ocr_response.pages:
            if include_images:
                image_data = {}
                for img in page.images:
                    image_data[img.id] = img.image_base64

                # Replace image placeholders with actual images
                page_markdown = page.markdown
                for img_name, base64_str in image_data.items():
                    page_markdown = page_markdown.replace(
                        f"![{img_name}]({img_name})",
                        f"![{img_name}]({base64_str})",
                    )
                markdowns.append(page_markdown)
            else:
                markdowns.append(page.markdown)

        return "\n\n".join(markdowns)

    async def convert_from_file(
        self,
        file_path: Path,
        fallback_reason: str,
        include_images: bool = False,
        **kwargs,
    ) -> ConversionResponse:
        """Convert document from file using Mistral OCR.

        Automatically falls back to docling-local if file exceeds 50MB limit.

        Args:
            file_path (Path): Location of the document on disk.
            fallback_reason (str): Indicates if and why the call is triggered as a fallback.
            include_images (bool): Whether to include image data in markdown.
            **kwargs: Additional unused options for interface parity.

        Returns:
            ConversionResponse: Markdown, page count, and metadata.

        Raises:
            HTTPException: If the file cannot be processed successfully.
        """
        await self.rate_limiter.acquire()
        limiter_released = False

        try:
            if not file_path.is_file():
                raise HTTPException(
                    status_code=400,
                    detail="Valid file path required for Mistral conversion",
                )

            # Check file size (Mistral has 50MB limit)
            file_size_mb = file_path.stat().st_size / (1024 * 1024)
            max_size = self.settings.MISTRAL_MAX_FILE_SIZE_MB

            if file_size_mb > max_size:
                # Release mistral limiter since we're switching
                self.rate_limiter.release()
                limiter_released = True

                logger.warning(
                    f"File size ({file_size_mb:.2f} MB) exceeds Mistral limit "
                    f"({max_size} MB). Falling back to docling-local."
                )

                if not fallback_reason:
                    docling = self._get_docling_local_converter()
                    return await docling.convert_from_file(file_path)
                else:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"File size ({file_size_mb:.2f} MB) exceeds Mistral "
                            f"limit ({max_size} MB)."
                        ),
                    )

            # Get Mistral client
            client = self._get_client()

            # Upload file to Mistral
            uploaded_file = client.files.upload(
                file={
                    "file_name": file_path.stem,
                    "content": file_path.read_bytes(),
                },
                purpose="ocr",
            )

            # Get signed URL
            signed_url = client.files.get_signed_url(
                file_id=uploaded_file.id,
                expiry=1,
            )

            # Process with OCR
            ocr_response = client.ocr.process(
                document=DocumentURLChunk(document_url=signed_url.url),
                model="mistral-ocr-latest",
                include_image_base64=include_images,
            )

            # Combine markdown with images
            markdown_content = self._combine_markdown(ocr_response, include_images)

            metadata = {
                "include_images": include_images,
                "file_size_mb": round(file_size_mb, 2),
            }

            # Add Qt 4 fallback information if applicable
            if fallback_reason:
                metadata["reason"] = fallback_reason

            return ConversionResponse(
                markdown=markdown_content,
                pages=len(ocr_response.pages),
                model_used="mistral",
                metadata=metadata,
            )
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Error converting with Mistral: {str(e)}",
            )
        finally:
            if not limiter_released:
                self.rate_limiter.release()
