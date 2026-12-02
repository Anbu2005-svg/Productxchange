"""Email service stubs (SMTP removed; authentication emails use Supabase Auth)."""

from typing import Optional


def is_email_configured() -> bool:
    """Custom SMTP is disabled; email verification links use Supabase Auth."""
    return False


def send_deal_status_email(
    to_email: str,
    recipient_name: str,
    product_title: str,
    state: str,
    link_url: str,
) -> bool:
    return False


def send_email_verification_otp(to_email: str, otp: str) -> bool:
    return False


def send_password_reset_email(
    to_email: str,
    recipient_name: str,
    reset_url: str,
) -> bool:
    return False


def send_new_message_alert(
    to_email: str,
    sender_name: str,
    preview: str,
    chat_url: str,
) -> bool:
    return False
