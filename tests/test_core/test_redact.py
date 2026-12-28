# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/core/redact.py -- PII masking in log text."""

from kirak.core.redact import redact_text


class TestEmailMasking:
    def test_masks_email_keeping_first_three_chars_and_tld(self):
        assert redact_text("contact email@example.com now") == "contact ema..@..com now"

    def test_masks_multiple_emails(self):
        text = "from alice@a.com to bob@b.io"
        result = redact_text(text)
        assert "alice@a.com" not in result
        assert "bob@b.io" not in result
        assert "ali..@..com" in result
        assert "bob..@..io" in result

    def test_no_email_is_unchanged(self):
        assert redact_text("no addresses here") == "no addresses here"


class TestSecretKeyMasking:
    def test_masks_password_key_value(self):
        assert redact_text('password=hunter2') == "password=***"

    def test_masks_quoted_json_style_secret(self):
        result = redact_text('{"api_key": "sk_live_abc123"}')
        assert "sk_live_abc123" not in result
        assert "api_key" in result

    def test_masks_token_case_insensitive(self):
        assert redact_text("Token: abc.def.ghi") == "Token: ***"

    def test_masks_bearer_header(self):
        assert redact_text("Authorization: Bearer abc123xyz") == "Authorization: Bearer ***"

    def test_masks_compound_key_token_hash(self):
        # Real leak this test locks in: hook-execution debug logs dump the
        # whole payload dict, e.g. {'token_hash': 'ca3ada...'} -- the bare
        # \btoken\b pattern doesn't match "token_hash" as one word (no
        # boundary before the underscore), so this slipped through raw.
        text = "payload={'token_hash': 'ca3adadf95b1cac519ef8900677117d87e0b98dfb40ea79a5a1aa65fa3f56955'}"
        result = redact_text(text)
        assert "ca3adadf95b1cac519ef8900677117d87e0b98dfb40ea79a5a1aa65fa3f56955" not in result
        assert "token_hash" in result

    def test_masks_compound_key_password_hash(self):
        result = redact_text("{'password_hash': '$2b$12$abcdefghijklmnopqrstuv'}")
        assert "$2b$12$abcdefghijklmnopqrstuv" not in result

    def test_masks_compound_key_session_token(self):
        result = redact_text("session_token=sTk_9f8e7d6c5b4a")
        assert "sTk_9f8e7d6c5b4a" not in result

    def test_masks_compound_key_client_secret(self):
        result = redact_text("client_secret: 'whsec_abcdefg12345'")
        assert "whsec_abcdefg12345" not in result


class TestKnownKeyPrefixMasking:
    def test_openai_key_masked(self):
        text = "key sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg1234"
        result = redact_text(text)
        assert "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg1234" not in result
        assert "***" in result

    def test_anthropic_key_masked(self):
        text = "auth failed: sk-ant-api03-AAABBBCCCDDDEEEFFFGGGHHH00001111222233334444"
        result = redact_text(text)
        assert "sk-ant-api03-" not in result
        assert "***" in result

    def test_google_api_key_masked(self):
        # AIza + exactly 35 chars = 39-char key
        text = "key=AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ1234567"
        result = redact_text(text)
        assert "AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ1234567" not in result

    def test_sendgrid_key_masked(self):
        text = "SG.ABCDEFGHIJKLMNOPQRSTUVabcdefghijklmnop"
        result = redact_text(text)
        assert "SG.ABCDEFGHIJKLMNOPQRSTUVabcdefghijklmnop" not in result

    def test_github_pat_masked(self):
        text = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890ab"
        result = redact_text(text)
        assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890ab" not in result

    def test_slack_bot_token_masked(self):
        text = "token=xoxb-123456789012-123456789012-ABCDEFGHIJKLMNOPQRSTUVWXYZabc"
        result = redact_text(text)
        assert "xoxb-123456789012" not in result
        assert "***" in result

    def test_gitlab_pat_masked(self):
        text = "glpat-ABCDEFGHIJKLMNOPQRSTUVWXYZabcde"
        result = redact_text(text)
        assert "glpat-ABCDEFGHIJKLMNOPQRSTUVWXYZabcde" not in result

    def test_short_sk_prefix_not_masked(self):
        # "sk-test" is only 7 chars total -- below the 23-char minimum
        assert redact_text("sk-test") == "sk-test"

    def test_key_in_json_style_body_masked(self):
        # Simulates a provider error body that echoes the API key
        body = '{"error": "invalid api key sk-ant-api03-AAABBBCCCDDDEEEFFFGGGHHH00001111222233334444"}'
        result = redact_text(body)
        assert "sk-ant-api03-" not in result


class TestCombined:
    def test_masks_email_and_password_in_same_message(self):
        result = redact_text("login failed for user@example.com password=wrongpass")
        assert "user@example.com" not in result
        assert "wrongpass" not in result
        assert "use..@..com" in result

    def test_empty_string_is_unchanged(self):
        assert redact_text("") == ""
