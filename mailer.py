import os
import re
import smtplib
from email.message import EmailMessage
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
VERIFY_HTML_PATH = TEMPLATES_DIR / "verification_email.html"
WELCOME_HTML_PATH = TEMPLATES_DIR / "welcome_email.html"

SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL", SMTP_USER).strip()
SMTP_FROM_NAME = os.getenv("SMTP_FROM_NAME", "MSR Inventory Intelligence").strip()
SMTP_USE_SSL = os.getenv("SMTP_USE_SSL", "false").strip().lower() == "true"

_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")


def _send_email(to_email: str, subject: str, text_body: str, html_body: str | None = None) -> bool:
    if not SMTP_HOST or not SMTP_USER or not SMTP_PASSWORD or not SMTP_FROM_EMAIL:
        print(f"[mailer] SMTP not configured. Would send '{subject}' to {to_email}")
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>"
    msg["To"] = to_email
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    if SMTP_USE_SSL or SMTP_PORT == 465:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)
    return True


def _render_template(path: Path, fallback_html: str, replacements: dict[str, str]) -> str:
    html = path.read_text(encoding="utf-8") if path.exists() else fallback_html

    def _sub(match: re.Match) -> str:
        key = match.group(1)
        return replacements.get(key, match.group(0))

    return _PLACEHOLDER_RE.sub(_sub, html)


def send_verification_email(
    to_email: str,
    verify_url: str,
    contact_name: str = "",
    business_name: str = "",
) -> bool:
    display_name = contact_name or business_name or "there"
    subject = "Verify your email — MSR Inventory Intelligence"
    text_body = (
        f"Hi {display_name},\n\n"
        f"Verify your email to activate your account:\n{verify_url}\n\n"
        f"This link expires in 24 hours.\n"
    )
    fallback_html = (
        "<p>Hi {{name}},</p>"
        "<p><a href='{{verify_url}}'>Verify your email</a> to activate your account.</p>"
    )
    html_body = _render_template(
        VERIFY_HTML_PATH,
        fallback_html,
        {
            "name": display_name,
            "email": to_email,
            "business_name": business_name or "",
            "verify_url": verify_url,
        },
    )
    return _send_email(to_email, subject, text_body, html_body)


def send_welcome_email(to_email: str, contact_name: str = "", business_name: str = "") -> bool:
    display_name = contact_name or business_name or "there"
    subject = "Welcome to MSR Inventory Intelligence!"
    text_body = (
        f"Hi {display_name},\n\n"
        f"Your email is verified and your account is active.\n"
    )
    fallback_html = "<p>Hi {{name}},</p><p>Your email is verified and your account is ready.</p>"
    html_body = _render_template(
        WELCOME_HTML_PATH,
        fallback_html,
        {
            "name": display_name,
            "email": to_email,
            "business_name": business_name or "",
        },
    )
    return _send_email(to_email, subject, text_body, html_body)
