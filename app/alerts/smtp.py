import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage

from app.config import SMTPSettings


@dataclass(frozen=True)
class SMTPMailer:
    config: SMTPSettings
    password: str = field(repr=False)

    def send(self, subject: str, body: str) -> None:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self.config.sender
        message["To"] = ", ".join(self.config.recipients)
        message.set_content(body)

        context = ssl.create_default_context()
        if self.config.encryption == "ssl":
            client = smtplib.SMTP_SSL(self.config.host, self.config.port, timeout=10, context=context)
        else:
            client = smtplib.SMTP(self.config.host, self.config.port, timeout=10)
        with client:
            if self.config.encryption == "starttls":
                client.starttls(context=context)
            client.login(self.config.sender, self.password)
            refused = client.send_message(message)
            if refused:
                raise smtplib.SMTPRecipientsRefused(refused)
