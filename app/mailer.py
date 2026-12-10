import smtplib
import ssl
from email.message import EmailMessage
from .config import settings

def password_reset_email_configured() -> bool:
    return bool(settings.smtp_host and settings.smtp_host.strip()
                and settings.smtp_from_email and settings.smtp_from_email.strip()
                and settings.smtp_port > 0)

def send_password_reset_email(recipient: str, reset_url: str) -> None:
    message = EmailMessage()
    message["Subject"] = "Reset your Performance Hub password"
    message["From"] = settings.smtp_from_email
    message["To"] = recipient
    message.set_content(
        "We received a request to reset your Performance Hub password.\n\n"
        f"Use this link within 30 minutes to choose a new password:\n{reset_url}\n\n"
        "If you did not request this, you can ignore this email."
    )
    tls_context = ssl.create_default_context()
    if settings.smtp_use_ssl:
        server_connection = smtplib.SMTP_SSL
    else:
        server_connection = smtplib.SMTP

    with server_connection(settings.smtp_host, settings.smtp_port, timeout=15) as server:
        if settings.smtp_use_tls and not settings.smtp_use_ssl:
            server.starttls(context=tls_context)
        if settings.smtp_username:
            server.login(settings.smtp_username, settings.smtp_password or "")
        server.send_message(message)
