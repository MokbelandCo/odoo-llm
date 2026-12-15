"""Safe image detection, validation, and HEIC/HEIF normalization for LLM chat.

Original ir.attachment records are never overwritten; normalized JPEG/PNG
representations are returned in memory and cached by (attachment_id, checksum)
in a bounded LRU cache.
"""

import base64
from collections import OrderedDict
import io
import logging
import threading

from PIL import Image, ImageOps, UnidentifiedImageError

from .llm_media_capabilities import DEFAULT_MAX_IMAGE_BYTES

_logger = logging.getLogger(__name__)

STANDARD_IMAGE_MIMETYPES = (
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
)

HEIF_IMAGE_MIMETYPES = (
    "image/heic",
    "image/heif",
    "image/heic-sequence",
    "image/heif-sequence",
)

ALL_SUPPORTED_IMAGE_MIMETYPES = STANDARD_IMAGE_MIMETYPES + HEIF_IMAGE_MIMETYPES

IMAGE_MAGIC_BYTES = {
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
    b"GIF87a": "image/gif",
    b"GIF89a": "image/gif",
    b"RIFF": "image/webp",  # RIFF....WEBP
}

HEIF_FTYP_BRANDS = frozenset({
    b"heic",
    b"heix",
    b"hevc",
    b"hevx",
    b"heim",
    b"heis",
    b"hevm",
    b"hevs",
    b"mif1",
    b"msf1",
})

# Decompression bomb and output dimension bounds
MAX_IMAGE_PIXELS = 25_000_000
MAX_NORMALIZED_DIMENSION = 4096
_CACHE_MAX_ENTRIES = 64

_cache_lock = threading.Lock()
_normalized_cache = OrderedDict()
_heif_registered = False


def _ensure_heif_opener():
    """Register pillow-heif opener lazily if available. Returns True when ready."""
    global _heif_registered
    if _heif_registered:
        return True
    try:
        import pillow_heif  # noqa: PLC0415

        pillow_heif.register_heif_opener()
        _heif_registered = True
        return True
    except ImportError:
        return False


def detect_image_mimetype(raw_bytes):
    """Detect the actual image mimetype from magic bytes (including HEIC/HEIF)."""
    if not raw_bytes:
        return None
    for magic, mimetype in IMAGE_MAGIC_BYTES.items():
        if raw_bytes.startswith(magic):
            if magic == b"RIFF":
                if len(raw_bytes) >= 12 and raw_bytes[8:12] == b"WEBP":
                    return "image/webp"
                continue
            return mimetype
    # ISO BMFF ftyp box for HEIC / HEIF
    if len(raw_bytes) >= 12 and raw_bytes[4:8] == b"ftyp":
        major_brand = raw_bytes[8:12]
        if major_brand in HEIF_FTYP_BRANDS:
            return "image/heic" if major_brand.startswith(b"hei") or major_brand.startswith(b"hev") else "image/heif"
        # Check compatible brands within the ftyp box (capped at 64 bytes)
        box_size = int.from_bytes(raw_bytes[:4], "big")
        scan_end = min(len(raw_bytes), max(16, min(box_size, 64)))
        for pos in range(16, scan_end - 3, 4):
            brand = raw_bytes[pos:pos + 4]
            if brand in HEIF_FTYP_BRANDS:
                return "image/heic" if brand.startswith(b"hei") or brand.startswith(b"hev") else "image/heif"
    return None


def _cache_get(key):
    if not key:
        return None
    with _cache_lock:
        entry = _normalized_cache.get(key)
        if entry is not None:
            _normalized_cache.move_to_end(key)
            return dict(entry)
    return None


def _cache_put(key, value):
    if not key:
        return
    with _cache_lock:
        _normalized_cache[key] = dict(value)
        _normalized_cache.move_to_end(key)
        while len(_normalized_cache) > _CACHE_MAX_ENTRIES:
            _normalized_cache.popitem(last=False)


def clear_image_normalization_cache():
    """Clear the in-memory normalized image cache (useful in tests)."""
    with _cache_lock:
        _normalized_cache.clear()


def _has_alpha(img):
    return img.mode in ("RGBA", "LA", "PA") or (
        img.mode == "P" and "transparency" in img.info
    )


