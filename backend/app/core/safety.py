"""Deterministic, zero-dependency safety heuristics for chat messages and listings.

Security design:
- Pure local Python rules: zero external API calls (no private chat data ever leaves the server).
- ReDoS-safe flat regexes with bounded quantifiers on capped input strings.
- Advisory only: never silently deletes, alters, or auto-blocks user content.
- Never logs message bodies.
"""
import re
from typing import Optional

_MAX_CHAT_SCAN_LEN = 5000
_MAX_LISTING_SCAN_LEN = 4500

_CHAT_RULES: tuple[tuple[str, str, str, re.Pattern[str]], ...] = (
    (
        "high",
        "otp_or_pin_phish",
        "Safety tip: Never share your OTP, password, card PIN, or Handshake PIN before meeting in person.",
        re.compile(
            r"\b(?:share|send|tell|give|forward)\b.{0,30}\b(?:otp|cvv|password|passcode|handshake\s+pin|verification\s+code|upi\s+pin)\b"
            r"|\b(?:otp|cvv|upi\s+pin|handshake\s+pin)\b.{0,20}\b(?:please|now|first|fast|urgent)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "high",
        "advance_payment",
        "Safety tip: Avoid paying in advance. Inspect the item on campus and complete payment in person.",
        re.compile(
            r"\b(?:advance|booking\s+amount|token\s+amount|prepay|pay\s+first|send\s+money\s+first|"
            r"half\s+now|full\s+payment\s+first|transfer\s+before)\b"
            r"|\b(?:upi|gpay|phonepe|paytm)\b.{0,25}\b(?:first|advance|before\s+meet(?:ing)?|to\s+reserve|to\s+hold)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "high",
        "suspicious_link",
        "Safety tip: Be cautious with external, shortened, or unverified payment links shared in chat.",
        re.compile(
            r"\b(?:https?://(?:\d{1,3}\.){3}\d{1,3}\b|"
            r"http://[^\s]+|"
            r"(?:https?://)?(?:www\.)?(?:bit\.ly|tinyurl\.com|t\.co|rb\.gy|is\.gd|cutt\.ly|shorturl\.at)/[^\s]+|"
            r"upi://pay\?[^\s]+|"
            r"https?://[^\s/]+\.(?:xyz|top|tk|ml|ga|cf|gq|zip|click)(?:/[^\s]*)?)",
            re.IGNORECASE,
        ),
    ),
    (
        "caution",
        "off_platform",
        "Safety tip: Keep negotiations inside ProductXchange chat so deal records remain protected.",
        re.compile(
            r"\b(?:telegram|t\.me/|wa\.me/|move\s+to\s+whatsapp|chat\s+on\s+whatsapp|msg\s+me\s+on\s+whatsapp)\b",
            re.IGNORECASE,
        ),
    ),
)

_LISTING_REVIEW_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Possible weapon or dangerous item — verify against campus rules.",
        re.compile(
            r"\b(?:firearm|handgun|pistol|rifle|shotgun|ammunition|switchblade|pepper\s+spray|taser|brass\s+knuckles|explosive)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Possible age-restricted substance (alcohol, tobacco, or vape).",
        re.compile(
            r"\b(?:vape|e-cigarette|e-cig|juul|nicotine|cigarette|tobacco|liquor|vodka|whiskey|beer\s+bottle|weed|marijuana)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Possible counterfeit, forged ID, or stolen-goods listing.",
        re.compile(
            r"\b(?:fake\s+id|forged\s+(?:id|certificate|degree)|stolen\s+(?:phone|laptop|bike|cycle)|bypass\s+icloud|activation\s+lock\s+bypass)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Possible prescription or controlled medication.",
        re.compile(
            r"\b(?:prescription\s+only|controlled\s+substance|adderall|xanax|oxycodone|steroids?\s+pack)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Possible scam or prohibited promotional listing.",
        re.compile(
            r"\b(?:guaranteed\s+profit|double\s+your\s+money|crypto\s+investment|free\s+nitro|hacked\s+account|cracked\s+license)\b",
            re.IGNORECASE,
        ),
    ),
)


def detect_chat_safety_warning(text: str) -> Optional[dict[str, str]]:
    """Return the highest-severity advisory warning for a chat message, or None."""
    if not text or not isinstance(text, str):
        return None
    sample = text[:_MAX_CHAT_SCAN_LEN]
    for level, code, message, pattern in _CHAT_RULES:
        if pattern.search(sample):
            return {"level": level, "code": code, "message": message}
    return None


def detect_listing_safety_flag(
    title: str,
    description: str = "",
    product_type: str = "",
) -> Optional[str]:
    """Return a short human-readable review reason if a listing matches safety heuristics, else None."""
    combined = " ".join(part for part in (title, description, product_type) if isinstance(part, str) and part)
    if not combined:
        return None
    sample = combined[:_MAX_LISTING_SCAN_LEN]
    for reason, pattern in _LISTING_REVIEW_RULES:
        if pattern.search(sample):
            return reason
    return None
