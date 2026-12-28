# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Best-effort masking of emails, passwords, tokens, and API keys in log text.

Applied once, at the logging filter layer (see middleware/logging_filter.py's
RedactionFilter), so both the shared log file (log tools read it raw) and
monitoring's captured `logs` table see already-redacted text -- no separate
redaction needed by a reader.

Not a substitute for not logging secrets in the first place; this only
guards against accidental exposure in free-text log messages.
"""

import json
import re
from typing import Any, Iterable, Mapping
from urllib.parse import unquote, urlsplit

_EMAIL_PATTERN = re.compile(r"\b([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")

_SECRET_KEY_PATTERN = re.compile(
    # \w*(...)\w* (not \b(...)\b) deliberately matches these as substrings,
    # not whole words -- structured-payload debug logs (hook execution,
    # CRUD params) dump dict reprs like {'token_hash': '...'} verbatim, and
    # a hash/id has no recognizable shape of its own the way an email does,
    # so catching it requires matching the compound *key name*
    # (token_hash, password_hash, session_token, refresh_token, ...) rather
    # than only the bare word "token"/"password". api_key/private_key stay
    # explicit compounds since bare "key" alone is too broad to substring-match.
    r'(?i)\b(\w*(?:password|passwd|pwd|token|secret)\w*|api[_-]?key|private[_-]?key)\b'
    r'["\']?(\s*[:=]\s*)["\']?([^"\'\s,}&]+)["\']?'
)

_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-_.]+")

# Bare provider API key tokens identified by their well-known prefixes.
# Minimum suffix lengths prevent false positives on short test values.
_KNOWN_KEY_PREFIX_PATTERN = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_-]{20,}"           # OpenAI (sk-...) and Anthropic (sk-ant-...)
    r"|AIza[0-9A-Za-z_-]{35}"           # Google API keys (fixed 39-char shape)
    r"|SG\.[A-Za-z0-9_-]{20,}"          # SendGrid
    r"|ghp_[A-Za-z0-9]{36}"             # GitHub personal access tokens
    r"|ghs_[A-Za-z0-9]{36}"             # GitHub service tokens
    r"|glpat-[A-Za-z0-9_-]{20,}"        # GitLab personal access tokens
    r"|xox[bpsa]-[A-Za-z0-9-]{20,}"     # Slack tokens (bot, user, service, app)
    r")"
)


def _mask_email(match: "re.Match") -> str:
    local, domain = match.group(1), match.group(2)
    tld = domain.rsplit(".", 1)[-1]
    return f"{local[:3]}..@..{tld}"


def redact_text(text: str) -> str:
    """Mask emails (jane.doe@example.com -> jan..@..com), password/token/
    api_key/secret key-value pairs, Authorization: Bearer headers, and
    bare provider API key tokens (sk-, AIza, ghp_, ...)."""
    if not text:
        return text
    text = _BEARER_PATTERN.sub("Bearer ***", text)
    text = _KNOWN_KEY_PREFIX_PATTERN.sub("***", text)
    text = _SECRET_KEY_PATTERN.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)
    text = _EMAIL_PATTERN.sub(_mask_email, text)
    return text


def payload_shape(payload: Any) -> str:
    """What a debug log says about request params or a payload: its keys, never its values. A value can be a
    phone number, a one-time code or a record field, none of which the patterns above recognize."""
    if isinstance(payload, dict):
        return f"keys={sorted(str(key) for key in payload)}"
    if isinstance(payload, (list, tuple)):
        return f"{type(payload).__name__} of {len(payload)}"
    return type(payload).__name__


# Environment variable names whose value is a secret. Until every variable is declared
# with a secret flag (env var catalog), the name is the only signal.
_SECRET_NAME_PATTERN = re.compile(
    r"(?i)(PASSWORD|PASSWD|PWD|TOKEN|SECRET|PRIVATE|CREDENTIAL|ASSERTION|_KEY$|_SID$|^KEY$)"
)

# The shell's working directories match PWD above; masking them hides every project path.
_NOT_SECRET_NAMES = {"PWD", "OLDPWD"}

# Shorter values ("1", "true", "dev") are too common to mask without mangling output.
MIN_SECRET_LENGTH = 4

MASK = "***"


def _url_passwords(value: str) -> set:
    """The password in a URL value, as written (percent-encoded) and decoded."""
    try:
        password = urlsplit(value).password
    except ValueError:
        return set()
    return {password, unquote(password)} if password else set()


def secret_values_from_env(env: Mapping[str, str], secret_names: Iterable[str] = ()) -> set:
    """Values in `env` that are secrets: those of variables declared secret (secret_names)
    or with a secret-looking name, and the password inside any URL value
    (redis://:pw@host, mysql://user:pw@host/db)."""
    declared = set(secret_names)
    values = set()
    for name, value in env.items():
        if not value:
            continue
        if name in declared or (name not in _NOT_SECRET_NAMES and _SECRET_NAME_PATTERN.search(name)):
            values.add(value)
        values |= _url_passwords(value)
    return {v for v in values if len(v) >= MIN_SECRET_LENGTH}


class Redactor:
    """Replaces every known secret value in text with ***.

    Pattern-based redact_text() cannot recognise a bare secret (a random API key, a
    password inside a URL); this masks the actual values, including their JSON-escaped
    form, so it works on JSON output too.
    """

    def __init__(self, secret_values: Iterable[str] = ()) -> None:
        forms = set()
        for value in secret_values:
            if len(value) < MIN_SECRET_LENGTH:
                continue
            forms.add(value)
            forms.add(json.dumps(value)[1:-1])
        # Longest first, so a secret that contains another is masked whole.
        self._forms = sorted(forms, key=len, reverse=True)

    @classmethod
    def from_env(cls, env: Mapping[str, str], secret_names: Iterable[str] = ()) -> "Redactor":
        return cls(secret_values_from_env(env, secret_names))

    def mask(self, text: str) -> str:
        """Mask known secret values. Safe on JSON: keys and other values are untouched."""
        if not text:
            return text
        for form in self._forms:
            text = text.replace(form, MASK)
        return text

    def mask_free_text(self, text: str) -> str:
        """For messages and tracebacks: known values, then the redact_text() patterns."""
        return redact_text(self.mask(text))
