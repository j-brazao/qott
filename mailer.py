import json
import os
from email.utils import parseaddr
from urllib.error import URLError
from urllib.request import Request, urlopen


class MailError(Exception):
    pass


class Resend:
    def __init__(self):
        self.api_key = os.getenv("RESEND_API_KEY")
        self.sender = os.getenv("QOTT_MAIL_FROM")
        self.contact_recipient = os.getenv("QOTT_CONTACT_TO") or parseaddr(self.sender or "")[1]

    @property
    def configured(self):
        return bool(self.api_key and self.sender)

    def send(self, recipient, subject, text, reply_to=None):
        if not self.configured:
            raise MailError("Email is awaiting configuration.")
        message = {"from": self.sender, "to": [recipient], "subject": subject, "text": text}
        if reply_to:
            message["reply_to"] = reply_to
        request = Request(
            "https://api.resend.com/emails",
            data=json.dumps(message).encode(),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "qott",
            },
        )
        try:
            with urlopen(request, timeout=6) as response:
                if not json.load(response).get("id"):
                    raise MailError("Resend did not accept the message.")
        except (URLError, OSError, ValueError) as error:
            status = getattr(error, "code", "unavailable")
            raise MailError(f"Resend request failed ({status}).") from None
