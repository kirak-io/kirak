# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Instagram OAuth2 backend for social-core ("Instagram API with Instagram Login").

social-core's backend sends no scope, which Instagram's current login refuses, and it appends
?redirect_state= to the redirect URI. Instagram drops that query on the redirect and then rejects
the token request that still carries it ("Please make sure your redirect_uri is identical to the
one you used in the OAuth dialog request"). This backend asks for `instagram_business_basic` and
sends the redirect URI as registered; Kirak's own signed `state` is the CSRF check.

Instagram returns an id and a username, never an email: auth.social.instagram.allow_no_email
creates the account without one.
"""
from social_core.backends.instagram import InstagramOAuth2


class KirakInstagramOAuth2(InstagramOAuth2):
    name = "instagram"
    DEFAULT_SCOPE = ["instagram_business_basic"]
    REDIRECT_STATE = False
