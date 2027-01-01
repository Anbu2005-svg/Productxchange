"""Tests for Google AI Studio (Gemini) and OpenAI-compatible AI listing assist."""
import io
import json
from unittest.mock import Mock

import httpx

from app.ai import description, vision
from app.core.config import settings

VALID_JPEG = b"\xff\xd8\xff\xe0" + b"\x01" * 40
VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
VALID_WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 40

AI_ENV_KEYS = (
    "GEMINI_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENROUTER_MODEL",
    "GROQ_API_KEY",
    "GROQ_MODEL",
    "VISION_API_URL",
    "VISION_API_KEY",
    "VISION_MODEL",
    "LLM_API_URL",
    "LLM_API_KEY",
    "LLM_MODEL",
)


def _clear_ai_config(monkeypatch):
    for key in AI_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(settings, key, "")


def _mock_chat_response(content: str, status_code: int = 200) -> Mock:
    resp = Mock(spec=httpx.Response)
    resp.status_code = status_code
    resp.json.return_value = {"choices": [{"message": {"content": content}}]}
    if status_code >= 400:
        req = httpx.Request("POST", "https://example.invalid/chat/completions")
        resp.raise_for_status.side_effect = httpx.HTTPStatusError("upstream error", request=req, response=resp)
    else:
        resp.raise_for_status.return_value = None
    return resp


