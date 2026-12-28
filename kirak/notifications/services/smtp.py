# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import asyncio
import smtplib
from typing import Any, Dict, List, Optional
import mimetypes
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
from email.utils import make_msgid
import os

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_REJECTED, KIND_UNAVAILABLE, KIND_UNEXPECTED
from kirak.core.provider_check import CHECK_INCONCLUSIVE, CREDENTIALS_INVALID, PROVIDER_UNREACHABLE, CheckResult

from ..providers.base import EmailProvider
from ..utils.http import failure
from ..utils.sending import split_sender


class SmtpProvider(EmailProvider):
    """
    SMTP email provider.

    Config keys: smtp_host (required), smtp_port (587), smtp_use_tls (true);
    username and password are secrets read from env (optional).
    """

    TYPE_NAME = "smtp"
    SECRET_FIELDS = _specs.SMTP.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require('smtp_host')
        self.host = config.get('smtp_host')
        self.port = int(config.get('smtp_port', 587))
        self.username = config.get('username')
        self.password = config.get('password')
        self.use_tls = config.get('smtp_use_tls', True)

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Connects, starts TLS and logs in as send() does, then quits: no message is sent."""
        try:
            await asyncio.to_thread(self._login, timeout)
        except smtplib.SMTPAuthenticationError:
            return CheckResult.failed(CREDENTIALS_INVALID, f"{self.host} rejected the username and password")
        except smtplib.SMTPNotSupportedError:
            return CheckResult.unverified(CHECK_INCONCLUSIVE, f"{self.host}:{self.port} does not offer STARTTLS, "
                                                              "so sending will fail; set smtp_use_tls to false or "
                                                              "use a port that offers it")
        except (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected) as exc:
            return CheckResult.failed(PROVIDER_UNREACHABLE, f"Could not connect to {self.host}:{self.port}: {exc}")
        if not (self.username and self.password):
            return CheckResult.ok(f"{self.host}:{self.port} accepted a connection (no username and password set)")
        return CheckResult.ok(f"{self.host}:{self.port} accepted the username and password")

    def _login(self, timeout: float) -> None:
        with smtplib.SMTP(self.host, self.port, timeout=timeout) as server:
            if self.use_tls:
                server.starttls()
            if self.username and self.password:
                server.login(self.username, self.password)

    async def send(self, 
                  to_email: str, 
                  from_email: str, 
                  subject: str, 
                  html_body: str, 
                  text_body: str,
                  attachments: Optional[List[str]] = None) -> Dict[str, Any]:
        """Send email using SMTP with optional attachments"""
        try:
            # Create message container
            message = MIMEMultipart('mixed')
            message['Subject'] = subject
            message['From'] = from_email
            message['To'] = to_email
            # SMTP hands back no id, so the Message-ID header this send sets is the id.
            message_id = make_msgid(domain=split_sender(from_email)[1].rpartition("@")[2] or None)
            message['Message-ID'] = message_id

            # Create message alternative for both HTML and plain text
            msg_body = MIMEMultipart('alternative')
            
            # Add plain text and HTML parts
            part1 = MIMEText(text_body, 'plain')
            part2 = MIMEText(html_body, 'html')
            msg_body.attach(part1)
            msg_body.attach(part2)
            message.attach(msg_body)

            # Process attachments if any
            if attachments:
                for attachment_path in attachments:
                    if os.path.exists(attachment_path):
                        # Get the MIME type of the file
                        mime_type, _ = mimetypes.guess_type(attachment_path)
                        if mime_type is None:
                            mime_type = 'application/octet-stream'

                        with open(attachment_path, 'rb') as file:
                            part = MIMEApplication(file.read())
                            part.add_header(
                                'Content-Disposition',
                                'attachment',
                                filename=os.path.basename(attachment_path)
                            )
                            message.attach(part)

            # Create SMTP connection
            with smtplib.SMTP(self.host, self.port) as server:
                if self.use_tls:
                    server.starttls()
                
                if self.username and self.password:
                    server.login(self.username, self.password)
                
                # Send the email
                server.send_message(message)

            return {
                "success": True,
                "message": "Email sent via SMTP",
                "id": message_id,
            }

        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError) as e:
            raise failure("SMTP", "EMAIL_ERROR", KIND_REJECTED, str(e), provider_code=type(e).__name__) from e
        except smtplib.SMTPException as e:
            # Login, sender, connection and protocol failures are the server's or Kirak's settings.
            raise failure("SMTP", "EMAIL_ERROR", KIND_UNAVAILABLE, str(e), provider_code=type(e).__name__) from e
        except OSError as e:
            raise failure("SMTP", "EMAIL_ERROR", KIND_UNAVAILABLE, str(e), provider_code=type(e).__name__) from e
        except Exception as e:
            raise failure("SMTP", "EMAIL_ERROR", KIND_UNEXPECTED, str(e)) from e
