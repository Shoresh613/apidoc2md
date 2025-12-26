import logging
import os
import tempfile
import zipfile
from pathlib import Path

import modal
import pymupdf
from docling.datamodel.accelerator_options import AcceleratorOptions
from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import (
    PdfPipelineOptions,
    TesseractOcrOptions,
    PictureDescriptionApiOptions,
)
from docling.document_converter import DocumentConverter, PdfFormatOption

from fastapi import File, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from mistralai import Mistral
from mistralai.models import DocumentURLChunk
from src.config import get_settings

settings = get_settings()

# Also change this number in settings.py
MODAL_CONTAINERS = 10
MAX_INPUTS = 2
logger = logging.getLogger(__name__)

docker_image = (
    modal.Image.debian_slim()
    .apt_install(
        "libglib2.0-0",
        "libgl1",
        "tesseract-ocr",
        "tesseract-ocr-eng",
        "tesseract-ocr-swe",
        "tesseract-ocr-nor",
        "tesseract-ocr-dan",
        "tesseract-ocr-fin",
        "tesseract-ocr-fra",
        "tesseract-ocr-deu",
        "tesseract-ocr-isl",
        "tesseract-ocr-lit",
        "tesseract-ocr-est",
        "tesseract-ocr-nld",
        "tesseract-ocr-chi-sim",
        "tesseract-ocr-lav",
        "tesseract-ocr-spa",
        "tesseract-ocr-por",
        "tesseract-ocr-ita",
        "tesseract-ocr-jpn",
        "tesseract-ocr-kor",
        "tesseract-ocr-msa",
        "tesseract-ocr-ind",
        "tesseract-ocr-tha",
        "tesseract-ocr-heb",
        "tesseract-ocr-rus",
        "tesseract-ocr-pol",
        "tesseract-ocr-ara",
        "tesseract-ocr-tur",
        "tesseract-ocr-ces",
        "tesseract-ocr-hun",
        "tesseract-ocr-slk",
        "tesseract-ocr-slv",
        "tesseract-ocr-vie",
        "tesseract-ocr-hin",
        "tesseract-ocr-ell",
        "tesseract-ocr-ron",
        "tesseract-ocr-bul",
        "libtesseract-dev",
        "libleptonica-dev",
        "pkg-config",
    )
    .pip_install(
        "fastapi",
        "requests",
        "docling",
        "docling[tesserocr]",
        "pymupdf",
        "mistralai",
        "python-multipart",
    )
    .env({"TESSDATA_PREFIX": "/usr/share/tesseract-ocr/5/tessdata"})
    .run_commands("docling-tools models download ")
    .run_commands(
        "docling https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf"
    )  # in order to make sure the models are downloaded
    # for quicker resurrection from hybernation.
)

app = modal.App("modal-docling")

# Global variables for DocumentConverter (initiated at first use)
converter_instances: dict[
    tuple[bool, float, bool, str, str | None], DocumentConverter
] = {}
_ocr_langs = [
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
]


def _build_ocr_options(bitmap_threshold: float) -> TesseractOcrOptions:
    return TesseractOcrOptions(
        lang=_ocr_langs,
        bitmap_area_threshold=bitmap_threshold,
    )


accelerator_options = AcceleratorOptions(num_threads=16)


def _openrouter_vlm_options(
    model: str | None = None, system_prompt: str | None = None
) -> PictureDescriptionApiOptions:
    api_key = os.environ.get("OPENROUTER_API_KEY")
    model = (
        model or os.environ.get("OPENROUTER_VLM_MODEL") or settings.VLM_DEFAULT_MODEL
    )
    base_url = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")

    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY must be set for OpenRouter VLM usage.")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "HTTP-Referer": os.environ.get("OPENROUTER_REFERER", "http://localhost:8000"),
        "X-Title": os.environ.get("OPENROUTER_TITLE", "Docling-Converter"),
    }

    prompt = system_prompt or settings.VLM_SYSTEM_PROMPT

    params = {
        "model": model,
        "temperature": 0.1,
    }

    return PictureDescriptionApiOptions(
        url=f"{base_url.rstrip('/')}/chat/completions",
        params=params,
        headers=headers,
        prompt=prompt,
        timeout=120,
        concurrency=5,
    )


