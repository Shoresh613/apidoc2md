"""Base abstractions shared by all converter implementations."""

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional

from src.models import ConversionResponse


class BaseConverter(ABC):
    """Abstract base class for document converters.

    All converter implementations must inherit from this class
    and implement the convert methods.
    """

    @abstractmethod
    async def convert_from_file(
        self, file_path: Path, include_images: bool = False, **kwargs
    ) -> ConversionResponse:
        """Convert document from file to markdown.

        Args:
            file_path (Path): Location of the document file.
            include_images (bool): Whether to include images in output.
            **kwargs: Additional converter-specific parameters.

        Returns:
            ConversionResponse: The conversion result.

        Raises:
            HTTPException: If conversion fails.
        """
        pass
