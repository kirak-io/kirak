# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""In-app notification inbox manager."""

from typing import Dict, Any, List
from datetime import datetime, timezone

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response


class NotificationInbox:
    """
    Manages in-app notification inbox for users.

    All methods take a single params dict and return the standard Kirak envelope.
    """

    def __init__(self, kirak_instance):
        self.kirak = kirak_instance

    # ===========================================================
    # Create Operations
    # ===========================================================

    async def create(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create new in-app notification.

        Args:
            params: {
                'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a',
                'type': 'order_shipped',
                'title': 'Order Shipped',
                'message': 'Your order has shipped',
                'data': {'order_id': 123},
                'link': '/orders/123'
            }

        Created as system: only system and admin may create in the `notifications` model, and a
        send is often made while a signed-in user's request runs (a hook, a custom route). The
        REST send routes are admin-only, and reads keep their per-user rule.
        """
        with as_system():
            return await self.kirak.create("notifications", params)

    async def create_bulk(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create same notification for multiple users.

        Args:
            params: {
                'user_ids': [1, 2, 3],
                'notification_data': {'type': 'info', 'title': '...', 'message': '...'}
            }

        Raises KirakException (propagated from the first failing create() call).
        Returns create_success_response(data={"created_count": N, "results": [...]}).
        """
        user_ids: List[str] = params["user_ids"]
        notification_data: Dict[str, Any] = params["notification_data"]

        results = []
        for user_id in user_ids:
            result = await self.create({**notification_data, "user_id": user_id})
            results.append(result)

        return create_success_response(data={
            "created_count": len(results),
            "results": results,
        })

    # ===========================================================
    # Fetch Operations
    # ===========================================================

    async def fetch_unread(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Fetch unread notifications for user.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'limit': 50}
        """
        return await self.kirak.fetch("notifications", {
            "user_id": params["user_id"],
            "read_at__is_null": True,
        }, limit=params.get("limit", 50), order_by="-created_at")

    async def fetch_all(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Fetch all notifications for user (read and unread).

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'limit': 50, 'offset': 0}
        """
        return await self.kirak.fetch("notifications", {"user_id": params["user_id"]}, limit=params.get("limit", 50),
                                      offset=params.get("offset", 0), order_by="-created_at")

    async def fetch_by_type(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Fetch notifications of specific type.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'type': 'info', 'limit': 50}
        """
        return await self.kirak.fetch("notifications", {
            "user_id": params["user_id"],
            "type": params["type"],
        }, limit=params.get("limit", 50), order_by="-created_at")

    async def count_unread(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Get count of unread notifications.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}

        Returns:
            Envelope with data.count (int).
        """
        return await self.kirak.count("notifications", {
            "user_id": params["user_id"],
            "read_at__is_null": True,
        })

    # ===========================================================
    # Update Operations
    # ===========================================================

    async def mark_read(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Mark single notification as read.

        Args:
            params: {'notification_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001', 'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}
        """
        return await self.kirak.update("notifications", {
            "id": params["notification_id"],
            "user_id": params["user_id"],
        }, {"read_at": datetime.now(timezone.utc).isoformat()})

    async def mark_all_read(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Mark all user's notifications as read.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}
        """
        return await self.kirak.update("notifications", {
            "user_id": params["user_id"],
            "read_at__is_null": True,
        }, {"read_at": datetime.now(timezone.utc).isoformat()})

    async def mark_unread(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Mark notification as unread.

        Args:
            params: {'notification_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001', 'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}
        """
        return await self.kirak.update("notifications", {
            "id": params["notification_id"],
            "user_id": params["user_id"],
        }, {"read_at": None})

    # ===========================================================
    # Delete Operations
    # ===========================================================

    async def delete(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Soft delete notification.

        Args:
            params: {'notification_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001', 'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}
        """
        return await self.kirak.delete("notifications", {
            "id": params["notification_id"],
            "user_id": params["user_id"],
        })

    async def delete_all_read(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Delete all read notifications for user.

        Args:
            params: {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}
        """
        return await self.kirak.delete("notifications", {
            "user_id": params["user_id"],
            "read_at__is_not_null": True,
        })
