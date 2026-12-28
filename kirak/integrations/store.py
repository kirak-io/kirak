# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The integration_connections rows: reads and writes through the CRUD engine as the system user (the
model's access rules keep every other caller away from `credentials`), and encryption of the credentials
bound to the row they belong to."""
import json
from typing import Any, Dict, List, Optional

from datetime import datetime

from kirak.core import crypto
from kirak.core.context import as_system

MODEL = "integration_connections"
ROW_LIMIT = 1000
EPOCH = datetime(1970, 1, 1)
DATETIME_FIELDS = ("expires_at", "refresh_expires_at", "refresh_lease_until", "last_used_at", "refreshed_at", "received_at", "created_at",
                   "updated_at")


def aad(user_id: Any, integration: str, account_id: str, connection_values: Optional[Dict[str, Any]]) -> str:
    """The associated data of a row's credentials. A ciphertext copied to another row, user or integration,
    or one whose connection values were edited, does not decrypt."""
    values = json.dumps(connection_values or {}, sort_keys=True, separators=(",", ":"))
    return f"{user_id}:{integration}:{account_id or ''}:{values}"


def row_aad(row: Dict[str, Any]) -> str:
    return aad(row["user_id"], row["integration"], row.get("account_id"), row.get("connection_values"))


def read_credentials(row: Dict[str, Any]) -> Dict[str, Any]:
    """The decrypted credentials of a row. Raises ENCRYPTION_KEY_UNKNOWN when they do not decrypt."""
    return crypto.decrypt(row.get("credentials") or "", row_aad(row))


def as_datetimes(row: Dict[str, Any]) -> Dict[str, Any]:
    """Datetime columns as UTC datetimes without a time zone, as the module compares them; fetch
    returns them as text."""
    for field in DATETIME_FIELDS:
        value = row.get(field)
        if isinstance(value, str):
            row[field] = datetime.fromisoformat(value).replace(tzinfo=None)
    return row


async def find(kirak: Any, filters: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Rows matching the filters, with their credentials, read as the system user."""
    with as_system():
        result = await kirak.fetch(MODEL, filters, limit=ROW_LIMIT)
    return [as_datetimes(row) for row in result.get("data") or []]


async def save(kirak: Any, row_id: Optional[Any], values: Dict[str, Any]) -> Any:
    """Create a row, or update the one with row_id; returns the row's id."""
    with as_system():
        if row_id is not None:
            await kirak.update(MODEL, {"id": row_id}, values)
            return row_id
        result = await kirak.create(MODEL, {"refresh_lease_until": EPOCH, **values})
    return created_id(result)


def created_id(result: Dict[str, Any]) -> Any:
    """The id of a row a create returned: a single create answers {"id"}, a bulk one inserted_ids."""
    data = result.get("data", result) or {}
    if "id" in data:
        return data["id"]
    return (data.get("inserted_ids") or [None])[0]


async def count(kirak: Any, filters: Dict[str, Any]) -> int:
    with as_system():
        result = await kirak.count(MODEL, filters)
    return int((result.get("data") or {}).get("count") or 0)


async def update_where(kirak: Any, where: Dict[str, Any], data: Dict[str, Any]) -> int:
    """Update the rows matching where (the lease and version checks of a refresh); returns how many changed."""
    with as_system():
        result = await kirak.update(MODEL, where, data)
    return int((result.get("data") or {}).get("updated_count") or 0)


async def remove(kirak: Any, row_id: Any) -> None:
    with as_system():
        await kirak.destroy(MODEL, {"id": row_id})


def sealed(credentials: Dict[str, Any], user_id: Any, integration: str, account_id: str,
           connection_values: Dict[str, Any]) -> Dict[str, Any]:
    """The columns that hold the credentials: the ciphertext, its key id, and the AAD it was sealed with."""
    token = crypto.encrypt(credentials, aad(user_id, integration, account_id, connection_values))
    return {"credentials": token, "key_id": crypto.key_id_of(token)}
