# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Inbound webhook checks: the body limit, a declared handshake, the signature, the timestamp window and
the clientState check. Each service's rules are data (a signature scheme as a dict), not code.

A signature scheme describes what the service signs and how it sends the result:

    {"header": "X-Slack-Signature", "algorithm": "hmac-sha256", "encoding": "hex",
     "prefix": "v0=", "signed": "v0:{timestamp}:{body}",
     "timestamp": {"header": "X-Slack-Request-Timestamp", "tolerance": 300}}

`signed` is a template over {body} (the raw bytes), {timestamp}, {method}, {url}, {header.<name>} (a
request header's value), {body.<path>} (a value of the JSON body, dotted: Mailgun signs body.signature.timestamp and
body.signature.token) and {form_sorted} (a form-encoded body's fields sorted by name, each name then value: Twilio).
The signature (and the timestamp) may come from the JSON body instead of a header: "path" in place of "header"
(Mailgun's signature.signature). The HMAC key is the secret, or the bytes it encodes with "secret_encoding": "base64"
(after an optional "secret_prefix" such as Standard Webhooks' whsec_). The algorithm is hmac-sha256 (default),
hmac-sha1 or hmac-sha512. A header made of comma-separated key=value parts (Stripe, Calendly: "t=1700000000,v1=<hex>") is
described with "parts": {"signature": "v1", "timestamp": "t"}; the timestamp then comes from the header
itself, and any of several digests with the signature key may match (a secret being rotated).

"kind": "token" is for a service that sends the shared secret itself instead of a signature (GitLab's
X-Gitlab-Token): the header must equal the secret, compared in constant time. It is weaker than an HMAC: the
value does not depend on the body, so anyone who sees one delivery's headers can forge others. The comparison is constant time. Every failure raises WebhookRejected with a generic public
message; the reason is kept for the log only.

"kind": "public_key" is for a service that signs with Ed25519 and publishes the public key (Discord). The header
holds the hex signature of the signed string, and the secret argument is the hex public key, which is not secret.
It takes only a header and a signed string: no timestamp window, so a captured delivery stays valid.

Handshakes of kind "query", "header" and "body" are answered before the signature check, because some providers
send them unsigned (Microsoft Graph's validation request has no signature). The answer only echoes a value the
provider chose, so it reveals nothing. Kind "hmac" (Zoom's endpoint.url_validation) answers with an HMAC of a
value from the body, made with the webhook secret; it is answered only after the signature check, or anyone
could have any text signed (answer_signed_handshake). Kind "fixed" (Discord's PING, answered {"type": 1}) is
answered the same way, after the signature check.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl
from typing import Any, AsyncIterable, Dict, List, Mapping, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from kirak.core.exceptions import KirakException

MAX_BODY_BYTES = 1_000_000
SUPPORTED_ALGORITHM = "hmac-sha256"
ALGORITHMS = {"hmac-sha256": hashlib.sha256, "hmac-sha1": hashlib.sha1, "hmac-sha512": hashlib.sha512}
SECRET_ENCODINGS = ("text", "base64")
KIND_HMAC = "hmac"
KIND_TOKEN = "token"
KIND_PUBLIC_KEY = "public_key"
HANDSHAKE_HMAC = "hmac"
HANDSHAKE_FIXED = "fixed"
HANDSHAKE_HEADER = "header"
ENCODINGS = ("hex", "base64")
_PLACEHOLDER = re.compile(r"(\{body\}|\{timestamp\}|\{method\}|\{url\}|\{form_sorted\}|\{header\.[A-Za-z0-9_-]+\}"
                          r"|\{body\.[A-Za-z0-9_.-]+\})")
HEADER_PLACEHOLDER = "{header."
BODY_PLACEHOLDER = "{body."
FORM_SORTED = "{form_sorted}"

SIGNATURE_INVALID = "WEBHOOK_SIGNATURE_INVALID"
BODY_TOO_LARGE = "WEBHOOK_BODY_TOO_LARGE"


class WebhookRejected(KirakException):
    """A delivery that must not be processed. The public message is the same for every reason; `reason`
    says why, for the log."""

    def __init__(self, reason: str):
        super().__init__("Invalid webhook signature", code=SIGNATURE_INVALID, status_code=401)
        self.reason = reason


class WebhookTooLarge(KirakException):
    def __init__(self, limit: int):
        super().__init__("The webhook body is too large", code=BODY_TOO_LARGE, status_code=413,
                         details={"limit_bytes": limit})


@dataclass(frozen=True)
class Timestamp:
    header: Optional[str]  # None when the signature header carries it (Parts.timestamp) or the body does (path)
    tolerance_seconds: int
    unit: str = "s"  # "s" or "ms" (HubSpot sends milliseconds)
    path: Optional[str] = None  # dotted path in the JSON body (Mailgun's signature.timestamp)


@dataclass(frozen=True)
class Parts:
    """The keys of a signature header made of key=value parts: the digest's, and the timestamp's when there."""
    signature: str
    timestamp: Optional[str] = None
    separator: str = ","  # between parts; Standard Webhooks: a space ("v1,<sig> v1,<sig>")
    delimiter: str = "="  # between a part's key and value; Standard Webhooks: a comma


@dataclass(frozen=True)
class SignatureScheme:
    header: Optional[str]  # None when the signature is in the body (path)
    encoding: str = "hex"
    prefix: str = ""
    signed: str = "{body}"
    timestamp: Optional[Timestamp] = None
    parts: Optional[Parts] = None
    kind: str = KIND_HMAC
    algorithm: str = SUPPORTED_ALGORITHM
    secret_encoding: str = "text"
    secret_prefix: str = ""
    path: Optional[str] = None  # dotted path in the JSON body to the signature (Mailgun's signature.signature)


def scheme_from_config(config: Mapping[str, Any]) -> SignatureScheme:
    """A scheme from its dict form. Raises ValueError for anything it cannot check."""
    kind = config.get("kind", KIND_HMAC)
    if kind not in (KIND_HMAC, KIND_TOKEN, KIND_PUBLIC_KEY):
        raise ValueError(f"unsupported webhook signature kind {kind!r}")
    if kind == KIND_TOKEN:
        if not config.get("header"):
            raise ValueError("a token webhook scheme needs a header")
        if any(key in config for key in ("parts", "timestamp", "signed", "encoding", "algorithm",
                                         "secret_encoding", "secret_prefix")):
            raise ValueError("a token webhook scheme only takes a header and a prefix")
        return SignatureScheme(header=config["header"], prefix=config.get("prefix", ""), kind=KIND_TOKEN)
    if kind == KIND_PUBLIC_KEY:
        if not config.get("header"):
            raise ValueError("a public_key webhook scheme needs a header")
        if any(key in config for key in ("prefix", "parts", "timestamp", "encoding", "algorithm",
                                         "secret_encoding", "secret_prefix")):
            raise ValueError("a public_key webhook scheme only takes a header and a signed string")
        return SignatureScheme(header=config["header"], signed=config.get("signed", "{body}"),
                               kind=KIND_PUBLIC_KEY)
    algorithm = config.get("algorithm", SUPPORTED_ALGORITHM)
    if algorithm not in ALGORITHMS:
        raise ValueError(f"unsupported webhook algorithm {algorithm!r}")
    secret_encoding = config.get("secret_encoding", "text")
    if secret_encoding not in SECRET_ENCODINGS:
        raise ValueError(f"unsupported webhook secret encoding {secret_encoding!r}")
    if config.get("secret_prefix") and secret_encoding != "base64":
        raise ValueError("secret_prefix is only for a base64 secret")
    encoding = config.get("encoding", "hex")
    if encoding not in ENCODINGS:
        raise ValueError(f"unsupported webhook encoding {encoding!r}")
    header, path = config.get("header"), config.get("path")
    if bool(header) == bool(path):
        raise ValueError("a webhook signature scheme needs a header or a body path, not both")
    if path and "parts" in config:
        raise ValueError("signature parts are read from a header, not a body path")
    parts = None
    if "parts" in config:
        raw_parts = config["parts"]
        if not raw_parts.get("signature"):
            raise ValueError("signature parts need the key of the digest part")
        parts = Parts(signature=raw_parts["signature"], timestamp=raw_parts.get("timestamp"),
                      separator=raw_parts.get("separator", ","), delimiter=raw_parts.get("delimiter", "="))
        if parts.separator == parts.delimiter:
            raise ValueError("signature parts need a separator and a delimiter that differ")
    timestamp = None
    if "timestamp" in config:
        ts = config["timestamp"]
        unit = ts.get("unit", "s")
        if unit not in ("s", "ms"):
            raise ValueError(f"unsupported timestamp unit {unit!r}")
        if not ts.get("header") and not ts.get("path") and not (parts and parts.timestamp):
            raise ValueError("a timestamp needs a header, a body path, or parts.timestamp in the signature header")
        timestamp = Timestamp(header=ts.get("header"), tolerance_seconds=int(ts["tolerance"]), unit=unit,
                              path=ts.get("path"))
    if parts and parts.timestamp and timestamp is None:
        raise ValueError("parts.timestamp needs a timestamp tolerance")
    signed = config.get("signed", "{body}")
    if "{timestamp}" in signed and timestamp is None:
        raise ValueError("the signed string uses {timestamp} but the scheme has no timestamp")
    return SignatureScheme(header=header, encoding=encoding, prefix=config.get("prefix", ""),
                           signed=signed, timestamp=timestamp, parts=parts, algorithm=algorithm,
                           secret_encoding=secret_encoding, secret_prefix=config.get("secret_prefix", ""), path=path)


def _key(scheme: SignatureScheme, secret: str) -> bytes:
    """The HMAC key: the secret's text, or the bytes a base64 secret encodes."""
    if scheme.secret_encoding != "base64":
        return secret.encode("utf-8")
    if scheme.secret_prefix and secret.startswith(scheme.secret_prefix):
        secret = secret[len(scheme.secret_prefix):]
    try:
        return base64.b64decode(secret, validate=True)
    except ValueError as exc:
        raise ValueError("the webhook secret is not valid base64") from exc


def _json_body(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise WebhookRejected("the body is not JSON, which the signature scheme reads") from None


def _body_text(body: bytes, path: str) -> str:
    """A value of the JSON body as text, for a signature or a signed string; a missing one rejects."""
    value = _at(_json_body(body), path)
    if value is None or isinstance(value, (dict, list)):
        raise WebhookRejected(f"no {path} in the body for the signature")
    return str(value)


def _form_sorted(body: bytes) -> bytes:
    """A form-encoded body's fields sorted by name, each written as name then value (Twilio's signed string)."""
    try:
        pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        raise WebhookRejected("the body is not a form") from None
    return "".join(name + value for name, value in sorted(pairs, key=lambda pair: pair[0])).encode("utf-8")


def _signed_bytes(template: str, *, body: bytes, method: str, url: str, timestamp: str,
                  headers: Mapping[str, str]) -> bytes:
    """The signed string. headers are lower-cased; a header or body value the template names must be present."""
    values = {"{body}": body, "{method}": method.encode(), "{url}": url.encode(),
              "{timestamp}": timestamp.encode()}
    parts = []
    for part in _PLACEHOLDER.split(template):
        if not part:
            continue
        if part == FORM_SORTED:
            parts.append(_form_sorted(body))
            continue
        if part.startswith(BODY_PLACEHOLDER):
            parts.append(_body_text(body, part[len(BODY_PLACEHOLDER):-1]).encode("utf-8"))
            continue
        if part.startswith(HEADER_PLACEHOLDER):
            value = headers.get(part[len(HEADER_PLACEHOLDER):-1].lower())
            if value is None:
                raise WebhookRejected(f"no {part[len(HEADER_PLACEHOLDER):-1]} header for the signed string")
            parts.append(value.encode("utf-8"))
            continue
        parts.append(values.get(part, part.encode()))
    return b"".join(parts)


def _encode(digest: bytes, encoding: str) -> str:
    return digest.hex() if encoding == "hex" else base64.b64encode(digest).decode()


def _lower_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    return {key.lower(): value for key, value in headers.items()}


def _split_parts(value: str, separator: str = ",", delimiter: str = "=") -> List[Tuple[str, str]]:
    """The (key, value) pairs of a header such as "t=1700000000,v1=abc,v1=def" (or, with a space separator and
    a comma delimiter, "v1,abc v1,def"), in order."""
    pairs = []
    for item in value.split(separator):
        key, sep, part = item.strip().partition(delimiter)
        if sep:
            pairs.append((key.strip(), part.strip()))
    return pairs


def verify_signature(
    scheme: SignatureScheme,
    *,
    secret: str,
    headers: Mapping[str, str],
    body: bytes,
    method: str,
    url: str,
    now: Optional[float] = None,
) -> None:
    """Return None when the delivery is signed with secret; otherwise raise WebhookRejected."""
    received_headers = _lower_headers(headers)
    if scheme.path:
        received = _body_text(body, scheme.path)
    else:
        received = received_headers.get((scheme.header or "").lower())
    if not received:
        raise WebhookRejected("no signature header")
    if scheme.prefix:
        if not received.startswith(scheme.prefix):
            raise WebhookRejected("signature prefix missing")
        received = received[len(scheme.prefix):]

    if scheme.kind == KIND_TOKEN:
        if not hmac.compare_digest(received.encode("utf-8"), secret.encode("utf-8")):
            raise WebhookRejected("token does not match")
        return

    if scheme.kind == KIND_PUBLIC_KEY:
        message = _signed_bytes(scheme.signed, body=body, method=method, url=url, timestamp="",
                                headers=received_headers)
        _check_ed25519(received, public_key_hex=secret, message=message)
        return

    candidates = [received]
    from_parts: Optional[str] = None
    if scheme.parts is not None:
        pairs = _split_parts(received, scheme.parts.separator, scheme.parts.delimiter)
        candidates = [value for key, value in pairs if key == scheme.parts.signature]
        if not candidates:
            raise WebhookRejected("no signature part")
        if scheme.parts.timestamp:
            from_parts = next((value for key, value in pairs if key == scheme.parts.timestamp), None)

    timestamp_value = ""
    if scheme.timestamp is not None:
        if scheme.parts and scheme.parts.timestamp:
            raw = from_parts
        elif scheme.timestamp.path:
            raw = _body_text(body, scheme.timestamp.path)
        else:
            raw = received_headers.get((scheme.timestamp.header or "").lower())
        if not raw:
            raise WebhookRejected("no timestamp header")
        try:
            number = int(raw)
        except ValueError:
            raise WebhookRejected("timestamp is not a number") from None
        seconds = number / 1000 if scheme.timestamp.unit == "ms" else number
        if not within_tolerance(seconds, scheme.timestamp.tolerance_seconds, now):
            raise WebhookRejected("timestamp outside the tolerance window")
        timestamp_value = raw

    signed = _signed_bytes(scheme.signed, body=body, method=method, url=url, timestamp=timestamp_value,
                           headers=received_headers)
    try:
        key = _key(scheme, secret)
    except ValueError as exc:
        raise WebhookRejected(str(exc)) from None
    digest = hmac.new(key, signed, ALGORITHMS[scheme.algorithm]).digest()
    expected = _encode(digest, scheme.encoding).encode("utf-8")
    # Every candidate is compared, so the time taken does not tell which one matched.
    matches = [hmac.compare_digest(candidate.encode("utf-8"), expected) for candidate in candidates]
    if not any(matches):
        raise WebhookRejected("signature does not match")


def _check_ed25519(signature_hex: str, *, public_key_hex: str, message: bytes) -> None:
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))
        key.verify(bytes.fromhex(signature_hex), message)
    except (ValueError, InvalidSignature) as exc:
        raise WebhookRejected("ed25519 signature does not match") from exc


def verify_client_state(received: Any, expected: str) -> None:
    """Microsoft Graph's check: the clientState in each notification equals the value chosen at
    subscription time. Raises WebhookRejected otherwise."""
    if not isinstance(received, str) or not hmac.compare_digest(received.encode("utf-8"), expected.encode("utf-8")):
        raise WebhookRejected("clientState does not match")


async def read_limited_body(chunks: AsyncIterable[bytes], *, limit: int = MAX_BODY_BYTES) -> bytes:
    """The whole body, read from a stream of chunks, or WebhookTooLarge once it passes limit. The body is
    read before anything parses it, so the raw bytes are the ones that were signed."""
    parts = []
    size = 0
    async for chunk in chunks:
        size += len(chunk)
        if size > limit:
            raise WebhookTooLarge(limit)
        parts.append(chunk)
    return b"".join(parts)


@dataclass(frozen=True)
class HandshakeAnswer:
    body: str
    media_type: str


def answer_handshake(
    handshake: Mapping[str, Any],
    *,
    query: Mapping[str, str],
    body: bytes,
    headers: Optional[Mapping[str, str]] = None,
) -> Optional[HandshakeAnswer]:
    """The answer to a declared handshake, or None when this request is not one.

    kind "query": a request whose query has the parameter gets that value back as text/plain
        (Microsoft Graph: validationToken).
    kind "header": a request that carries the header gets its value back as text/plain
        (Front: x-front-challenge).
    kind "body": a JSON body that has the match fields gets the value at `answer` back as JSON
        (Slack: {"type": "url_verification", "challenge": ...}).
    kind "hmac" is never answered here: see answer_signed_handshake.
    """
    kind = handshake.get("kind")
    if kind == HANDSHAKE_HMAC:
        return None
    if kind == "query":
        token = query.get(handshake["param"])
        if token is None:
            return None
        return HandshakeAnswer(body=token, media_type="text/plain")
    if kind == HANDSHAKE_HEADER:
        wanted = handshake["header"].lower()
        token = next((value for name, value in (headers or {}).items() if name.lower() == wanted), None)
        if token is None:
            return None
        return HandshakeAnswer(body=token, media_type="text/plain")
    if kind == "body":
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(parsed, dict):
            return None
        match = handshake.get("match", {})
        if any(parsed.get(key) != value for key, value in match.items()):
            return None
        answer = parsed.get(handshake["answer"])
        if answer is None:
            return None
        return HandshakeAnswer(body=json.dumps({handshake["answer"]: answer}), media_type="application/json")
    raise ValueError(f"unsupported handshake kind {kind!r}")


def _at(data: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(part)
    return data


def answer_signed_handshake(handshake: Mapping[str, Any], *, secret: str,
                            data: Any) -> Optional[Dict[str, Any]]:
    """The answer to a handshake that is only given after the signature check, or None when the delivery is not one.
    Call it only for a delivery whose signature was checked. Kind "fixed": the body matches, and the answer is the
    declared object (Discord's PING: {"type": 1}). Kind "hmac": a body with the match fields has a string at `value`;
    the answer holds it at `echo` and its HMAC with the secret at `hmac` (Zoom: {"plainToken": ..., "encryptedToken":
    <hex>})."""
    if not isinstance(data, dict):
        return None
    if handshake.get("kind") == HANDSHAKE_FIXED:
        if any(_at(data, key) != value for key, value in (handshake.get("match") or {}).items()):
            return None
        return dict(handshake["answer"])
    if handshake.get("kind") != HANDSHAKE_HMAC:
        return None
    if any(_at(data, key) != value for key, value in (handshake.get("match") or {}).items()):
        return None
    value = _at(data, handshake["value"])
    if not isinstance(value, str) or not value:
        return None
    algorithm = ALGORITHMS[handshake.get("algorithm", SUPPORTED_ALGORITHM)]
    digest = hmac.new(secret.encode("utf-8"), value.encode("utf-8"), algorithm).digest()
    return {handshake["echo"]: value, handshake["hmac"]: _encode(digest, handshake.get("encoding", "hex"))}


def within_tolerance(timestamp_seconds: float, tolerance_seconds: int, now: Optional[float] = None) -> bool:
    current = time.time() if now is None else now
    return abs(current - timestamp_seconds) <= tolerance_seconds
