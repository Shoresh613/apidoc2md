"""Pydantic schemas describing conversion models and responses.

Only a small set of objects are exposed: the conversion model Enum and
the response payload returned by synchronous `/jobs` requests.
"""

from enum import Enum
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


class ConversionModel(str, Enum):
    """Enumeration of supported document converters.

    Attributes:
        DOCLING_MODAL: GPU-accelerated Docling on Modal.
        DOCLING_LOCAL: Locally hosted Docling workers.
        MISTRAL: Mistral OCR API endpoint.
    """

    DOCLING_MODAL = "docling-modal"
    DOCLING_LOCAL = "docling-local"
    MISTRAL = "mistral"


class ConversionResponse(BaseModel):
    """Shape of the JSON body returned by `/jobs`.

    Attributes:
        markdown: Converted markdown content concatenated from pages.
        pages: Optional number of pages detected in the source document.
        model_used: Name of the model that performed the conversion.
        metadata: Optional free-form metadata emitted by converters.
    """

    markdown: str = Field(..., description="Converted markdown content")
    pages: Optional[int] = Field(None, description="Number of pages in the document")
    model_used: str = Field(..., description="Model that was used for conversion")
    metadata: Optional[Dict[str, Any]] = Field(None, description="Additional metadata")