def get_converter(
    ocr_bitmaps: bool = False,
    bitmap_threshold: float | None = None,
    use_vlm: bool = False,
    vlm_model: str | None = None,
    system_prompt: str | None = None,
):
    """Instantiate the DocumentConverter inside the Modal container.

    Returns:
        DocumentConverter: Shared Docling converter configured with the
        default pipeline options.

    Raises:
        HTTPException: If Docling is not installed in the container image.
    """
    key = round(
        float(bitmap_threshold)
        if bitmap_threshold is not None
        else settings.BITMAP_THRESHOLD_DEFAULT,
        4,
    )
    vlm_model = vlm_model or settings.VLM_DEFAULT_MODEL if use_vlm else ""
    key_tuple = (bool(ocr_bitmaps), key, bool(use_vlm), vlm_model, system_prompt)

    if key_tuple not in converter_instances:
        try:
            logger.info(
                "Initializing converter with TESSDATA_PREFIX=%s (ocr_bitmaps=%s, threshold=%s, use_vlm=%s, vlm_model=%s, system_prompt=%s)",
                os.getenv("TESSDATA_PREFIX"),
                ocr_bitmaps,
                key,
                use_vlm,
                vlm_model or None,
                bool(system_prompt),
            )
            pdf_opts_kwargs = {
                "do_ocr": ocr_bitmaps,
                "ocr_options": _build_ocr_options(key),
            }
            if not ocr_bitmaps:
                pdf_opts_kwargs["accelerator_options"] = accelerator_options
            if use_vlm:
                pdf_opts_kwargs["enable_remote_services"] = True
                pdf_opts_kwargs["do_picture_description"] = True
            pdf_with_threshold = PdfPipelineOptions(**pdf_opts_kwargs)
            if use_vlm:
                pdf_with_threshold.picture_description_options = (
                    _openrouter_vlm_options(
                        model=vlm_model, system_prompt=system_prompt
                    )
                )

            converter_instances[key_tuple] = DocumentConverter(
                format_options={
                    InputFormat.PDF: PdfFormatOption(
                        pipeline_options=pdf_with_threshold
                    )
                }
            )
        except ImportError:
            raise HTTPException(
                status_code=500, detail="docling package is not installed"
            )
    return converter_instances[key_tuple]


async def convert_with_mistral(file_path: str, reason: str):
    """Convert a PDF via the Mistral OCR API as a compatibility fallback.

    Args:
        file_path (str): Absolute path to the temporary PDF on disk.

    Returns:
        JSONResponse: Markdown, page count, and metadata returned by Mistral.

    Raises:
        HTTPException: If the OCR request fails or the API key is missing.
    """
    try:
        # Get API key from environment
        api_key = os.getenv("MISTRAL_API_KEY")
        if not api_key:
            raise HTTPException(
                status_code=500,
                detail=f"MISTRAL_API_KEY environment variable not set. Required for Mistral fallback: {reason}",
            )

        client = Mistral(api_key=api_key)
        pdf_file = Path(file_path)

        # Upload PDF file to Mistral's OCR service
        uploaded_file = client.files.upload(
            file={
                "file_name": pdf_file.stem,
                "content": pdf_file.read_bytes(),
            },
            purpose="ocr",
        )

        # Get URL for the uploaded file
        signed_url = client.files.get_signed_url(file_id=uploaded_file.id, expiry=1)

        # Process PDF with OCR (without images for smaller output)
        ocr_response = client.ocr.process(
            document=DocumentURLChunk(document_url=signed_url.url),
            model="mistral-ocr-latest",
            include_image_base64=False,
        )

        # Combine markdown from all pages
        markdowns = [page.markdown for page in ocr_response.pages]
        markdown_content = "\n\n".join(markdowns)

        return JSONResponse(
            content={
                "markdown": markdown_content,
                "pages": len(ocr_response.pages),
                "model_used": "mistral",
                "reason": reason,
            }
        )

    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error converting with Mistral: {str(e)}"
        )


