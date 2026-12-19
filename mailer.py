VERIFY_HTML_PATH = TEMPLATES_DIR / "verification_email.html"
WELCOME_HTML_PATH = TEMPLATES_DIR / "welcome_email.html"


def _render_template(path: Path, fallback_html: str, replacements: dict[str, str]) -> str:
    html = path.read_text(encoding="utf-8") if path.exists() else fallback_html
    for key, value in replacements.items():
        html = html.replace(f"{{{{{key}}}}}", value)
    return html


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
