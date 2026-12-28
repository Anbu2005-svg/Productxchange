"""Step 7b: title/description generation from vision attributes."""
from app.ai.vision import parse_json_object, post_chat_with_fallback


def generate_listing_text(attrs: dict) -> dict:
    fallback = {
        "title": " ".join(filter(None, [attrs.get("brand"), attrs.get("model") or attrs.get("product_type")])) or "",
        "description": "",
    }
    if not attrs:
        return fallback
    prompt = (
        "Write a short title and a 2-3 sentence honest description for a student marketplace listing. "
        f'Item details: {attrs}. Reply JSON only: {{"title":"","description":""}}'
    )
    r = post_chat_with_fallback(
        "LLM_API_URL",
        "LLM_API_KEY",
        "LLM_MODEL",
        [{"role": "user", "content": prompt}],
        timeout=30,
    )
    if r is None:
        return fallback
    content = r.json()["choices"][0]["message"]["content"]
    parsed = parse_json_object(content)
    return parsed if parsed else fallback