async def process_document(
    tmp_file_path: str,
    cap_pages_at: int | None = None,
    ocr_bitmaps: bool = False,
    bitmap_threshold: float | None = None,
    use_vlm: bool = False,
    vlm_model: str | None = None,
    system_prompt: str | None = None,
):
    """Convert the uploaded document using Docling with automatic fallbacks.

    Args:
        tmp_file_path (str): Location of the temporary document file written to disk.

    Returns:
        JSONResponse: Markdown payload produced by Docling or Mistral.

    Raises:
        HTTPException: If Docling ultimately fails to convert the document.
    """
    suffix = Path(tmp_file_path).suffix.lower()
    if suffix == ".pdf":
        try:
            doc = pymupdf.open(tmp_file_path)
            if doc.is_encrypted:
                doc.close()
                raise HTTPException(
                    status_code=400,
                    detail="Password-protected PDFs are not supported",
                )
            producer = doc.metadata.get("producer", "")
            doc.close()
        except Exception as e:
            logger.warning("Uploaded file is not a valid PDF: %s", e)
            raise HTTPException(status_code=400, detail="Invalid PDF file")

        if "Qt 4" in producer:
            return await convert_with_mistral(
                tmp_file_path, "Qt 4 PDF - Docling compatibility workaround"
            )
    elif suffix in {".docx", ".xlsx", ".pptx"}:
        if not zipfile.is_zipfile(tmp_file_path):
            logger.warning(
                "Uploaded OOXML file is not a valid zip package (fast check failed)"
            )
            raise HTTPException(status_code=400, detail="Invalid Office document")

        main_parts = {
            ".docx": "word/document.xml",
            ".xlsx": "xl/workbook.xml",
            ".pptx": "ppt/presentation.xml",
        }
        required_parts = ("[Content_Types].xml", main_parts[suffix])

        try:
            with zipfile.ZipFile(tmp_file_path, "r") as zf:
                names = set(zf.namelist())

                missing = [part for part in required_parts if part not in names]
                if missing:
                    logger.warning(
                        "Uploaded OOXML file missing required parts: %s", missing
                    )
                    raise HTTPException(
                        status_code=400, detail="Invalid Office document structure"
                    )

                if any(
                    name in names for name in ("EncryptedPackage", "EncryptionInfo")
                ):
                    raise HTTPException(
                        status_code=400,
                        detail="Password-protected Office documents are not supported",
                    )
        except HTTPException:
            raise

    converter = get_converter(
        ocr_bitmaps=ocr_bitmaps,
        bitmap_threshold=bitmap_threshold,
        use_vlm=use_vlm,
        vlm_model=vlm_model,
        system_prompt=system_prompt,
    )

    try:
        effective_threshold = (
            bitmap_threshold
            if bitmap_threshold is not None
            else settings.BITMAP_THRESHOLD_DEFAULT
        )

        if cap_pages_at is not None:
            logger.info(
                "Converting with page cap: path=%s cap_pages_at=%s ocr_bitmaps=%s bitmap_threshold=%s",
                tmp_file_path,
                cap_pages_at,
                ocr_bitmaps,
                effective_threshold,
            )
            result = converter.convert(
                tmp_file_path,
                # max_num_pages=cap_pages_at,
                page_range=(1, cap_pages_at),
            )
        else:
            logger.info(
                "Converting without page cap: path=%s ocr_bitmaps=%s bitmap_threshold=%s",
                tmp_file_path,
                ocr_bitmaps,
                effective_threshold,
            )
            result = converter.convert(tmp_file_path)
        markdown_content = result.document.export_to_markdown()
        pages = len(result.document.pages)
        metadata = {
            "ocr_bitmaps": ocr_bitmaps,
            "bitmap_threshold": effective_threshold,
            "cap_pages_at": cap_pages_at,
            "use_vlm": use_vlm,
            "vlm_model": vlm_model or None,
            "system_prompt": system_prompt or None,
        }
        return JSONResponse(
            content={
                "markdown": markdown_content,
                "pages": pages,
                "model_used": "docling-modal",
                "metadata": metadata,
            }
        )
    except Exception as e:
        logger.exception(
            "Docling conversion failed (cap_pages_at=%s): %s",
            cap_pages_at,
            e,
        )

        if Path(tmp_file_path).suffix.lower() == ".pdf":
            logger.warning("Falling back to Mistral")
            return await convert_with_mistral(
                tmp_file_path,
                f"Docling internal error ({str(e)})",
            )
        else:
            logger.warning("Non-PDF file; falling back to Mistral not possible")

            raise HTTPException(
                status_code=400,
                detail=f"Non-PDF file; falling back to Mistral not possible: {str(e)}",
            )


