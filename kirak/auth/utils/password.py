# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Password utility functions for hashing and verification
"""
import asyncio
import logging
import os
import re
import json
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, Tuple
from datetime import datetime, timezone

try:
    import bcrypt
    BCRYPT_AVAILABLE = True
except ImportError:
    BCRYPT_AVAILABLE = False

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

# kirak.json auth.bcrypt_rounds when it is not set (about 0.25 s per hash on a current CPU)
DEFAULT_BCRYPT_ROUNDS = 12

# bcrypt is slow on purpose and releases the GIL, so it runs in threads: on the event loop
# each hash would stop every other request of the worker. Its own pool, one thread per CPU,
# so a burst of logins waits for a thread instead of filling the default executor.
_bcrypt_executor: Optional[ThreadPoolExecutor] = None


def _executor() -> ThreadPoolExecutor:
    global _bcrypt_executor
    if _bcrypt_executor is None:
        _bcrypt_executor = ThreadPoolExecutor(max_workers=os.cpu_count() or 2, thread_name_prefix="kirak-bcrypt")
    return _bcrypt_executor


async def _in_bcrypt_thread(func, *args):
    return await asyncio.get_running_loop().run_in_executor(_executor(), func, *args)


async def hash_password(password: str, rounds: int = DEFAULT_BCRYPT_ROUNDS) -> str:
    """
    Hash password using bcrypt, off the event loop

    Args:
        password: Plain text password
        rounds: bcrypt cost factor (from kirak.json auth.bcrypt_rounds)

    Returns:
        Hashed password string

    Raises:
        ImportError: If bcrypt is not available
    """
    if not BCRYPT_AVAILABLE:
        raise ImportError("bcrypt library not installed. Install with: pip install bcrypt")

    salt = bcrypt.gensalt(rounds=rounds)
    hashed = await _in_bcrypt_thread(bcrypt.hashpw, password.encode('utf-8'), salt)
    return hashed.decode('utf-8')


async def verify_password(password: str, stored_hash: str) -> bool:
    """
    Verify password against stored hash, off the event loop
    """
    if not password or not stored_hash:
        logger.warning("verify_password called with empty password or hash")
        return False

    # Strip any whitespace
    stored_hash = stored_hash.strip()

    if not stored_hash.startswith(('$2a$', '$2b$', '$2x$', '$2y$')):
        logger.warning("verify_password: stored hash is not a recognized bcrypt hash")
        return False

    if not BCRYPT_AVAILABLE:
        logger.error("verify_password: bcrypt library not available")
        return False

    if len(password.encode("utf-8")) > _MAX_PASSWORD_BYTES:
        return False  # no stored password is longer: the rules refuse one when it is set

    try:
        return await _in_bcrypt_thread(bcrypt.checkpw, password.encode('utf-8'), stored_hash.encode('utf-8'))
    except Exception as e:
        logger.error("verify_password: bcrypt error: %s", e)
        return False

_MIN_PASSWORD_LENGTH = 12
# bcrypt reads at most 72 bytes; bcrypt 5 raises on longer input instead of cutting it off
_MAX_PASSWORD_BYTES = 72


def validate_password_requirements(password: str, complexity_enabled: bool = True) -> Tuple[bool, str]:
    """
    Validate password meets minimum requirements.

    Args:
        password: The password to validate.
        complexity_enabled: From kirak.json auth.password_complexity. When False,
            only the minimum length is enforced.
    """
    if len(password) < _MIN_PASSWORD_LENGTH:
        return False, f"Password must be at least {_MIN_PASSWORD_LENGTH} characters long"

    if len(password.encode("utf-8")) > _MAX_PASSWORD_BYTES:
        return False, (f"Password must not be longer than {_MAX_PASSWORD_BYTES} bytes "
                       f"({_MAX_PASSWORD_BYTES} plain ASCII characters, fewer with accented letters or symbols)")

    if not complexity_enabled:
        logger.warning(
            "Password complexity enforcement is disabled (auth.password_complexity=false). "
            "This may not meet security policy requirements."
        )
        return True, ""

    if not re.search(r'[A-Z]', password):
        return False, "Password must contain at least one uppercase letter"

    if not re.search(r'[a-z]', password):
        return False, "Password must contain at least one lowercase letter"

    if not re.search(r'\d', password):
        return False, "Password must contain at least one number"

    # Anything that is not a letter or a digit: \W misses the underscore, so it is added.
    if not re.search(r'[\W_]', password):
        return False, ("Password must contain at least one special character "
                       "(any character that is not a letter or a digit, for example ! @ # - _ +)")

    return True, ""

def compare_passwords(password: str, confirm_password: str) -> Tuple[bool, str]:
    """
    Compare password and confirmation password
    
    Args:
        password: Original password
        confirm_password: Confirmation password
        
    Returns:
        Tuple of (matches: bool, error_message: str)
    """
    if password != confirm_password:
        return False, "Password and confirmation password do not match"
    return True, ""

def validate_reset_token(token: str, fernet_key: str) -> tuple[dict, str]:
    """
    Validate and decrypt reset token
    
    Returns:
        Tuple of (decrypted_data: dict, error_message: str)
    """
    try:
        f = Fernet(fernet_key)
        decrypted_data = json.loads(f.decrypt(token.encode()).decode())
        
        if decrypted_data['exp'] < datetime.now(timezone.utc).timestamp():
            return None, "Reset link has expired"

        return decrypted_data, ""
        
    except InvalidToken:
        return None, "Invalid reset token"
    except Exception as e:
        logger.warning("validate_reset_token: unexpected error: %s", e)
        return None, "Invalid or expired reset link"