# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Auth module secrets -- loaded from environment variables only.

Non-secret auth configuration (token expiry, algorithm, OAuth client IDs,
feature flags, cookie settings) lives in kirak.json under the "auth" key.

Social provider secrets use social-core's native convention:
SOCIAL_AUTH_<BACKEND>_SECRET (e.g. SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET).
"""

from typing import Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AuthConfig(BaseSettings):
    """
    Auth module secrets. All fields are read from env vars with KIRAK_AUTH_ prefix.

    Non-secret config is in kirak.json -> auth section.

    Required:
        KIRAK_AUTH_JWT_SECRET_KEY

    Optional:
        KIRAK_AUTH_VERIFICATION_KEY         -- Fernet key for email verification links
    """

    model_config = SettingsConfigDict(
        env_prefix="KIRAK_AUTH_",
        env_file=".env",
        case_sensitive=False,
        extra="ignore",
    )

    jwt_secret_key: Optional[str] = None
    jwt_refresh_secret_key: Optional[str] = None
    verification_key: Optional[str] = None

    @field_validator('verification_key')
    @classmethod
    def _validate_fernet_key(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        try:
            from cryptography.fernet import Fernet as _Fernet
            _Fernet(v.encode())
        except Exception as exc:
            raise ValueError(f"KIRAK_AUTH_VERIFICATION_KEY is not a valid Fernet key: {exc}")
        return v
