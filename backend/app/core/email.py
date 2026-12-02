"""Email delivery stubs (SMTP removed; authentication emails use Supabase Auth)."""

from typing import Optional


def send_transactional_email(
    to_email: str,
    subject: str,
    text_content: str,
    html_content: Optional[str] = None,
) -> bool:
    """No-op placeholder: ProductXchange relies on in-app notifications, Web Push, and Supabase Auth."""
    return False
