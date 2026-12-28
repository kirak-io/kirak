# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The app-level token of an oauth2 instance with grant client_credentials (RFC 6749 section 4.4): no user connects,
the instance has one token from its client id and secret. It is stored as a connection row with no user, so it
shares the encryption, the refresh lease and the call path of a user's connection; renewing it is a new client
credentials grant (OAuth2Integration.refresh_request)."""
from typing import Any, Dict, List

import httpx

from kirak.core.exceptions import KirakException
from kirak.core.provider_check import provider_error_code

from . import store
from .tokens import dotted, expires_at_from, parse_token_response, utc_now

APP_TOKEN_REFUSED = "INTEGRATION_APP_TOKEN_REFUSED"


async def _app_rows(module: Any, provider: Any) -> List[Dict[str, Any]]:
    rows = await store.find(module._kirak, {"integration": provider.name, "user_id__is_null": True})
    return sorted(rows, key=lambda row: row["id"])


def _token(provider: Any, response: httpx.Response) -> Any:
    """The token response's body, or KirakException when the provider refused the client credentials."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.is_success and isinstance(dotted(body, provider.token_path), str):
        return body
    raise KirakException("The provider refused the app's client credentials", code=APP_TOKEN_REFUSED,
                         status_code=502, details={"status": response.status_code,
                                                   "provider_error": provider_error_code(response)})


async def app_row(module: Any, provider: Any) -> Dict[str, Any]:
    """The instance's app token row: the stored one while it is active, else a new token from the client
    credentials. An expiring token is renewed on the call path like a refresh. Two workers that both find no row
    may each save one; the lowest id is used and the other removed."""
    rows = await _app_rows(module, provider)
    if rows and rows[0].get("status") == "active":
        return rows[0]
    async with module.refresh_lock(("app", provider.name)):
        rows = await _app_rows(module, provider)
        if rows and rows[0].get("status") == "active":
            return rows[0]
        body = _token(provider, await provider.app_token_request(provider.value_sets()))
        tokens = parse_token_response(body, provider.token_path, provider.token_fields)
        values = {
            "status": "active",
            "scopes": " ".join(tokens.granted_scopes if tokens.granted_scopes is not None else provider.scopes),
            "expires_at": expires_at_from(tokens.expires_in),
            "last_error": None,
            "refreshed_at": utc_now(),
            **store.sealed(tokens.credentials, None, provider.name, "", {}),
        }
        if rows:
            values["version"] = int(rows[0].get("version") or 0) + 1
            await store.save(module._kirak, rows[0]["id"], values)
        else:
            await store.save(module._kirak, None, {"integration": provider.name, "user_id": None, "account_id": "",
                                                   "connection_values": None, "version": 1, **values})
        rows = await _app_rows(module, provider)
        for extra in rows[1:]:
            await store.remove(module._kirak, extra["id"])
        return rows[0]
