"""Step 7a: image -> structured attributes (+ title/description in one call).

Fallback chain (includes only providers with configured credentials):
0. Custom VISION_API_URL / LLM_API_URL (if set explicitly)
1. Google AI Studio (GEMINI_API_KEY): gemma-4-26b-a4b-it (reasoning_effort="none")
2. Google AI Studio (GEMINI_API_KEY): gemini-flash-lite-latest
3. Google AI Studio (GEMINI_API_KEY): gemini-3.5-flash-lite
4. OpenRouter (OPENROUTER_API_KEY): particle-ai/particle-1:free
5. OpenRouter (OPENROUTER_API_KEY): openrouter/free
6. Google AI Studio (GEMINI_API_KEY): gemma-4-31b-it (reasoning_effort="none")
7. Groq (GROQ_API_KEY): qwen/qwen3.8-27b

Without any configured provider, returns an empty dict so manual listing entry keeps working.
"""
import base64
import json
import logging
import os
from typing import Callable
from urllib.parse import urlparse
import httpx

from app.core.config import settings

logger = logging.getLogger("productxchange.ai")

GEMINI_OPENAI_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
GEMINI_DEFAULT_MODEL = "gemma-4-26b-a4b-it"
GEMINI_FLASH_LITE_LATEST_MODEL = "gemini-flash-lite-latest"
GEMINI_FLASH_LITE_MODEL = "gemini-3.5-flash-lite"
GEMINI_GEMMA_31B_MODEL = "gemma-4-31b-it"
GEMINI_FALLBACK_MODEL = GEMINI_FLASH_LITE_LATEST_MODEL
GEMMA_FAST_TIMEOUT_SECONDS = 15
GEMMA_MAX_TOKENS = 1024

OPENROUTER_OPENAI_URL = "https://openrouter.ai/api/v1"
OPENROUTER_DEFAULT_MODEL = "particle-ai/particle-1:free"
OPENROUTER_ROUTER_MODEL = "openrouter/free"
OPENROUTER_TIMEOUT_SECONDS = 18

GROQ_OPENAI_URL = "https://api.groq.com/openai/v1"
GROQ_DEFAULT_MODEL = "qwen/qwen3.8-27b"

CATEGORIES = (
    "Textbooks & Study Material",
    "Electronics & Gadgets",
    "Lab Equipment & Calculators",
    "Cycles & Mobility",
    "Hostel & Room Essentials",
    "Sports & Fitness",
    "Other",
)

PROMPT = (
    "Identify this second-hand campus marketplace item and reply with JSON only (no markdown fences): "
    '{"title":"","description":"","product_type":"","brand":"","model":"",'
    f'"category":"one of: {", ".join(CATEGORIES)}",'
    '"condition":"one of: Brand New, Like New, Good, Fair","features":[],'
    '"condition_notes":["brief visible condition or defect notes, max 4"],'
    '"price_min_inr":null,"price_max_inr":null,'
    '"safety_flag":"ok or review","safety_reason":""}. '
    "Keep title short (3-8 words), description honest (2-3 short sentences), "
    "estimate realistic Indian second-hand student price range in INR integers, "
    'and set safety_flag to "review" only if the image shows prohibited, dangerous, fake-ID, vape/alcohol, or non-product spam.'
)


def _cfg(name: str) -> str:
    """Resolve config dynamically so .env (Pydantic settings) and os.environ both work."""
    return (os.getenv(name) or getattr(settings, name, "") or "").strip()


def chat_completions_url(api_url: str) -> str:
    """Build /chat/completions without doubling /v1 on OpenAI-compatible paths like /v1beta/openai."""
    base = api_url.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith(("/v1", "/openai")):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def _url_hostname(api_url: str) -> str:
    try:
        return (urlparse(api_url).hostname or "").lower()
    except Exception:
        return ""