@app.function(
    image=docker_image,
    gpu="T4:1",
    secrets=[modal.Secret.from_dotenv()],
    timeout=900,
    max_containers=MODAL_CONTAINERS,
)
@modal.concurrent(max_inputs=MAX_INPUTS)
@modal.fastapi_endpoint(method="POST")
async def upload_markdown(
    file: UploadFile = File(...),
    cap_pages_at: int | None = None,
    ocr_bitmaps: bool = False,
    bitmap_threshold: float | None = None,
    use_vlm: bool = False,
    vlm_model: str | None = None,
    system_prompt: str | None = None,
):

    if file is None:
        raise HTTPException(status_code=400, detail="No file provided")

    temp_file = None
    try:
        suffix = Path(file.filename).suffix if file.filename else ".pdf"
        if not suffix:
            suffix = ".pdf"

        logger.info(
            "Received file for conversion: name=%s, suffix=%s, cap_pages_at=%s, ocr_bitmaps=%s, bitmap_threshold=%s, use_vlm=%s, vlm_model=%s",
            file.filename,
            suffix,
            cap_pages_at,
            ocr_bitmaps,
            bitmap_threshold
            if bitmap_threshold is not None
            else settings.BITMAP_THRESHOLD_DEFAULT,
            use_vlm,
            vlm_model,
        )
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        file_contents = await file.read()
        temp_file.write(file_contents)
        temp_file.close()

        return await process_document(
            temp_file.name,
            cap_pages_at=cap_pages_at,
            ocr_bitmaps=ocr_bitmaps,
            bitmap_threshold=bitmap_threshold,
            use_vlm=use_vlm,
            vlm_model=vlm_model,
            system_prompt=system_prompt,
        )
    except Exception as e:
        if isinstance(e, HTTPException):
            raise
        logger.exception("Error processing uploaded document: %s", e)
        status_code = getattr(e, "status_code", 500) or 500
        raise HTTPException(
            status_code=status_code, detail=f"Error processing document: {str(e)}"
        )
    finally:
        if temp_file:
            try:
                os.unlink(temp_file.name)
            except:
                pass


@app.function(
    image=docker_image,
    secrets=[modal.Secret.from_dotenv()],
    timeout=60,
    max_containers=1,
)
@modal.fastapi_endpoint(method="GET")
async def status():
    """Lightweight health endpoint to confirm the Modal app is running."""
    return JSONResponse(
        content={"status": "ok", "maxcontainers": MODAL_CONTAINERS / MAX_INPUTS}
    )


if __name__ == "__main__":
    with modal.enable_remote_debugging():
        with app.run():
            upload_markdown.remote()
