import os
import smtplib
from email.message import EmailMessage


def send(to, subject, text):
    """Never raises. dry_run when SMTP is unconfigured or there is no recipient."""
    host, user = os.environ.get("SMTP_HOST"), os.environ.get("SMTP_USER")
    if not (to and host):
        return {"status": "dry_run"}
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = user or "airdesk@localhost", to, subject
    m.set_content(text)
    try:
        with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT") or 587), timeout=10) as s:
            if os.environ.get("SMTP_STARTTLS", "1") != "0":
                s.starttls()
            if user:
                s.login(user, os.environ.get("SMTP_PASS", ""))
            s.send_message(m)
        return {"status": "sent"}
    except Exception as e:
        return {"status": "failed", "error": repr(e)}
