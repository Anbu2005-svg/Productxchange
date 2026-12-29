"""Application-layer AES-256-GCM encryption for private chat voice notes.

Envelope format:
  PXVN1\x01 (6 bytes magic + key-version) || 12-byte CSPRNG nonce || AES-256-GCM ciphertext || 16-byte tag

AAD binds every encrypted clip to (conversation_id, message_id) so ciphertext cannot be
transplanted across messages or conversations, even with direct database write access.
"""

import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.config import settings
from app.core.media import validate_audio_bytes

VOICE_ENVELOPE_PREFIX = b"PXVN1\x01"
_NONCE_LEN = 12
_TAG_LEN = 16
_MIN_ENVELOPE_LEN = len(VOICE_ENVELOPE_PREFIX) + _NONCE_LEN + _TAG_LEN
_HKDF_SALT = b"productxchange-voice-encryption-salt-v1"
_PRIMARY_HKDF_INFO = b"px-voice-note-aes256gcm-v1"
_FALLBACK_HKDF_INFO = b"px-voice-note-jwt-fallback-aes256gcm-v1"


def _derive_key_material(raw_secret: str, info: bytes) -> bytes:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=info,
    )
    return hkdf.derive(raw_secret.encode("utf-8"))


def _derive_voice_key() -> bytes:
    """Derive a 256-bit AES key via HKDF-SHA256 from VOICE_ENCRYPTION_KEY (or domain-separated JWT_SECRET fallback)."""
    dedicated = (settings.VOICE_ENCRYPTION_KEY or "").strip()
    if dedicated:
        return _derive_key_material(dedicated, _PRIMARY_HKDF_INFO)
    return _derive_key_material(settings.JWT_SECRET, _FALLBACK_HKDF_INFO)


def _normalize_old_keys() -> list[str]:
    raw = settings.VOICE_ENCRYPTION_OLD_KEYS
    if isinstance(raw, str):
        return [k.strip() for k in raw.split(",") if k.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(k).strip() for k in raw if str(k).strip()]
    return []


def _iter_decryption_keys() -> list[bytes]:
    """Return active encryption key first, followed by any configured previous rotation keys."""
    keys: list[bytes] = [_derive_voice_key()]
    for old_secret in _normalize_old_keys():
        # Try both primary and JWT-fallback HKDF contexts so rotating either a dedicated key
        # or migrating from the legacy JWT_SECRET fallback works transparently.
        for info in (_PRIMARY_HKDF_INFO, _FALLBACK_HKDF_INFO):
            derived = _derive_key_material(old_secret, info)
            if derived not in keys:
                keys.append(derived)
    return keys


def _build_aad(conversation_id: int, message_id: int) -> bytes:
    return f"px-voice-v1:{conversation_id}:{message_id}".encode("utf-8")


def is_encrypted_voice_bytes(data: bytes) -> bool:
    return bool(data) and data.startswith(VOICE_ENVELOPE_PREFIX) and len(data) >= _MIN_ENVELOPE_LEN


def encrypt_voice_bytes(plaintext: bytes, conversation_id: int, message_id: int) -> bytes:
    """Encrypt audio bytes using AES-256-GCM with a unique random nonce and conversation/message AAD."""
    if not plaintext:
        raise ValueError("Cannot encrypt empty voice payload")
    nonce = secrets.token_bytes(_NONCE_LEN)
    aesgcm = AESGCM(_derive_voice_key())
    aad = _build_aad(conversation_id, message_id)
    ciphertext = aesgcm.encrypt(nonce, plaintext, aad)
    return VOICE_ENVELOPE_PREFIX + nonce + ciphertext


def decrypt_voice_bytes(
    stored: bytes,
    conversation_id: int,
    message_id: int,
    expected_mime: str,
) -> bytes:
    """Decrypt a versioned voice-note envelope and fail closed on tampering, wrong key, or AAD mismatch."""
    if not stored:
        raise ValueError("Stored voice payload is empty")

    if stored.startswith(VOICE_ENVELOPE_PREFIX):
        if len(stored) < _MIN_ENVELOPE_LEN:
            raise ValueError("Truncated encrypted voice envelope")
        offset = len(VOICE_ENVELOPE_PREFIX)
        nonce = stored[offset : offset + _NONCE_LEN]
        ciphertext = stored[offset + _NONCE_LEN :]
        aad = _build_aad(conversation_id, message_id)
        for key in _iter_decryption_keys():
            try:
                return AESGCM(key).decrypt(nonce, ciphertext, aad)
            except InvalidTag:
                continue
        raise ValueError("Voice message authentication failed")

    # Backwards-compatibility guard for any legacy unencrypted clip: still require genuine allowlisted audio bytes
    if validate_audio_bytes(stored, expected_mime) != expected_mime:
        raise ValueError("Legacy voice payload failed content validation")
    return stored


def reencrypt_voice_notes(db) -> int:
    """Encrypt any legacy plaintext voice notes and re-encrypt clips using rotated old keys under the active key."""
    from app.models.message import VoiceNote

    active_key = _derive_voice_key()
    updated = 0
    rows = db.query(VoiceNote).all()
    for vn in rows:
        raw = bytes(vn.audio_bytes or b"")
        if not raw:
            continue
        needs_reencrypt = not is_encrypted_voice_bytes(raw)
        if not needs_reencrypt:
            offset = len(VOICE_ENVELOPE_PREFIX)
            nonce = raw[offset : offset + _NONCE_LEN]
            ciphertext = raw[offset + _NONCE_LEN :]
            aad = _build_aad(vn.conversation_id, vn.message_id)
            try:
                AESGCM(active_key).decrypt(nonce, ciphertext, aad)
            except InvalidTag:
                needs_reencrypt = True
        if needs_reencrypt:
            plaintext = decrypt_voice_bytes(raw, vn.conversation_id, vn.message_id, vn.content_type)
            vn.audio_bytes = encrypt_voice_bytes(plaintext, vn.conversation_id, vn.message_id)
            updated += 1
    if updated:
        db.commit()
    return updated
