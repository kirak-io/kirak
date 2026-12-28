# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Bitbucket Cloud OAuth2 backend for social-core.

social-core sends the access token in the URL (?access_token=...). Bitbucket Cloud refuses that
and answers 401, so no sign-in could finish. This backend sends it in an Authorization header.
"""
from social_core.backends.bitbucket import BitbucketOAuth2


class KirakBitbucketOAuth2(BitbucketOAuth2):
    name = "bitbucket-oauth2"

    _USER_URL = "https://api.bitbucket.org/2.0/user"
    _EMAILS_URL = "https://api.bitbucket.org/2.0/user/emails"

    def _get_user(self, access_token=None):
        return self.get_json(self._USER_URL, headers={"Authorization": f"Bearer {access_token}"})

    def _get_emails(self, access_token=None):
        return self.get_json(self._EMAILS_URL, headers={"Authorization": f"Bearer {access_token}"})
