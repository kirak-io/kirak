# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Helpers shared by the REST email and SMS providers: attachments, the email sender and the
SMS sender."""

import base64
import mimetypes
import os
from email.header import decode_header, make_header
from email.utils import parseaddr
from typing import Any, List, NamedTuple, Optional, Tuple

from kirak.core.exceptions import KirakException

DEFAULT_CONTENT_TYPE = "application/octet-stream"


class Attachment(NamedTuple):
    name: str
    content: bytes
    content_type: str

    @property
    def base64(self) -> str:
        return base64.b64encode(self.content).decode("ascii")


def read_attachments(paths: Optional[List[str]]) -> List[Attachment]:
    """The files to attach. send_email has already checked that every path exists."""
    attachments = []
    for path in paths or []:
        with open(path, "rb") as f:
            content = f.read()
        content_type = mimetypes.guess_type(path)[0] or DEFAULT_CONTENT_TYPE
        attachments.append(Attachment(os.path.basename(path), content, content_type))
    return attachments


def split_sender(sender: str) -> Tuple[Optional[str], str]:
    """(display name, address) of a From value such as "Kirak <noreply@x.com>", for APIs that
    take them apart. A name send_email encoded for the header (RFC 2047) is decoded."""
    name, address = parseaddr(sender)
    if name:
        name = str(make_header(decode_header(name)))
    return name or None, address


def sms_sender(configured: Optional[str], notifications: Any, instance_name: str, label: str) -> str:
    """The instance's from_number, else the module-wide notifications.sms_from_number."""
    sender = configured or getattr(getattr(notifications, "config", None), "sms_from_number", None)
    if not sender:
        raise KirakException(
            f"{label} provider '{instance_name}' has no sender: set from_number on it, "
            f"or notifications.sms_from_number",
            code="SMS_ERROR", status_code=500,
        )
    return sender
