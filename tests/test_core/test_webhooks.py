# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for kirak/core/webhooks.py: signature schemes, timestamp windows, handshakes, clientState and the
body limit. The GitHub vector is the one GitHub publishes in its webhook documentation. The Slack, Shopify
and HubSpot tests check each service's documented rule against an independent computation, because the
documented examples do not include the full bodies needed to replay them exactly."""
import base64
import hashlib
import hmac
import json
import time

import pytest

from kirak.core import webhooks as wh

GITHUB = {"header": "X-Hub-Signature-256", "algorithm": "hmac-sha256", "encoding": "hex",
          "prefix": "sha256=", "signed": "{body}"}
SLACK = {"header": "X-Slack-Signature", "algorithm": "hmac-sha256", "encoding": "hex", "prefix": "v0=",
         "signed": "v0:{timestamp}:{body}",
         "timestamp": {"header": "X-Slack-Request-Timestamp", "tolerance": 300}}
SHOPIFY = {"header": "X-Shopify-Hmac-Sha256", "algorithm": "hmac-sha256", "encoding": "base64",
           "signed": "{body}"}
HUBSPOT_V3 = {"header": "X-HubSpot-Signature-v3", "algorithm": "hmac-sha256", "encoding": "base64",
              "signed": "{method}{url}{body}{timestamp}",
              "timestamp": {"header": "X-HubSpot-Request-Timestamp", "tolerance": 300, "unit": "ms"}}


def _hmac_hex(key: str, data: bytes) -> str:
    return hmac.new(key.encode(), data, hashlib.sha256).hexdigest()


def _hmac_b64(key: str, data: bytes) -> str:
    return base64.b64encode(hmac.new(key.encode(), data, hashlib.sha256).digest()).decode()


class TestGitHub:
    SECRET = "It's a Secret to Everybody"
    BODY = b"Hello, World!"
    SIGNATURE = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"

    def _verify(self, headers, body=BODY, secret=SECRET):
        wh.verify_signature(wh.scheme_from_config(GITHUB), secret=secret, headers=headers,
                            body=body, method="POST", url="https://app.example/hook")

    def test_documented_vector_is_accepted(self):
        self._verify({"X-Hub-Signature-256": self.SIGNATURE})

    def test_header_name_is_case_insensitive(self):
        self._verify({"x-hub-signature-256": self.SIGNATURE})

    def test_wrong_secret_is_rejected(self):
        with pytest.raises(wh.WebhookRejected):
            self._verify({"X-Hub-Signature-256": self.SIGNATURE}, secret="another secret")

    def test_changed_body_is_rejected(self):
        with pytest.raises(wh.WebhookRejected):
            self._verify({"X-Hub-Signature-256": self.SIGNATURE}, body=b"Hello, World?")

    def test_missing_prefix_is_rejected(self):
        with pytest.raises(wh.WebhookRejected):
            self._verify({"X-Hub-Signature-256": self.SIGNATURE.removeprefix("sha256=")})

    def test_missing_header_is_rejected(self):
        with pytest.raises(wh.WebhookRejected):
            self._verify({})


class TestSlack:
    SECRET = "8f742231b10e8888abcd99yyyzzz85a5"
    BODY = b"token=xyzz0WbapA4vBCDEFasx0q6G&team_id=T1DC2JH3J&type=event_callback"

    def _headers(self, ts, body=BODY, secret=SECRET):
        signature = "v0=" + _hmac_hex(secret, f"v0:{ts}:".encode() + body)
        return {"X-Slack-Request-Timestamp": str(ts), "X-Slack-Signature": signature}

    def test_signed_delivery_inside_the_window_is_accepted(self):
        now = 1531420618
        wh.verify_signature(wh.scheme_from_config(SLACK), secret=self.SECRET, headers=self._headers(now),
                            body=self.BODY, method="POST", url="/slack", now=now + 10)

    def test_timestamp_five_minutes_away_is_refused(self):
        ts = 1531420618
        with pytest.raises(wh.WebhookRejected) as ei:
            wh.verify_signature(wh.scheme_from_config(SLACK), secret=self.SECRET, headers=self._headers(ts),
                                body=self.BODY, method="POST", url="/slack", now=ts + 301)
        assert "tolerance" in ei.value.reason

    def test_replayed_body_with_a_new_timestamp_is_refused(self):
        ts = 1531420618
        headers = self._headers(ts)
        headers["X-Slack-Request-Timestamp"] = str(ts + 1)
        with pytest.raises(wh.WebhookRejected):
            wh.verify_signature(wh.scheme_from_config(SLACK), secret=self.SECRET, headers=headers,
                                body=self.BODY, method="POST", url="/slack", now=ts)

    def test_url_verification_is_answered_with_the_challenge(self):
        body = json.dumps({"type": "url_verification", "challenge": "3eZbrw1aBm2rZgRNFdxV2595E9CY3gmdALWMmHkvFXO7tYXAYM8P"}).encode()
        answer = wh.answer_handshake({"kind": "body", "match": {"type": "url_verification"}, "answer": "challenge"},
                                     query={}, body=body)
        assert answer is not None and answer.media_type == "application/json"
        assert json.loads(answer.body) == {"challenge": "3eZbrw1aBm2rZgRNFdxV2595E9CY3gmdALWMmHkvFXO7tYXAYM8P"}

    def test_other_events_are_not_a_handshake(self):
        body = json.dumps({"type": "event_callback", "event": {}}).encode()
        assert wh.answer_handshake({"kind": "body", "match": {"type": "url_verification"}, "answer": "challenge"},
                                   query={}, body=body) is None


class TestShopify:
    SECRET = "client-secret-for-the-app"
    BODY = b'{"id":820982911946154508,"email":"jon@example.com"}'

    def test_base64_hmac_of_the_raw_body_is_accepted(self):
        headers = {"X-Shopify-Hmac-Sha256": _hmac_b64(self.SECRET, self.BODY)}
        wh.verify_signature(wh.scheme_from_config(SHOPIFY), secret=self.SECRET, headers=headers,
                            body=self.BODY, method="POST", url="/shopify")

    def test_a_reformatted_body_is_refused(self):
        headers = {"X-Shopify-Hmac-Sha256": _hmac_b64(self.SECRET, self.BODY)}
        with pytest.raises(wh.WebhookRejected):
            wh.verify_signature(wh.scheme_from_config(SHOPIFY), secret=self.SECRET, headers=headers,
                                body=json.dumps(json.loads(self.BODY)).encode() + b" ", method="POST", url="/s")


class TestHubSpotV3:
    SECRET = "cfc68c0b-4b4e-4ef8-b764-95350e4ea479"
    URL = "https://webhook.site/335453f5-94b3-49d9-b684-a55354d4b8df"
    BODY = b'[{"eventId":531833541,"subscriptionId":3923621,"portalId":48807704}]'

    def test_method_url_body_and_millisecond_timestamp_are_signed(self):
        now_ms = int(time.time() * 1000)
        signed = b"POST" + self.URL.encode() + self.BODY + str(now_ms).encode()
        headers = {"X-HubSpot-Signature-v3": _hmac_b64(self.SECRET, signed),
                   "X-HubSpot-Request-Timestamp": str(now_ms)}
        wh.verify_signature(wh.scheme_from_config(HUBSPOT_V3), secret=self.SECRET, headers=headers,
                            body=self.BODY, method="POST", url=self.URL)

    def test_a_timestamp_older_than_five_minutes_is_refused(self):
        old_ms = int(time.time() * 1000) - 6 * 60 * 1000
        signed = b"POST" + self.URL.encode() + self.BODY + str(old_ms).encode()
        headers = {"X-HubSpot-Signature-v3": _hmac_b64(self.SECRET, signed),
                   "X-HubSpot-Request-Timestamp": str(old_ms)}
        with pytest.raises(wh.WebhookRejected) as ei:
            wh.verify_signature(wh.scheme_from_config(HUBSPOT_V3), secret=self.SECRET, headers=headers,
                                body=self.BODY, method="POST", url=self.URL)
        assert "tolerance" in ei.value.reason


class TestSchemeConfig:
    @pytest.mark.parametrize("config, message", [
        ({"header": "X", "algorithm": "md5"}, "algorithm"),
        ({"header": "X", "encoding": "utf7"}, "encoding"),
        ({"algorithm": "hmac-sha256"}, "header"),
        ({"header": "X", "signed": "{timestamp}"}, "timestamp"),
        ({"header": "X", "timestamp": {"header": "T", "tolerance": 300, "unit": "us"}}, "unit"),
    ])
    def test_unsupported_schemes_are_refused_at_load(self, config, message):
        with pytest.raises(ValueError, match=message):
            wh.scheme_from_config(config)


class TestGraph:
    def test_validation_token_is_echoed_as_plain_text(self):
        answer = wh.answer_handshake({"kind": "query", "param": "validationToken"},
                                     query={"validationToken": "Validation: testing 123"}, body=b"")
        assert answer == wh.HandshakeAnswer(body="Validation: testing 123", media_type="text/plain")

    def test_a_request_without_the_token_is_not_a_handshake(self):
        assert wh.answer_handshake({"kind": "query", "param": "validationToken"}, query={}, body=b"x") is None

    def test_client_state_must_match(self):
        wh.verify_client_state("SecretClientState", "SecretClientState")
        with pytest.raises(wh.WebhookRejected):
            wh.verify_client_state("other", "SecretClientState")
        with pytest.raises(wh.WebhookRejected):
            wh.verify_client_state(None, "SecretClientState")


class TestPublicKey:
    """Discord: an Ed25519 signature over the timestamp header and the body, checked with the public key."""
    SCHEME = {"kind": "public_key", "header": "X-Signature-Ed25519", "signed": "{header.x-signature-timestamp}{body}"}

    def _key(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        private = Ed25519PrivateKey.generate()
        public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        return private, public

    def _verify(self, signature, public, body=b'{"type": 1}', timestamp="1700000000"):
        headers = {"X-Signature-Ed25519": signature, "X-Signature-Timestamp": timestamp}
        wh.verify_signature(wh.scheme_from_config(self.SCHEME), secret=public, headers=headers, body=body,
                            method="POST", url="https://kirak.example/w")

    def test_a_signature_over_timestamp_and_body_is_accepted(self):
        private, public = self._key()
        self._verify(private.sign(b'1700000000{"type": 1}').hex(), public)

    def test_a_signature_over_a_changed_body_is_refused(self):
        private, public = self._key()
        signature = private.sign(b'1700000000{"type": 1}').hex()
        with pytest.raises(wh.WebhookRejected):
            self._verify(signature, public, body=b'{"type": 2}')

    def test_a_signature_that_is_not_hex_is_refused(self):
        _, public = self._key()
        with pytest.raises(wh.WebhookRejected):
            self._verify("not-hex", public)

    def test_a_public_key_scheme_takes_no_prefix_or_timestamp_window(self):
        with pytest.raises(ValueError, match="only takes"):
            wh.scheme_from_config({"kind": "public_key", "header": "X", "prefix": "v1="})


class TestBodyLimit:
    async def _chunks(self, *parts):
        for part in parts:
            yield part

    async def test_body_within_the_limit_is_returned_whole(self):
        body = await wh.read_limited_body(self._chunks(b"abc", b"def"), limit=10)
        assert body == b"abcdef"

    async def test_body_over_the_limit_is_refused_with_413(self):
        with pytest.raises(wh.WebhookTooLarge) as ei:
            await wh.read_limited_body(self._chunks(b"a" * 6, b"b" * 6), limit=10)
        assert ei.value.status_code == 413


class TestRejection:
    def test_every_reason_has_the_same_public_message(self):
        rejected = wh.WebhookRejected("timestamp outside the tolerance window")
        assert rejected.message == "Invalid webhook signature"
        assert rejected.status_code == 401
        assert "tolerance" not in rejected.message


class TestHeaderHandshake:
    """Front checks a webhook URL with a header (x-front-challenge) whose value must come back."""

    def test_the_header_value_is_echoed_as_plain_text(self):
        answer = wh.answer_handshake({"kind": "header", "header": "x-front-challenge"}, query={}, body=b"",
                                     headers={"X-Front-Challenge": "ch-1"})
        assert answer == wh.HandshakeAnswer(body="ch-1", media_type="text/plain")

    def test_a_request_without_the_header_is_not_a_handshake(self):
        assert wh.answer_handshake({"kind": "header", "header": "x-front-challenge"}, query={}, body=b"{}",
                                   headers={"content-type": "application/json"}) is None
