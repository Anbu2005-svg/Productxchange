"""Security, ACL, streaming, GDPR, and migration tests for private chat voice messages."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

from app.core.config import settings
from app.core.media import MAX_VOICE_NOTE_BYTES, validate_audio_bytes
from app.core.voice_crypto import VOICE_ENVELOPE_PREFIX, decrypt_voice_bytes, encrypt_voice_bytes, is_encrypted_voice_bytes
from app.models.message import VoiceNote


def _make_webm(size: int = 128) -> bytes:
    header = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\xf7\x81\x01\x42\xf2\x81\x04\x42\xf3\x81\x08\x42\x82\x84webm"
    return header + b"\x00" * max(0, size - len(header))


def _make_ogg_opus(size: int = 128) -> bytes:
    header = b"OggS\x00\x02" + b"\x00" * 22 + b"OpusHead\x01\x01\x38\x01\x80\xbb\x00\x00"
    return header + b"\x00" * max(0, size - len(header))


def _make_m4a(size: int = 128) -> bytes:
    header = b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00M4A mp42isom"
    return header + b"\x00" * max(0, size - len(header))


def _make_mp3(size: int = 128) -> bytes:
    header = b"ID3\x04\x00\x00\x00\x00\x00\x10" + b"\xff\xfb\x90\x00"
    return header + b"\x00" * max(0, size - len(header))


def _start_convo(client, auth_headers, other_id: int) -> int:
    res = client.post(f"/chat/conversations/start?other_user_id={other_id}", headers=auth_headers)
    assert res.status_code == 200, res.text
    return res.json()["conversation_id"]


def test_validate_audio_bytes_allows_real_containers_and_blocks_spoofs():
    assert validate_audio_bytes(_make_webm(), "audio/webm;codecs=opus") == "audio/webm"
    assert validate_audio_bytes(_make_ogg_opus(), "audio/ogg;codecs=opus") == "audio/ogg"
    assert validate_audio_bytes(_make_m4a(), "audio/mp4") == "audio/mp4"
    assert validate_audio_bytes(_make_mp3(), "audio/mpeg") == "audio/mpeg"

    # Spoofed/malicious inputs must be rejected
    html_payload = b"<html><script>alert(1)</script></html>" + b" " * 40
    mkv_header = b"\x1a\x45\xdf\xa3\x9f\x42\x82\x88matroska" + b"\x00" * 64
    assert validate_audio_bytes(html_payload, "audio/webm") is None
    assert validate_audio_bytes(mkv_header, "audio/webm") is None
    assert validate_audio_bytes(_make_webm(), "text/html") is None
    assert validate_audio_bytes(_make_webm(), "audio/wav") is None
    assert validate_audio_bytes(b"short", "audio/webm") is None
    assert validate_audio_bytes(_make_webm(MAX_VOICE_NOTE_BYTES + 1), "audio/webm") is None


def test_voice_note_upload_stream_range_and_security_headers(
    client, db, user_a, user_b, auth_headers_a, auth_headers_b
):
    cid = _start_convo(client, auth_headers_a, user_b.id)
    audio_bytes = _make_webm(256)

    up = client.post(
        f"/chat/conversations/{cid}/voice",
        headers=auth_headers_a,
        files={"file": ("voice.webm", audio_bytes, "audio/webm;codecs=opus")},
        data={"duration_seconds": "14"},
    )
    assert up.status_code == 200, up.text
    msg = up.json()
    assert msg["content"] == "Voice message (0:14)"
    assert "audio_bytes" not in msg
    assert "audio_bytes" not in msg["voice_note"]
    vn_id = msg["voice_note"]["id"]
    assert msg["voice_note"]["content_type"] == "audio/webm"
    assert msg["voice_note"]["duration_seconds"] == 14
    assert msg["voice_note"]["size_bytes"] == len(audio_bytes)

    # Messages listing attaches metadata without binary blobs; inbox shows clean label
    msgs = client.get(f"/chat/conversations/{cid}/messages", headers=auth_headers_b).json()
    assert len(msgs) == 1 and msgs[0]["voice_note"]["id"] == vn_id
    assert "audio_bytes" not in msgs[0]["voice_note"]
    inbox = client.get("/chat/inbox", headers=auth_headers_b).json()
    assert inbox[0]["last_message"]["content"] == "Voice message (0:14)"

    # Full stream playback succeeds for participant with strict security headers
    play = client.get(
        f"/chat/conversations/{cid}/voice/{vn_id}",
        headers={**auth_headers_b, "Sec-Fetch-Dest": "audio"},
    )
    assert play.status_code == 200
    assert play.content == audio_bytes
    assert play.headers["content-type"] == "audio/webm"
    assert play.headers["cache-control"] == "private, no-store"
    assert play.headers["x-content-type-options"] == "nosniff"
    assert play.headers["cross-origin-resource-policy"] == "same-origin"
    assert play.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert play.headers["accept-ranges"] == "bytes"
    assert play.headers["content-disposition"] == 'inline; filename="voice-note.webm"'

    # Verify stored DB payload is AES-256-GCM ciphertext (never raw WebM plaintext)
    stored_vn = db.query(VoiceNote).filter_by(id=vn_id).one()
    stored_raw = bytes(stored_vn.audio_bytes)
    assert is_encrypted_voice_bytes(stored_raw)
    assert stored_raw.startswith(VOICE_ENVELOPE_PREFIX)
    assert stored_raw != audio_bytes
    assert b"webm" not in stored_raw[:64].lower()

    # HTTP Range 206 seeking & 416 invalid range
    part = client.get(
        f"/chat/conversations/{cid}/voice/{vn_id}",
        headers={**auth_headers_b, "Range": "bytes=0-15"},
    )
    assert part.status_code == 206
    assert part.content == audio_bytes[:16]
    assert part.headers["content-range"] == f"bytes 0-15/{len(audio_bytes)}"

    bad_range = client.get(
        f"/chat/conversations/{cid}/voice/{vn_id}",
        headers={**auth_headers_b, "Range": "bytes=99999-100000"},
    )
    assert bad_range.status_code == 416


def test_voice_note_acl_idor_block_spoof_size_and_rate_limits(
    client, db, user_a, user_b, admin_user, auth_headers_a, auth_headers_b, auth_headers_admin
):
    cid = _start_convo(client, auth_headers_a, user_b.id)
    other_cid = _start_convo(client, auth_headers_a, admin_user.id)

    # Reject spoofed HTML and out-of-range duration and oversized payloads
    assert (
        client.post(
            f"/chat/conversations/{cid}/voice",
            headers=auth_headers_a,
            files={"file": ("evil.webm", b"<html><script>alert(1)</script></html>" + b"x" * 64, "audio/webm")},
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/chat/conversations/{cid}/voice",
            headers=auth_headers_a,
            files={"file": ("voice.webm", _make_webm(), "audio/webm")},
            data={"duration_seconds": "121"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/chat/conversations/{cid}/voice",
            headers=auth_headers_a,
            files={"file": ("big.webm", _make_webm(MAX_VOICE_NOTE_BYTES + 10), "audio/webm")},
        ).status_code
        == 413
    )

    # Valid upload -> check unauth 401, outsider 403, cross-convo IDOR 404
    up = client.post(
        f"/chat/conversations/{cid}/voice",
        headers=auth_headers_a,
        files={"file": ("voice.ogg", _make_ogg_opus(), "audio/ogg;codecs=opus")},
        data={"duration_seconds": "5"},
    )
    assert up.status_code == 200
    vn_id = up.json()["voice_note"]["id"]

    assert client.get(f"/chat/conversations/{cid}/voice/{vn_id}").status_code == 401
    assert client.get(f"/chat/conversations/{cid}/voice/{vn_id}", headers=auth_headers_admin).status_code == 403
    assert (
        client.post(
            f"/chat/conversations/{cid}/voice",
            headers=auth_headers_admin,
            files={"file": ("voice.webm", _make_webm(), "audio/webm")},
        ).status_code
        == 403
    )
    assert client.get(f"/chat/conversations/{other_cid}/voice/{vn_id}", headers=auth_headers_a).status_code == 404

    # Blocking cuts off both playback and new voice uploads
    assert client.post(f"/users/{user_a.id}/block", headers=auth_headers_b).status_code == 200
    assert client.get(f"/chat/conversations/{cid}/voice/{vn_id}", headers=auth_headers_b).status_code == 403
    assert (
        client.post(
            f"/chat/conversations/{cid}/voice",
            headers=auth_headers_a,
            files={"file": ("voice.webm", _make_webm(), "audio/webm")},
        ).status_code
        == 403
    )
    assert client.delete(f"/users/{user_a.id}/block", headers=auth_headers_b).status_code == 200

    # 10/min per-user rate limit rejects burst uploads (3 invalid + 1 valid + 6 more? test fresh bucket via user_b)
    for idx in range(10):
        r = client.post(
            f"/chat/conversations/{cid}/voice",
            headers=auth_headers_b,
            files={"file": (f"v{idx}.m4a", _make_m4a(), "audio/mp4")},
        )
        assert r.status_code == 200, r.text
    r_limited = client.post(
        f"/chat/conversations/{cid}/voice",
        headers=auth_headers_b,
        files={"file": ("v10.m4a", _make_m4a(), "audio/mp4")},
    )
    assert r_limited.status_code == 429


def test_voice_note_gdpr_export_and_erasure(client, db, user_a, user_b, auth_headers_a, auth_headers_b):
    cid = _start_convo(client, auth_headers_a, user_b.id)
    up = client.post(
        f"/chat/conversations/{cid}/voice",
        headers=auth_headers_a,
        files={"file": ("voice.mp3", _make_mp3(), "audio/mpeg")},
        data={"duration_seconds": "9"},
    )
    assert up.status_code == 200
    vn_id = up.json()["voice_note"]["id"]

    export = client.get("/auth/me/export", headers=auth_headers_a).json()
    assert len(export["voice_notes_sent"]) == 1
    assert export["voice_notes_sent"][0]["id"] == vn_id
    assert "audio_bytes" not in export["voice_notes_sent"][0]

    assert client.delete("/auth/me", headers=auth_headers_a).status_code == 200
    assert db.query(VoiceNote).filter_by(id=vn_id).first() is None
    # User B can no longer play deleted user A's voice note
    assert client.get(f"/chat/conversations/{cid}/voice/{vn_id}", headers=auth_headers_b).status_code == 404


def test_migration_0008_voice_notes_rls_and_revokes(monkeypatch):
    mig_path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0008_voice_notes.py"
    spec = importlib.util.spec_from_file_location("mig_0008", mig_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    executed: list[str] = []

    class FakeInspector:
        def get_table_names(self):
            return []

    class FakeOp:
        def get_context(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def get_bind(self):
            return object()

        def create_table(self, name, *args, **kwargs):
            executed.append(f"CREATE TABLE {name}")

        def create_index(self, name, table, cols):
            executed.append(f"CREATE INDEX {name} ON {table}")

        def execute(self, sql):
            executed.append(str(sql))

    monkeypatch.setattr(mod, "op", FakeOp())
    monkeypatch.setattr(mod.sa, "inspect", lambda bind: FakeInspector())
    mod.upgrade()
    joined = "\n".join(executed)
    assert "CREATE TABLE voice_notes" in joined
    assert "ALTER TABLE public.voice_notes ENABLE ROW LEVEL SECURITY" in joined
    assert "REVOKE ALL ON TABLE public.voice_notes FROM PUBLIC" in joined
    assert "ARRAY['anon', 'authenticated']" in joined
    assert mod.down_revision == "0007"


def test_voice_note_aes256gcm_unique_nonces_aad_tamper_and_key_rotation(
    client, db, user_a, user_b, auth_headers_a, auth_headers_b, monkeypatch
):
    import pytest

    monkeypatch.setattr(settings, "VOICE_ENCRYPTION_KEY", "unit-test-dedicated-voice-key-32bytes-minimum-xyz")
    plaintext = _make_webm(180)
    ct1 = encrypt_voice_bytes(plaintext, conversation_id=10, message_id=20)
    ct2 = encrypt_voice_bytes(plaintext, conversation_id=10, message_id=20)
    # Unique random 12-byte nonce ensures identical clips never produce identical ciphertext
    assert ct1 != ct2
    assert decrypt_voice_bytes(ct1, 10, 20, "audio/webm") == plaintext

    # AAD binds ciphertext to exact (conversation_id, message_id)
    with pytest.raises(ValueError):
        decrypt_voice_bytes(ct1, 99, 20, "audio/webm")
    with pytest.raises(ValueError):
        decrypt_voice_bytes(ct1, 10, 99, "audio/webm")

    # Any 1-bit tamper in ciphertext/tag/nonce fails closed
    tampered = bytearray(ct1)
    tampered[-1] ^= 0x01
    with pytest.raises(ValueError):
        decrypt_voice_bytes(bytes(tampered), 10, 20, "audio/webm")

    # Truncated envelope fails closed
    with pytest.raises(ValueError):
        decrypt_voice_bytes(VOICE_ENVELOPE_PREFIX + b"\x00" * 10, 10, 20, "audio/webm")

    # Wrong key fails closed
    monkeypatch.setattr(settings, "VOICE_ENCRYPTION_KEY", "different-voice-key-32bytes-minimum-abcdef123456")
    with pytest.raises(ValueError):
        decrypt_voice_bytes(ct1, 10, 20, "audio/webm")

    # Malicious non-encrypted HTML stored in DB fails closed
    with pytest.raises(ValueError):
        decrypt_voice_bytes(b"<html><script>alert(1)</script></html>" + b"x" * 40, 10, 20, "audio/webm")

    # End-to-end API returns clean generic 500 if stored ciphertext is tampered in DB
    cid = _start_convo(client, auth_headers_a, user_b.id)
    up = client.post(
        f"/chat/conversations/{cid}/voice",
        headers=auth_headers_a,
        files={"file": ("voice.webm", plaintext, "audio/webm")},
        data={"duration_seconds": "6"},
    )
    assert up.status_code == 200
    vn_id = up.json()["voice_note"]["id"]
    vn = db.query(VoiceNote).filter_by(id=vn_id).one()
    corrupted = bytearray(bytes(vn.audio_bytes))
    corrupted[-1] ^= 0xFF
    vn.audio_bytes = bytes(corrupted)
    db.commit()

    bad = client.get(f"/chat/conversations/{cid}/voice/{vn_id}", headers=auth_headers_b)
    assert bad.status_code == 500
    assert bad.json()["detail"] == "Unable to decrypt voice message."


def test_voice_note_max_2mb_encrypts_and_streams_cleanly(
    client, db, user_a, user_b, auth_headers_a, auth_headers_b, monkeypatch
):
    monkeypatch.setattr(settings, "VOICE_ENCRYPTION_KEY", "dedicated-max-size-voice-key-32bytes-minimum-1234")
    cid = _start_convo(client, auth_headers_a, user_b.id)
    payload = _make_webm(MAX_VOICE_NOTE_BYTES)
    up = client.post(
        f"/chat/conversations/{cid}/voice",
        headers=auth_headers_a,
        files={"file": ("max.webm", payload, "audio/webm")},
        data={"duration_seconds": "120"},
    )
    assert up.status_code == 200, up.text
    vn_id = up.json()["voice_note"]["id"]
    assert up.json()["voice_note"]["size_bytes"] == MAX_VOICE_NOTE_BYTES
    vn = db.query(VoiceNote).filter_by(id=vn_id).one()
    # Ciphertext envelope adds 6-byte prefix + 12-byte nonce + 16-byte GCM tag = 34 bytes
    assert len(bytes(vn.audio_bytes)) == MAX_VOICE_NOTE_BYTES + 34
    play = client.get(f"/chat/conversations/{cid}/voice/{vn_id}", headers=auth_headers_b)
    assert play.status_code == 200
    assert play.content == payload


def test_voice_note_key_rotation_and_legacy_reencryption(
    client, db, user_a, user_b, auth_headers_a, auth_headers_b, monkeypatch
):
    from app.core.voice_crypto import is_encrypted_voice_bytes, reencrypt_voice_notes

    old_key = "old-voice-key-32bytes-minimum-rotation-alpha-1111"
    new_key = "new-voice-key-32bytes-minimum-rotation-beta-2222"
    monkeypatch.setattr(settings, "VOICE_ENCRYPTION_KEY", old_key)
    monkeypatch.setattr(settings, "VOICE_ENCRYPTION_OLD_KEYS", [])

    cid = _start_convo(client, auth_headers_a, user_b.id)
    clip = _make_webm(240)
    up = client.post(
        f"/chat/conversations/{cid}/voice",
        headers=auth_headers_a,
        files={"file": ("rot.webm", clip, "audio/webm")},
        data={"duration_seconds": "4"},
    )
    assert up.status_code == 200
    vn_id = up.json()["voice_note"]["id"]

    # Also seed a second voice note with legacy unencrypted bytes in DB
    up_legacy = client.post(
        f"/chat/conversations/{cid}/voice",
        headers=auth_headers_a,
        files={"file": ("legacy.webm", clip, "audio/webm")},
        data={"duration_seconds": "3"},
    )
    assert up_legacy.status_code == 200
    legacy_id = up_legacy.json()["voice_note"]["id"]
    legacy_row = db.query(VoiceNote).filter_by(id=legacy_id).one()
    legacy_row.audio_bytes = clip
    db.commit()

    # Rotating key without VOICE_ENCRYPTION_OLD_KEYS fails closed
    monkeypatch.setattr(settings, "VOICE_ENCRYPTION_KEY", new_key)
    assert client.get(f"/chat/conversations/{cid}/voice/{vn_id}", headers=auth_headers_b).status_code == 500

    # Adding old_key to VOICE_ENCRYPTION_OLD_KEYS restores seamless playback
    monkeypatch.setattr(settings, "VOICE_ENCRYPTION_OLD_KEYS", [old_key])
    ok = client.get(f"/chat/conversations/{cid}/voice/{vn_id}", headers=auth_headers_b)
    assert ok.status_code == 200
    assert ok.content == clip

    # Re-encrypting migrates both old-key and legacy plaintext rows onto new_key
    count = reencrypt_voice_notes(db)
    assert count == 2
    db.refresh(legacy_row)
    assert is_encrypted_voice_bytes(bytes(legacy_row.audio_bytes))

    # Even after retiring VOICE_ENCRYPTION_OLD_KEYS, both clips play cleanly under new_key
    monkeypatch.setattr(settings, "VOICE_ENCRYPTION_OLD_KEYS", [])
    assert client.get(f"/chat/conversations/{cid}/voice/{vn_id}", headers=auth_headers_b).content == clip
    assert client.get(f"/chat/conversations/{cid}/voice/{legacy_id}", headers=auth_headers_b).content == clip
