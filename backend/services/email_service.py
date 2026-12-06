"""SMTP delivery and SQL audit logging for email outreach."""
from email.message import EmailMessage
from email.utils import make_msgid
import re
import smtplib
import ssl

from config import Config
from models.db_models import utc_now


class _CaptureSMTPReply:
    def data(self, message):
        self.last_data_response = super().data(message)
        return self.last_data_response


class _SMTPWithReply(_CaptureSMTPReply, smtplib.SMTP):
    pass


class _SMTPSSLWithReply(_CaptureSMTPReply, smtplib.SMTP_SSL):
    pass


def send_email(*, connection, student_id, recipient, subject, body, channel, sent_by_role):
    """Send through configured SMTP and persist success/failure in outreach_logs.

    Ethereal is a capture-only SMTP test service. Its messages are marked
    Captured and include a preview URL; Gmail/custom SMTP messages are Sent.
    """
    msg = EmailMessage()
    msg["Subject"] = subject
    sender = Config.SMTP_FROM or Config.SMTP_USER
    if Config.SMTP_HOST.lower() != "smtp.ethereal.email" and str(sender).lower().endswith("@ethereal.email"):
        sender = Config.SMTP_USER
    msg["From"] = sender
    msg["To"] = recipient
    msg["Message-ID"] = make_msgid(domain="ethereal.email" if Config.SMTP_PROVIDER == "ethereal" else None)
    msg.set_content(body)
    preview_url = None
    now = utc_now()
    status = "Failed"
    error = None
    try:
        if not Config.ENABLE_LIVE_EMAIL:
            raise RuntimeError("Email delivery is disabled. Set ENABLE_LIVE_EMAIL=true after configuring SMTP.")
        if not Config.SMTP_PASSWORD or "replace_with" in Config.SMTP_PASSWORD.strip().lower():
            raise RuntimeError("SMTP_PASSWORD is still a placeholder. Replace it with a Gmail App Password before sending email.")
        if not all((Config.SMTP_HOST, Config.SMTP_PORT, Config.SMTP_USER, Config.SMTP_PASSWORD, msg["From"])):
            raise RuntimeError("SMTP configuration is incomplete.")
        context = ssl.create_default_context()
        server_type = _SMTPSSLWithReply if Config.SMTP_SECURITY == "ssl" or Config.SMTP_PORT == 465 else _SMTPWithReply
        if server_type is _SMTPSSLWithReply:
            with server_type(Config.SMTP_HOST, Config.SMTP_PORT, context=context, timeout=20) as server:
                server.login(Config.SMTP_USER, Config.SMTP_PASSWORD)
                server.send_message(msg)
        else:
            with server_type(Config.SMTP_HOST, Config.SMTP_PORT, timeout=20) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(Config.SMTP_USER, Config.SMTP_PASSWORD)
                server.send_message(msg)
        status = "Captured" if Config.SMTP_PROVIDER == "ethereal" else "Sent"
        if Config.SMTP_PROVIDER == "ethereal":
            response = getattr(server, "last_data_response", (None, b""))[1]
            match = re.search(rb"\bMSGID=([^\s\]]+)", response or b"")
            if match:
                preview_url = f"https://ethereal.email/message/{match.group(1).decode('ascii', errors='ignore')}"
    except Exception as exc:
        error = exc
    try:
        cursor = connection.execute("""
            INSERT INTO outreach_logs
              (student_id, recipient_email, channel, subject, message_body,
               preview_url, sent_by_role, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (str(student_id)[:64], recipient[:255], channel[:32], subject[:512], body,
              preview_url, str(sent_by_role or "unknown")[:32], status, now))
        cursor.close()
        connection.commit()
    except Exception:
        connection.rollback()
        if error is None:
            raise
    if error is not None:
        if isinstance(error, RuntimeError):
            raise RuntimeError(str(error)) from error
        raise RuntimeError(f"SMTP delivery failed ({type(error).__name__}).") from error
    return {
        "status": status,
        "preview_url": preview_url,
        "message_id": str(msg["Message-ID"]),
        "created_at": now.isoformat(),
        "message": "Email captured by Ethereal test SMTP." if status == "Captured" else "Email accepted by SMTP server.",
    }


def send_scholarship_email(*, connection, student_id, recipient, subject, body, sent_by_role="advisor"):
    return send_email(connection=connection, student_id=student_id, recipient=recipient,
                      subject=subject, body=body, channel="scholarship", sent_by_role=sent_by_role)