def prepare_image_bytes(
    raw_bytes,
    stored_mimetype=None,
    max_bytes=DEFAULT_MAX_IMAGE_BYTES,
    max_pixels=MAX_IMAGE_PIXELS,
    cache_key=None,
):
    """Validate and (when HEIC/HEIF) safely normalize image bytes for LLM providers.

    Returns a dict:
      - Ready: {status: 'ready', mimetype, data (base64 str), normalized (bool),
                original_mimetype, width, height, byte_size}
      - Error: {status: 'error', error_code, reason}
    """
    max_bytes = max_bytes or DEFAULT_MAX_IMAGE_BYTES
    full_cache_key = (cache_key, int(max_bytes), int(max_pixels)) if cache_key else None
    cached = _cache_get(full_cache_key)
    if cached is not None:
        return cached

    if not raw_bytes:
        return {
            "status": "error",
            "error_code": "empty",
            "reason": "Image file is empty.",
        }

    if len(raw_bytes) > max_bytes:
        return {
            "status": "error",
            "error_code": "too_large",
            "reason": "Image exceeds maximum allowed size (%d bytes)." % max_bytes,
        }

    stored = (stored_mimetype or "").lower().split(";")[0].strip()
    detected = detect_image_mimetype(raw_bytes)

    if detected in HEIF_IMAGE_MIMETYPES:
        result = _decode_and_normalize_heif(
            raw_bytes,
            detected_mimetype=detected,
            max_bytes=max_bytes,
            max_pixels=max_pixels,
        )
    elif detected in STANDARD_IMAGE_MIMETYPES:
        result = _validate_standard_image(
            raw_bytes,
            detected_mimetype=detected,
            max_pixels=max_pixels,
        )
    elif stored in ALL_SUPPORTED_IMAGE_MIMETYPES:
        result = {
            "status": "error",
            "error_code": "invalid_signature",
            "reason": "Image file has an invalid or corrupt image signature.",
        }
    elif stored.startswith("image/"):
        result = {
            "status": "error",
            "error_code": "unsupported_image_format",
            "reason": "Unsupported image format (%s). Supported formats: JPEG, PNG, GIF, WebP, HEIC/HEIF." % stored,
        }
    else:
        result = {
            "status": "error",
            "error_code": "not_an_image",
            "reason": "File is not a supported image.",
        }

    if result.get("status") == "ready" and full_cache_key:
        _cache_put(full_cache_key, result)
    return result


def _validate_standard_image(raw_bytes, detected_mimetype, max_pixels=MAX_IMAGE_PIXELS):
    """Verify a PNG/JPEG/GIF/WebP actually decodes within pixel bounds."""
    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            width, height = img.size
            if width <= 0 or height <= 0 or (width * height) > max_pixels:
                return {
                    "status": "error",
                    "error_code": "too_many_pixels",
                    "reason": "Image dimensions exceed maximum allowed pixel limit.",
                }
            img.load()
    except Image.DecompressionBombError:
        return {
            "status": "error",
            "error_code": "decompression_bomb",
            "reason": "Image exceeds safe decompression pixel bounds.",
        }
    except (UnidentifiedImageError, OSError, ValueError):
        return {
            "status": "error",
            "error_code": "corrupt_image",
            "reason": "Image file is corrupt and could not be decoded.",
        }
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max

    return {
        "status": "ready",
        "mimetype": detected_mimetype,
        "original_mimetype": detected_mimetype,
        "data": base64.b64encode(raw_bytes).decode("ascii"),
        "normalized": False,
        "width": width,
        "height": height,
        "byte_size": len(raw_bytes),
    }


def _decode_and_normalize_heif(
    raw_bytes,
    detected_mimetype,
    max_bytes=DEFAULT_MAX_IMAGE_BYTES,
    max_pixels=MAX_IMAGE_PIXELS,
):
    """Safely decode HEIC/HEIF with EXIF orientation and encode as JPEG or PNG."""
    if not _ensure_heif_opener():
        return {
            "status": "error",
            "error_code": "decoder_unavailable",
            "reason": "HEIC/HEIF image decoding is not available on this server (pillow-heif is not installed).",
        }

    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(io.BytesIO(raw_bytes)) as raw_img:
            width, height = raw_img.size
            if width <= 0 or height <= 0 or (width * height) > max_pixels:
                return {
                    "status": "error",
                    "error_code": "too_many_pixels",
                    "reason": "HEIC/HEIF image dimensions exceed maximum allowed pixel limit.",
                }
            raw_img.load()
            img = ImageOps.exif_transpose(raw_img)
            if max(img.size) > MAX_NORMALIZED_DIMENSION:
                img.thumbnail(
                    (MAX_NORMALIZED_DIMENSION, MAX_NORMALIZED_DIMENSION),
                    Image.Resampling.LANCZOS,
                )
            out_buf = io.BytesIO()
            if _has_alpha(img):
                out_mime = "image/png"
                img.convert("RGBA").save(out_buf, format="PNG", optimize=True)
            else:
                out_mime = "image/jpeg"
                img.convert("RGB").save(out_buf, format="JPEG", quality=88, optimize=True)
            out_bytes = out_buf.getvalue()
            out_width, out_height = img.size
    except Image.DecompressionBombError:
        return {
            "status": "error",
            "error_code": "decompression_bomb",
            "reason": "HEIC/HEIF image exceeds safe decompression pixel bounds.",
        }
    except (UnidentifiedImageError, OSError, ValueError):
        return {
            "status": "error",
            "error_code": "corrupt_heif",
            "reason": "HEIC/HEIF image is corrupt and could not be decoded.",
        }
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max

    if not out_bytes or len(out_bytes) > max_bytes:
        return {
            "status": "error",
            "error_code": "normalized_too_large",
            "reason": "Converted HEIC/HEIF image exceeds maximum allowed size.",
        }

    verified_mime = detect_image_mimetype(out_bytes)
    if verified_mime != out_mime:
        return {
            "status": "error",
            "error_code": "normalization_failed",
            "reason": "Converted HEIC/HEIF output failed signature verification.",
        }

    return {
        "status": "ready",
        "mimetype": out_mime,
        "original_mimetype": detected_mimetype,
        "data": base64.b64encode(out_bytes).decode("ascii"),
        "normalized": True,
        "width": out_width,
        "height": out_height,
        "byte_size": len(out_bytes),
    }