def _default_model_for_url(api_url: str) -> str:
    host = _url_hostname(api_url)
    if host == "generativelanguage.googleapis.com":
        return GEMINI_DEFAULT_MODEL
    if host == "openrouter.ai" or host.endswith(".openrouter.ai"):
        return OPENROUTER_DEFAULT_MODEL
    if host == "api.groq.com" or host.endswith(".groq.com"):
        return GROQ_DEFAULT_MODEL
    if urlparse(api_url).port == 11434:
        return "llama3.2-vision"
    return "Qwen/Qwen3-VL-8B-Instruct"


def resolve_provider_chain(url_var: str, key_var: str, model_var: str) -> list[tuple[str, str, str, str]]:
    """Build ordered list of (provider, api_url, api_key, model) candidates from configured keys/URLs."""
    chain: list[tuple[str, str, str, str]] = []
    seen_entries: set[tuple[str, str]] = set()

    gemini_key = _cfg("GEMINI_API_KEY")
    openrouter_key = _cfg("OPENROUTER_API_KEY")
    openrouter_model = _cfg("OPENROUTER_MODEL") or OPENROUTER_DEFAULT_MODEL
    groq_key = _cfg("GROQ_API_KEY")
    groq_model = _cfg("GROQ_MODEL") or GROQ_DEFAULT_MODEL
    explicit_url = _cfg(url_var)
    explicit_key = _cfg(key_var)
    explicit_model = _cfg(model_var)

    def _add(provider: str, api_url: str, api_key: str, default_model: str):
        normalized = api_url.rstrip("/")
        if not normalized:
            return
        # Apply generic VISION_MODEL/LLM_MODEL only to the primary entry so a model
        # override is never mistakenly sent to unrelated fallback providers.
        model = explicit_model if (explicit_model and not chain) else default_model
        entry_key = (normalized, model)
        if entry_key in seen_entries:
            return
        seen_entries.add(entry_key)
        chain.append((provider, normalized, api_key, model))

    if explicit_url:
        key = explicit_key
        if not key:
            # Only attach a known provider key when the custom URL's exact hostname matches that provider.
            # Never forward cloud secret keys (e.g. GEMINI_API_KEY) to unrelated/self-hosted endpoints.
            host = _url_hostname(explicit_url)
            if host == "generativelanguage.googleapis.com":
                key = gemini_key
            elif host == "openrouter.ai" or host.endswith(".openrouter.ai"):
                key = openrouter_key
            elif host == "api.groq.com" or host.endswith(".groq.com"):
                key = groq_key
            else:
                key = ""
        _add("custom", explicit_url, key, _default_model_for_url(explicit_url))

    # 1. Google AI Studio gemma-4-26b-a4b-it (reasoning_effort="none")
    if gemini_key:
        _add("gemini", GEMINI_OPENAI_URL, gemini_key, GEMINI_DEFAULT_MODEL)
    # 2. Gemini gemini-flash-lite-latest
    if gemini_key:
        _add("gemini", GEMINI_OPENAI_URL, gemini_key, GEMINI_FLASH_LITE_LATEST_MODEL)
    # 3. Gemini gemini-3.5-flash-lite
    if gemini_key:
        _add("gemini", GEMINI_OPENAI_URL, gemini_key, GEMINI_FLASH_LITE_MODEL)
    # 4. OpenRouter particle-ai/particle-1:free
    if openrouter_key:
        _add("openrouter", OPENROUTER_OPENAI_URL, openrouter_key, openrouter_model)
    # 5. OpenRouter openrouter/free
    if openrouter_key:
        _add("openrouter", OPENROUTER_OPENAI_URL, openrouter_key, OPENROUTER_ROUTER_MODEL)
    # 6. Google AI Studio gemma-4-31b-it (reasoning_effort="none")
    if gemini_key:
        _add("gemini", GEMINI_OPENAI_URL, gemini_key, GEMINI_GEMMA_31B_MODEL)
    # 7. Groq qwen/qwen3.8-27b (final fallback)
    if groq_key:
        _add("groq", GROQ_OPENAI_URL, groq_key, groq_model)

    return chain


