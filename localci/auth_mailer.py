"""SMTP delivery for signup verification links."""

from __future__ import annotations

import os
import smtplib
import ssl
from abc import ABC, abstractmethod
from dataclasses import dataclass
from email.message import EmailMessage
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from localci.auth_config import AuthConfig


@dataclass
class SignupMailMessage:
    to: str
    link: str


class SignupMailer(ABC):
    @abstractmethod
    def send_verification(self, message: SignupMailMessage) -> None:
        raise NotImplementedError


class CapturingSignupMailer(SignupMailer):
    def __init__(self) -> None:
        self.sent: list[SignupMailMessage] = []

    def send_verification(self, message: SignupMailMessage) -> None:
        self.sent.append(message)


def smtp_settings_from_config(config: AuthConfig) -> dict[str, str | int | bool]:
    return {
        "host": config.smtp_host,
        "port": config.smtp_port,
        "username": config.smtp_username,
        "password": config.smtp_password,
        "from_addr": config.smtp_from,
        "starttls": config.smtp_starttls,
    }


class SmtpSignupMailer(SignupMailer):
    def __init__(self, *, host: str, port: int, username: str, password: str, from_addr: str, starttls: bool):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.from_addr = from_addr
        self.starttls = starttls

    @classmethod
    def from_config(cls, config: AuthConfig) -> SmtpSignupMailer:
        return cls(
            host=config.smtp_host,
            port=config.smtp_port,
            username=config.smtp_username,
            password=config.smtp_password,
            from_addr=config.smtp_from,
            starttls=config.smtp_starttls,
        )

    def send_verification(self, message: SignupMailMessage) -> None:
        body = (
            "Complete your my-ci dashboard signup by opening this one-time link:\n\n"
            f"{message.link}\n\n"
            "If you did not request this, you can ignore this message."
        )
        email = EmailMessage()
        email["Subject"] = "Confirm your my-ci dashboard account"
        email["From"] = self.from_addr
        email["To"] = message.to
        email.set_content(body)
        timeout = int(os.environ.get("MYCI_SMTP_TIMEOUT", "30"))
        if self.port == 465 and not self.starttls:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(self.host, self.port, timeout=timeout, context=context) as client:
                self._deliver(client, email, message.to)
            return
        with smtplib.SMTP(self.host, self.port, timeout=timeout) as client:
            if self.starttls:
                context = ssl.create_default_context()
                client.starttls(context=context)
            self._deliver(client, email, message.to)

    def _deliver(self, client: smtplib.SMTP, email: EmailMessage, recipient: str) -> None:
        if self.username:
            client.login(self.username, self.password)
        client.send_message(email, to_addrs=[recipient])
