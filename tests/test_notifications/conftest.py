# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import json

import pytest

from kirak.catalog.specs.notifications import OPERATIONS
from kirak.notifications.providers.base import EmailProvider, IMProvider, PushProvider, SMSProvider, WebhookProvider
from tests.operation_results import answers_match_their_results, wrap_operations, wrap_route_answers, wrap_provider_answers

# Every successful answer a notifications test gets must match its operation's declared result. A send
# operation answers with its provider's send() dict, and the provider tests call send() directly.
wrap_operations("kirak.notifications.notifications", OPERATIONS, "kirak.notifications.operations")
wrap_provider_answers("kirak.notifications.services", OPERATIONS, {
    EmailProvider: "send_email", SMSProvider: "send_sms", PushProvider: "send_push", IMProvider: "send_im",
    WebhookProvider: "send_webhook",
}, "send")

wrap_route_answers()

@pytest.fixture(autouse=True)
def _answers_match_their_results(request):
    yield from answers_match_their_results(request)


@pytest.fixture(scope="session")
def firebase_key():
    """An RSA key standing for a Firebase service account's."""
    from cryptography.hazmat.primitives.asymmetric import rsa
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="session")
def firebase_credentials(firebase_key):
    """The credentials_json secret of a firebase provider: a service account key file's contents."""
    from cryptography.hazmat.primitives import serialization
    pem = firebase_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()).decode()
    return json.dumps({
        "type": "service_account",
        "project_id": "proj-1",
        "private_key_id": "key-1",
        "private_key": pem,
        "client_email": "fcm@proj-1.iam.gserviceaccount.com",
    })