def test_chat_completions_url_avoids_double_v1():
    assert (
        vision.chat_completions_url("https://generativelanguage.googleapis.com/v1beta/openai")
        == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert (
        vision.chat_completions_url("https://generativelanguage.googleapis.com/v1beta/openai/")
        == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert vision.chat_completions_url("https://openrouter.ai/api/v1") == "https://openrouter.ai/api/v1/chat/completions"
    assert vision.chat_completions_url("http://localhost:8080") == "http://localhost:8080/v1/chat/completions"


def test_gemini_settings_single_call_mime_and_xss_sanitization(client, auth_headers_a, monkeypatch):
    _clear_ai_config(monkeypatch)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-gemini-key-not-real")

    captured = []

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.append((url, json, headers))
        return _mock_chat_response(
            '```json\n{"title":"Casio <script>alert(1)</script> Calculator","description":"Clean scientific calculator.",'
            '"product_type":"calculator","brand":"Casio","model":"fx-991EX",'
            '"category":"Lab Equipment & Calculators","condition":"Like New","features":["solar", "<b>cover</b>"]}\n```'
        )

    monkeypatch.setattr(httpx, "post", fake_post)

    res = client.post(
        "/ai/suggest-listing",
        files={"file": ("calc.png", io.BytesIO(VALID_PNG), "image/png")},
        headers=auth_headers_a,
    )
    assert res.status_code == 200
    assert len(captured) == 1  # single Gemini call when vision returns title + description
    url, body, headers = captured[0]
    assert url == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert headers == {"Authorization": "Bearer test-gemini-key-not-real"}
    assert body["model"] == vision.GEMINI_DEFAULT_MODEL == "gemma-4-26b-a4b-it"
    assert body["reasoning_effort"] == "none"
    assert body["max_tokens"] == vision.GEMMA_MAX_TOKENS
    img_url = body["messages"][0]["content"][1]["image_url"]["url"]
    assert img_url.startswith("data:image/png;base64,")

    data = res.json()
    assert "<script>" not in data["title"]
    assert "&lt;script&gt;" in data["title"]
    assert data["description"] == "Clean scientific calculator."
    assert data["attributes"]["category"] == "Lab Equipment & Calculators"
    assert data["attributes"]["condition"] == "Like New"
    assert "<b>" not in data["attributes"]["features"][1]


def test_webp_mime_and_description_fallback_with_gemini_env(client, auth_headers_a, monkeypatch):
    _clear_ai_config(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "env-gemini-key")

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append((url, json))
        if len(calls) == 1:
            return _mock_chat_response('{"brand":"Hero","model":"Sprint","category":"Cycles & Mobility","condition":"Good"}')
        return _mock_chat_response('{"title":"Hero Sprint Cycle","description":"Well maintained hostel bicycle."}')

    monkeypatch.setattr(httpx, "post", fake_post)

    res = client.post(
        "/ai/suggest-listing",
        files={"file": ("bike.webp", io.BytesIO(VALID_WEBP), "image/webp")},
        headers=auth_headers_a,
    )
    assert res.status_code == 200
    assert len(calls) == 2
    assert calls[0][0] == calls[1][0] == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert calls[0][1]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/webp;base64,")
    assert res.json()["title"] == "Hero Sprint Cycle"
    assert res.json()["description"] == "Well maintained hostel bicycle."


def test_unconfigured_ai_returns_empty_and_upstream_error_returns_clean_502(client, auth_headers_a, monkeypatch):
    _clear_ai_config(monkeypatch)
    assert vision.analyze_image(VALID_JPEG) == {}
    assert description.generate_listing_text({"brand": "Dell", "model": "XPS"}) == {"title": "Dell XPS", "description": ""}

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "super-secret-should-not-leak")
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _mock_chat_response("{}", status_code=429))
    res = client.post(
        "/ai/suggest-listing",
        files={"file": ("item.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers=auth_headers_a,
    )
    assert res.status_code == 502
    assert "429" in res.json()["detail"]
    assert "super-secret-should-not-leak" not in json.dumps(res.json())


def test_gemini_503_retries_once_with_fallback_model(client, auth_headers_a, monkeypatch):
    _clear_ai_config(monkeypatch)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key-fallback")

    seen_models = []

    def fake_post(url, json=None, headers=None, timeout=None):
        seen_models.append(json["model"])
        if len(seen_models) == 1:
            return _mock_chat_response("{}", status_code=503)
        return _mock_chat_response(
            '{"title":"Blue Notebook","description":"Clean ruled notebook.","category":"Textbooks & Study Material","condition":"Good"}'
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    res = client.post(
        "/ai/suggest-listing",
        files={"file": ("nb.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers=auth_headers_a,
    )
    assert res.status_code == 200
    assert seen_models == ["gemma-4-26b-a4b-it", "gemini-flash-lite-latest"]
    assert res.json()["title"] == "Blue Notebook"
    assert res.json()["attributes"]["category"] == "Textbooks & Study Material"

    # Non-JSON 200 (e.g. stray <thought> leak) falls through to the next model
    thought_models = []

    def fake_thought(url, json=None, headers=None, timeout=None):
        thought_models.append(json["model"])
        if len(thought_models) == 1:
            return _mock_chat_response("<thought>analyzing item...</thought>")
        return _mock_chat_response(
            '{"title":"Lab Coat","description":"White cotton lab coat.","category":"Lab Equipment & Calculators","condition":"Good"}'
        )

    monkeypatch.setattr(httpx, "post", fake_thought)
    rt = client.post(
        "/ai/suggest-listing",
        files={"file": ("coat.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers=auth_headers_a,
    )
    assert rt.status_code == 200
    assert thought_models == ["gemma-4-26b-a4b-it", "gemini-flash-lite-latest"]
    assert rt.json()["title"] == "Lab Coat"

    # 429 walks all 4 configured Google AI Studio models in exact order, then returns clean 502
    retry_models = []

    def fake_429(url, json=None, headers=None, timeout=None):
        retry_models.append(json["model"])
        return _mock_chat_response("{}", status_code=429)

    monkeypatch.setattr(httpx, "post", fake_429)
    r429 = client.post(
        "/ai/suggest-listing",
        files={"file": ("nb.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers=auth_headers_a,
    )
    assert r429.status_code == 502
    assert retry_models == [
        "gemma-4-26b-a4b-it",
        "gemini-flash-lite-latest",
        "gemini-3.5-flash-lite",
        "gemma-4-31b-it",
    ]

    # 503 also walks all 4 Google AI Studio models and returns clean 502
    all_503 = []

    def fake_503(url, json=None, headers=None, timeout=None):
        all_503.append(json["model"])
        return _mock_chat_response("{}", status_code=503)

    monkeypatch.setattr(httpx, "post", fake_503)
    r503 = client.post(
        "/ai/suggest-listing",
        files={"file": ("nb.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers=auth_headers_a,
    )
    assert r503.status_code == 502
    assert "503" in r503.json()["detail"]
    assert all_503 == [
        "gemma-4-26b-a4b-it",
        "gemini-flash-lite-latest",
        "gemini-3.5-flash-lite",
        "gemma-4-31b-it",
    ]


def test_fallback_chain_gemini_to_openrouter_to_groq_qwen(client, auth_headers_a, monkeypatch):
    _clear_ai_config(monkeypatch)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "gem-secret-test")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "or-secret-test")
    monkeypatch.setattr(settings, "GROQ_API_KEY", "groq-secret-test")
    monkeypatch.setattr(settings, "VISION_MODEL", "gemini-custom-override")

    # 1. Exact 7-step fallback order ends with Groq qwen/qwen3.8-27b
    attempts = []
    payloads = []
    openrouter_headers = []

    def fake_chain_to_groq(url, json=None, headers=None, timeout=None):
        attempts.append((url, json["model"], headers.get("Authorization")))
        payloads.append(json)
        if "openrouter.ai" in url:
            openrouter_headers.append(headers)
        if "groq.com" in url:
            return _mock_chat_response(
                '{"title":"Casio Calculator","description":"Clean campus calculator.",'
                '"category":"Lab Equipment & Calculators","condition":"Good"}'
            )
        return _mock_chat_response("{}", status_code=503)

    monkeypatch.setattr(httpx, "post", fake_chain_to_groq)
    res = client.post(
        "/ai/suggest-listing",
        files={"file": ("calc.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers=auth_headers_a,
    )
    assert res.status_code == 200
    assert attempts == [
        ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-custom-override", "Bearer gem-secret-test"),
        ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-flash-lite-latest", "Bearer gem-secret-test"),
        ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-3.5-flash-lite", "Bearer gem-secret-test"),
        ("https://openrouter.ai/api/v1/chat/completions", "particle-ai/particle-1:free", "Bearer or-secret-test"),
        ("https://openrouter.ai/api/v1/chat/completions", "openrouter/free", "Bearer or-secret-test"),
        ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemma-4-31b-it", "Bearer gem-secret-test"),
        ("https://api.groq.com/openai/v1/chat/completions", "qwen/qwen3.8-27b", "Bearer groq-secret-test"),
    ]
    assert "models" not in payloads[3]
    assert payloads[3]["temperature"] == 0.2
    assert payloads[5]["reasoning_effort"] == "none"
    assert payloads[5]["max_tokens"] == vision.GEMMA_MAX_TOKENS
    assert "reasoning_effort" not in payloads[1]
    assert "reasoning_effort" not in payloads[2]
    assert openrouter_headers[0]["X-Title"] == settings.PROJECT_NAME
    assert openrouter_headers[0]["HTTP-Referer"].startswith("http")
    assert res.json()["attributes"]["category"] == "Lab Equipment & Calculators"

    # 2. Primary times out -> step 2 (gemini-flash-lite-latest) succeeds immediately
    or_attempts = []

    def fake_timeout_to_step2(url, json=None, headers=None, timeout=None):
        or_attempts.append((url, json["model"]))
        if len(or_attempts) == 1:
            raise httpx.ReadTimeout("timeout")
        return _mock_chat_response(
            '{"title":"Study Lamp","description":"Warm LED desk lamp.",'
            '"category":"Hostel & Room Essentials","condition":"Like New"}'
        )

    monkeypatch.setattr(httpx, "post", fake_timeout_to_step2)
    res2 = client.post(
        "/ai/suggest-listing",
        files={"file": ("lamp.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers=auth_headers_a,
    )
    assert res2.status_code == 200
    assert or_attempts == [
        ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-custom-override"),
        ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-flash-lite-latest"),
    ]
    assert res2.json()["title"] == "Study Lamp"

    # 3. All 3 providers fail -> clean 502 with zero leaked secrets
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: _mock_chat_response("{}", status_code=429))
    res3 = client.post(
        "/ai/suggest-listing",
        files={"file": ("fail.jpg", io.BytesIO(VALID_JPEG), "image/jpeg")},
        headers=auth_headers_a,
    )
    assert res3.status_code == 502
    payload = json.dumps(res3.json())
    for secret in ("gem-secret-test", "or-secret-test", "groq-secret-test"):
        assert secret not in payload

