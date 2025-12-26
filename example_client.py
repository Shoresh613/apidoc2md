"""Demonstrate how to call the synchronous `/jobs` endpoint from Python."""

import json
from pathlib import Path
from typing import Any, Dict

import requests


class DocumentConverterClient:
    """Tiny wrapper around the public API endpoints.

    Attributes:
        base_url (str): Root URL of the API server (without trailing slash).
    """

    def __init__(self, base_url: str = "http://localhost:8000"):
        self.base_url = base_url.rstrip("/")

    def health_check(self) -> Dict[str, Any]:
        response = requests.get(f"{self.base_url}/health", timeout=10)
        response.raise_for_status()
        return response.json()

    def list_models(self) -> Dict[str, Any]:
        response = requests.get(f"{self.base_url}/models", timeout=10)
        response.raise_for_status()
        return response.json()

    def convert_file(self, file_path: Path, model: str = "docling-local") -> Dict[str, Any]:
        """Upload a file to `/jobs` and return the JSON response.

        Args:
            file_path (Path): Path to the PDF or supported document.
            model (str): Name of the conversion model to invoke.

        Returns:
            Dict[str, Any]: Response payload returned by the API.

        Raises:
            requests.HTTPError: Propagated if the `/jobs` request fails.
        """
        with file_path.open("rb") as handle:
            response = requests.post(
                f"{self.base_url}/jobs",
                params={"model": model},
                files={"file": handle},
                timeout=3700,
            )
        response.raise_for_status()
        return response.json()


def example_health_and_models(client: DocumentConverterClient) -> None:
    print("\n=== Health ===")
    print(json.dumps(client.health_check(), indent=2))

    print("\n=== Models ===")
    models = client.list_models()
    print(json.dumps(models, indent=2))


def example_convert_file(client: DocumentConverterClient, file_path: Path) -> None:
    print("\n=== Convert File ===")
    result = client.convert_file(file_path)
    print(f"Model: {result.get('model_used')}")
    print(f"Pages: {result.get('pages')}")
    markdown = result["markdown"]
    print(f"Markdown length: {len(markdown)}")
    print("\nPreview:")
    print(markdown[:500], "...\n")


def main():
    client = DocumentConverterClient()
    example_health_and_models(client)

    sample_pdf = Path("707323.pdf")
    if not sample_pdf.exists():
        print("⚠️  Sample file 707323.pdf not found; skipping conversion example.")
        return

    example_convert_file(client, sample_pdf)


if __name__ == "__main__":
    main()
