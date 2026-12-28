# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
TikTok OAuth2 backend for social-core.

TikTok's v2 API differs from standard OAuth2:
  - Auth and token params use 'client_key' instead of 'client_id'
  - Scopes are comma-separated
  - No email in user info: auth.social.tiktok.allow_no_email creates the account without one
"""
from social_core.backends.oauth import BaseOAuth2
from social_core.exceptions import AuthCredentialError


class TikTokOAuth2(BaseOAuth2):
    name = "tiktok"

    AUTHORIZATION_URL = "https://www.tiktok.com/v2/auth/authorize/"
    ACCESS_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
    ACCESS_TOKEN_METHOD = "POST"
    ACCESS_TOKEN_PAYLOAD = "form"

    REDIRECT_STATE = False
    STATE_PARAMETER = True

    DEFAULT_SCOPE = ["user.info.basic"]
    SCOPE_SEPARATOR = ","

    _USER_INFO_URL = "https://open.tiktokapis.com/v2/user/info/"
    _USER_INFO_FIELDS = "open_id,union_id,avatar_url,display_name"

    EXTRA_DATA = [
        ("open_id", "open_id"),
        ("refresh_token", "refresh_token"),
        ("expires_in", "expires_in"),
    ]

    def auth_params(self, state=None):
        """TikTok requires 'client_key' instead of the standard 'client_id'."""
        client_key, _ = self.get_key_and_secret()
        params = {
            "client_key": client_key,
            "redirect_uri": self.get_redirect_uri(state),
            "response_type": "code",
        }
        if self.STATE_PARAMETER and state:
            params["state"] = state
        params.update(self.get_scope_argument())
        return params

    def auth_complete_params(self, state=None):
        """Token exchange also uses 'client_key' (not 'client_id')."""
        client_key, client_secret = self.get_key_and_secret()
        return {
            "client_key": client_key,
            "client_secret": client_secret,
            "code": self.data.get("code", ""),
            "grant_type": "authorization_code",
            "redirect_uri": self.get_redirect_uri(state),
        }

    def user_data(self, access_token, *args, **kwargs):
        response = self.get_json(
            self._USER_INFO_URL,
            params={"fields": self._USER_INFO_FIELDS},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        error = response.get("error", {})
        if error.get("code") != "ok":
            raise AuthCredentialError(self, error.get("message", "TikTok user info request failed"),
                                      code="credential_rejected", stage="user_info")
        return response.get("data", {}).get("user", {})

    def get_user_id(self, details, response):
        return response.get("open_id") or details.get("open_id")

    def get_user_details(self, response):
        open_id = response.get("open_id", "")
        display_name = response.get("display_name", "")
        name_parts = display_name.split(" ", 1)
        first_name = name_parts[0] if name_parts else ""
        last_name = name_parts[1] if len(name_parts) > 1 else ""

        return {
            "username": open_id,
            "email": "",
            "fullname": display_name,
            "first_name": first_name,
            "last_name": last_name,
            "open_id": open_id,
            "avatar_url": response.get("avatar_url", ""),
        }
