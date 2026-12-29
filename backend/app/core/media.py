"""Image magic-byte validation and lossless server-side metadata (EXIF/XMP/IPTC) stripping.

Strips embedded GPS coordinates, camera serial numbers, and text comments from JPEG, PNG,
and WebP uploads without decoding full pixel buffers (zero DecompressionBomb exposure).
"""

import struct

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}

# PNG ancillary chunks that may carry GPS, timestamps, author info, or arbitrary text
_PNG_METADATA_CHUNKS = {
    b"eXIf",
    b"tEXt",
    b"zTXt",
    b"iTXt",
    b"tIME",
    b"pCAL",
    b"sCAL",
    b"oFFs",
    b"fRAc",
    b"gIFg",
    b"gIFt",
    b"gIFx",
}

# JPEG markers that carry EXIF, XMP, IPTC, Photoshop, or comment metadata
# Keep APP0 (0xE0 JFIF) and APP2 (0xE2 ICC color profile); strip APP1 (EXIF/XMP), APP3-APP15, and COM (0xFE).
_JPEG_STRIP_MARKERS = {0xE1, *range(0xE3, 0xF0), 0xFE}


def validate_image_bytes(data: bytes, ext: str) -> bool:
    """Validate that binary payload starts with genuine magic bytes matching its extension."""
    if not data or len(data) < 12:
        return False
    ext_lower = ext.lower()
    if ext_lower in (".jpg", ".jpeg") and data.startswith(b"\xff\xd8\xff"):
        return True
    if ext_lower == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if ext_lower == ".webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return True
    return False


def _strip_jpeg_metadata(data: bytes) -> bytes:
    """Losslessly strip EXIF/XMP/IPTC/COM segments from a JPEG stream."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return data

    out = bytearray(b"\xff\xd8")
    pos = 2
    n = len(data)
    stripped_any = False

    while pos < n:
        # Locate next 0xFF marker prefix (skip fill bytes)
        if data[pos] != 0xFF:
            return data
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1

        # End of Image
        if marker == 0xD9:
            out.extend(b"\xff\xd9")
            return bytes(out) if stripped_any else data

        # Start of Scan: copy marker and all remaining entropy-coded image data verbatim
        if marker == 0xDA:
            out.append(0xFF)
            out.append(marker)
            out.extend(data[pos:])
            return bytes(out) if stripped_any else data

        # Standalone markers without length field (RST0..RST7, TEM, SOI)
        if marker == 0x01 or (0xD0 <= marker <= 0xD8):
            out.append(0xFF)
            out.append(marker)
            continue

        # Length-prefixed segment
        if pos + 2 > n:
            return data
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            # Truncated/synthetic payload; if we already stripped metadata return cleaned prefix + rest
            if stripped_any:
                out.append(0xFF)
                out.append(marker)
                out.extend(data[pos:])
                return bytes(out)
            return data

        if marker in _JPEG_STRIP_MARKERS:
            stripped_any = True
        else:
            out.append(0xFF)
            out.append(marker)
            out.extend(data[pos : pos + seg_len])
        pos += seg_len

    return bytes(out) if stripped_any else data


def _strip_png_metadata(data: bytes) -> bytes:
    """Losslessly remove eXIf/tEXt/iTXt/zTXt/tIME metadata chunks from a PNG stream."""
    sig = b"\x89PNG\r\n\x1a\n"
    if len(data) < 16 or not data.startswith(sig):
        return data

    out = bytearray(sig)
    pos = 8
    n = len(data)
    stripped_any = False
    saw_valid_chunk = False

    while pos + 12 <= n:
        chunk_len = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk_type = data[pos + 4 : pos + 8]
        chunk_end = pos + 12 + chunk_len
        if chunk_end > n or not all(65 <= b <= 90 or 97 <= b <= 122 for b in chunk_type):
            return bytes(out) if (stripped_any and saw_valid_chunk) else data

        saw_valid_chunk = True
        if chunk_type in _PNG_METADATA_CHUNKS:
            stripped_any = True
        else:
            out.extend(data[pos:chunk_end])
        pos = chunk_end
        if chunk_type == b"IEND":
            break

    return bytes(out) if stripped_any else data


def _strip_webp_metadata(data: bytes) -> bytes:
    """Losslessly strip EXIF and XMP RIFF chunks from a WebP container."""
    if len(data) < 16 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return data

    pos = 12
    n = len(data)
    chunks: list[tuple[bytes, bytes]] = []
    stripped_any = False

    while pos + 8 <= n:
        fourcc = data[pos : pos + 4]
        chunk_size = struct.unpack("<I", data[pos + 4 : pos + 8])[0]
        padded_size = chunk_size + (chunk_size & 1)
        payload_start = pos + 8
        payload_end = payload_start + chunk_size
        next_pos = payload_start + padded_size
        if payload_end > n:
            return data

        if fourcc in (b"EXIF", b"XMP "):
            stripped_any = True
        else:
            payload = data[payload_start:payload_end]
            chunks.append((fourcc, payload))
        pos = next_pos

    if not stripped_any:
        return data

    body = bytearray(b"WEBP")
    for fourcc, payload in chunks:
        if fourcc == b"VP8X" and len(payload) >= 10:
            vp8x = bytearray(payload)
            # Clear EXIF (bit 3 = 0x08) and XMP (bit 2 = 0x04) feature flags
            vp8x[0] &= ~0x0C
            payload = bytes(vp8x)
        body.extend(fourcc)
        body.extend(struct.pack("<I", len(payload)))
        body.extend(payload)
        if len(payload) & 1:
            body.append(0)

    return b"RIFF" + struct.pack("<I", len(body)) + bytes(body)


def strip_image_metadata(data: bytes, ext: str) -> bytes:
    """Remove EXIF, GPS, XMP, IPTC, and text comment metadata from supported image formats."""
    ext_lower = ext.lower()
    if ext_lower in (".jpg", ".jpeg"):
        return _strip_jpeg_metadata(data)
    if ext_lower == ".png":
        return _strip_png_metadata(data)
    if ext_lower == ".webp":
        return _strip_webp_metadata(data)
    return data