def resolve_provider(url_var: str, key_var: str, model_var: str) -> tuple[str, str, str]:
    """Return primary (api_url, api_key, model) for compatibility, or ('', '', '') if unconfigured."""
    chain = resolve_provider_chain(url_var, key_var, model_var)
    if not chain:
        return "", "", ""
    _, api_url, api_key, model = chain[0]
    return api_url, api_key, model


def detect_image_mime(image_bytes: bytes) -> str:
    """Detect the real image MIME type from magic bytes."""
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(image_bytes) >= 12 and image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def parse_json_object(text: str) -> dict:
    """Parse a JSON object from model output, tolerating optional markdown fences."""
    if not text or not isinstance(text, str):
        return {}
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return {}
    try:
        parsed = json.loads(text[start : end + 1])
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _extract_json_from_response(r: httpx.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        return {}
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        return {}
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    text = message.get("content") if isinstance(message, dict) else None
    return parse_json_object(text)


def post_chat_completion(
    api_url: str,
    api_key: str,
    model: str,
    messages: list,
    timeout: int = 30,
) -> httpx.Response:
    """POST to one OpenAI-compatible endpoint with provider/model-specific options."""
    url = chat_completions_url(api_url)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    payload: dict = {"model": model, "messages": messages, "temperature": 0.2}
    req_timeout = timeout

    host = _url_hostname(api_url)
    if host == "generativelanguage.googleapis.com" and model.startswith("gemma-4-"):
        payload["reasoning_effort"] = "none"
        payload["max_tokens"] = GEMMA_MAX_TOKENS
        if model == GEMINI_DEFAULT_MODEL:
            req_timeout = min(timeout, GEMMA_FAST_TIMEOUT_SECONDS)
    elif host == "openrouter.ai" or host.endswith(".openrouter.ai"):
        headers["HTTP-Referer"] = settings.frontend_link("").rstrip("/")
        headers["X-Title"] = settings.PROJECT_NAME
        req_timeout = min(timeout, OPENROUTER_TIMEOUT_SECONDS)

    r = httpx.post(url, json=payload, headers=headers, timeout=req_timeout)
    r.raise_for_status()
    return r


def post_chat_with_fallback(
    url_var: str,
    key_var: str,
    model_var: str,
    messages: list,
    timeout: int = 30,
    validate_response: Callable[[httpx.Response], bool] | None = None,
) -> httpx.Response | None:
    """Try configured AI models in the exact fallback order on HTTP errors or invalid responses."""
    chain = resolve_provider_chain(url_var, key_var, model_var)
    if not chain:
        return None

    last_exc: httpx.HTTPError | None = None
    last_response: httpx.Response | None = None
    for idx, (provider, api_url, api_key, model) in enumerate(chain):
        try:
            resp = post_chat_completion(api_url, api_key, model, messages, timeout=timeout)
            last_response = resp
            if validate_response is None or validate_response(resp):
                return resp
            if idx + 1 < len(chain):
                next_provider, _, _, next_model = chain[idx + 1]
                logger.warning(
                    "AI provider %s (%s) returned invalid/empty JSON; falling back to %s (%s)",
                    provider,
                    model,
                    next_provider,
                    next_model,
                )
        except httpx.HTTPError as exc:
            last_exc = exc
            if idx + 1 < len(chain):
                next_provider, _, _, next_model = chain[idx + 1]
                logger.warning(
                    "AI provider %s (%s) failed (%s); falling back to %s (%s)",
                    provider,
                    model,
                    type(exc).__name__,
                    next_provider,
                    next_model,
                )
    if last_response is not None:
        return last_response
    if last_exc is not None:
        raise last_exc
    return None


def analyze_image(image_bytes: bytes) -> dict:
    mime = detect_image_mime(image_bytes)
    b64 = base64.b64encode(image_bytes).decode("ascii")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ],
        }
    ]
    r = post_chat_with_fallback(
        "VISION_API_URL",
        "VISION_API_KEY",
        "VISION_MODEL",
        messages,
        timeout=30,
        validate_response=lambda resp: bool(_extract_json_from_response(resp)),
    )
    if r is None:
        return {}
    return _extract_json_from_response(r)
