from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string


def brand_context(**extra):
    app_url = (getattr(settings, "FRONTEND_RESTAURANT_URL", None) or "https://app.bitemybills.tech").rstrip("/")
    web_url = (getattr(settings, "FRONTEND_BUILDER_URL", None) or "https://bitemybills.tech").rstrip("/")
    return {
        "brand_name": "BiteMyBills",
        "app_url": app_url,
        "web_url": web_url,
        "support_email": settings.EMAIL_HOST_USER or "hello@cubixmet.com",
        **extra,
    }


def send_templated_email(
    *,
    subject: str,
    to: list[str],
    template: str,
    context: dict | None = None,
    from_email: str | None = None,
) -> None:
    """Send multipart email (text + HTML) from templates under email/."""
    ctx = brand_context(**(context or {}))
    text_body = render_to_string(f"email/{template}.txt", ctx)
    html_body = render_to_string(f"email/{template}.html", ctx)
    msg = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=from_email or settings.DEFAULT_FROM_EMAIL or settings.EMAIL_HOST_USER,
        to=to,
    )
    msg.attach_alternative(html_body, "text/html")
    msg.send(fail_silently=False)
