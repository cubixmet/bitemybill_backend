from django.conf import settings

from apps.accounts.serializers import make_reset_token
from apps.common.email import send_templated_email


def set_password_link(user) -> str:
    uid, token = make_reset_token(user)
    base = (settings.FRONTEND_RESTAURANT_URL or "https://app.bitemybills.tech").rstrip("/")
    return f"{base}/reset-password?uid={uid}&token={token}"


def send_set_password_email(
    user,
    *,
    restaurant_name: str = "",
    invite: bool = True,
    monthly_credit=None,
) -> str:
    """Email a one-time HTML magic link to set/reset password. Returns the link."""
    link = set_password_link(user)
    name = (getattr(user, "display_name", None) or getattr(user, "name", None) or "").strip() or "there"
    resto = restaurant_name or "your restaurant"
    if invite:
        send_templated_email(
            subject=f"You're invited to BiteMyBills — {resto}",
            to=[user.email],
            template="invite",
            context={
                "name": name,
                "restaurant_name": resto,
                "cta_url": link,
                "cta_label": "Set password & open app",
                "monthly_credit": monthly_credit,
                "subject": f"You're invited to BiteMyBills — {resto}",
            },
        )
    else:
        send_templated_email(
            subject="Reset your BiteMyBills password",
            to=[user.email],
            template="password_reset",
            context={
                "name": name,
                "cta_url": link,
                "cta_label": "Reset password",
                "subject": "Reset your BiteMyBills password",
            },
        )
    return link
