# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from ..core.base_module import BaseModule
from ..core.providers import ProviderSet
from typing import Any, Dict, Optional
from .providers.registry import CHANNELS, create_notification_registries
from .router import get_router
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException

ENV_PREFIX = "KIRAK_NOTIFICATION"
# Channels send_multi dispatches to (provider channels plus the in-app inbox)
MULTI_CHANNELS = CHANNELS + ("in_app",)


class Notifications(BaseModule):
    """
    Notifications module with named, lazily created providers per channel.

    Each channel (email, sms, push, im, webhook) has its own set of provider instances and
    its own default, declared in kirak.json:

        "notifications": {
            "email": {
                "default_provider": "ses",
                "providers": {
                    "ses":  {"type": "aws_ses", "aws_region": "us-east-1"},
                    "smtp": {"type": "smtp", "smtp_host": "smtp.example.com"}
                }
            },
            "sms": {"default_provider": "sns", "providers": {"sns": {"type": "aws_sns"}}}
        }

    send_email / send_sms / send_push / send_im / send_webhook take an optional
    "provider" (an instance name in that channel); omitted means the channel's default_provider.
    Providers are loaded only when first used, avoiding import errors when
    optional dependencies (twilio, aioapns) are not installed. Secrets
    come from KIRAK_NOTIFICATION_<CHANNEL>_<INSTANCE>_<FIELD>. A channel with no
    providers is simply not available.
    """

    def __init__(self, kirak_instance=None, auth=None):
        super().__init__(auth=auth)
        self._config = None

        self._inbox = None
        self._preferences = None

        self.kirak = kirak_instance

        self._registries = create_notification_registries()
        self._provider_sets = self._build_provider_sets()

    def _setup_module(self):
        # The notifications model is not given models.json and thus it doesn't have model names for routes and hooks.
        # All the routes and hooks with with a default model name called notifications.
        self.model_name = "notifications"
        self.slug = "notifications"
        self._default_model = "notifications"  # Enable shorthand hook syntax: @kirak.notifications.hook("after_send_email")

        # Import and register operations for hook support
        from .operations.send_email import _send_email
        from .operations.send_sms import _send_sms
        from .operations.send_push import _send_push
        from .operations.send_im import _send_im
        from .operations.send_webhook import _send_webhook
        from .operations.send_inbox import _send_inbox

        self.operations = {
            "_send_email": _send_email,
            "_send_sms": _send_sms,
            "_send_push": _send_push,
            "_send_im": _send_im,
            "_send_webhook": _send_webhook,
            "_send_inbox": _send_inbox,
        }

    async def purge_account(self, user_id: Any) -> None:
        """The user's inbox (soft-deleted messages too) and preferences."""
        from kirak.core.context import as_system
        with as_system():
            await self.kirak.destroy("notifications", {"user_id": user_id})
            await self.kirak.destroy("notification_preferences", {"user_id": user_id})

    @property
    def config(self):
        """Lazy-load configuration on first access: non-secrets from manifest, secrets from env."""
        if self._config is None:
            from kirak.core.merged_config import MergedConfig
            self._config = MergedConfig(self._manifest_section(), None)
        return self._config

    def _manifest_section(self):
        from kirak.core.manifest import NotificationsManifest
        if self.kirak and hasattr(self.kirak, "manifest"):
            return self.kirak.manifest.notifications
        return NotificationsManifest()

    def _build_provider_sets(self) -> Dict[str, ProviderSet]:
        manifest = self._manifest_section()
        sets = {}
        for channel in CHANNELS:
            section = getattr(manifest, channel) or {}
            sets[channel] = ProviderSet(
                self._registries[channel],
                section.get("default_provider"),
                section.get("providers"),
                module=self,
                env_prefix=f"{ENV_PREFIX}_{channel.upper()}",
                required=False,
            )
        return sets

    def provider_sets(self) -> list:
        return list(self._provider_sets.values())

    def register_provider(self, channel: str, type_name: str, cls: Optional[type] = None) -> Any:
        """
        Register a custom provider class for a channel ("email", "sms", "push", "im" or "webhook"),
        usable as "type" in that channel's kirak.json providers. Call from
        on_kirak_ready. Omit cls to use as a decorator.
        """
        if channel not in self._registries:
            raise ValueError(f"Unknown notification channel '{channel}'. Use one of: {', '.join(CHANNELS)}")
        return self._registries[channel].register(type_name, cls)

    def has_provider(self, channel: str) -> bool:
        """True when kirak.json lists at least one provider for the channel ("email", "sms", ...)."""
        provider_set = self._provider_sets.get(channel)
        return provider_set is not None and bool(provider_set.names)

    def _get_email_provider(self, name: Optional[str] = None):
        """Return the named email provider instance, or the email default when name is None."""
        return self._provider_sets["email"].get(name)

    def _get_sms_provider(self, name: Optional[str] = None):
        """Return the named SMS provider instance, or the SMS default when name is None."""
        return self._provider_sets["sms"].get(name)

    def _get_push_provider(self, name: Optional[str] = None):
        """Return the named push provider instance, or the push default when name is None."""
        return self._provider_sets["push"].get(name)

    def _get_im_provider(self, name: Optional[str] = None):
        """Return the named chat provider instance, or the im default when name is None."""
        return self._provider_sets["im"].get(name)

    def _get_webhook_provider(self, name: Optional[str] = None):
        """Return the named webhook provider instance, or the webhook default when name is None."""
        return self._provider_sets["webhook"].get(name)

    async def _send(self, channel: str, params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Run send_<channel>; when it fails, run on_send_<channel>_error, then raise the error.

        after_send_<channel> runs only on success, so this is the one place a hook sees a
        failed send (a delivery log, an alert, a retry queue).
        """
        operation = f"send_{channel}"
        try:
            return await self.dispatch(self.model_name, operation, params)
        except KirakException as exc:
            provider_set = self._provider_sets.get(channel)
            payload = {
                "params": params,
                "provider": (params or {}).get("provider") or getattr(provider_set, "default", None),
                "error": {"code": exc.code, "message": exc.message, "status_code": exc.status_code,
                          "details": exc.details},
            }
            try:
                await self.run_hooks(self.model_name, f"on_{operation}_error", payload, None)
            except Exception:
                # The send's own error is what the caller must see, not the hook's.
                self._logger.error(f"on_{operation}_error hook failed", exc_info=True)
            raise

    def _has_model(self, name: str) -> bool:
        """Whether the app has this model: the CRUD engine's models, where Kirak's own tables
        (notifications, notification_preferences) are merged. kirak.models holds only the
        app's own, so in-app notifications failed in every app that did not declare the table."""
        engine = getattr(self.kirak, "_crud_engine", None)
        models = getattr(engine, "models", None)
        if models is None:
            models = getattr(self.kirak, "models", None) or {}
        return name in models

    @property
    def inbox(self):
        """
        Access to in-app notification inbox.

        Requires 'notifications' model to be defined and database connection.

        Returns:
            NotificationInbox instance

        Raises:
            KirakException: If database or models not configured (code="INBOX_NOT_CONFIGURED")
        """
        if self._inbox is None:
            if not self.kirak:
                raise KirakException(
                    "In-app notifications require database connection. "
                    "Ensure Kirak is initialized with db_pool and models.",
                    code="INBOX_NOT_CONFIGURED", status_code=500,
                )

            # Check if notifications model exists
            if not self._has_model('notifications'):
                raise KirakException(
                    "In-app notifications require 'notifications' model. "
                    "Add to models.json or use module-provided model.",
                    code="INBOX_NOT_CONFIGURED", status_code=500,
                )

            from .inbox import NotificationInbox
            self._inbox = NotificationInbox(self.kirak)

        return self._inbox

    @property
    def preferences(self):
        """
        Access to user notification preferences.

        Requires 'notification_preferences' model to be defined.
        If database is not available, returns NoOpPreferences (all notifications enabled).

        Returns:
            NotificationPreferences or NoOpPreferences instance
        """
        if self._preferences is None:
            if not self.kirak:
                # Fallback: Return always-enabled preferences manager
                from .preferences import NoOpPreferences
                self._preferences = NoOpPreferences(self._manifest_section().event_types)
                self._logger.warning(
                    "Preferences not available: database not configured. "
                    "All notifications will be sent (no preference checking)."
                )
                return self._preferences

            # Check if notification_preferences model exists
            if not self._has_model('notification_preferences'):
                self._logger.warning(
                    "Preferences model 'notification_preferences' not found. "
                    "Using NoOp preferences (all notifications enabled)."
                )
                from .preferences import NoOpPreferences
                self._preferences = NoOpPreferences(self._manifest_section().event_types)
                return self._preferences

            from .preferences import NotificationPreferences
            self._preferences = NotificationPreferences(self.kirak, self._manifest_section().event_types)

        return self._preferences

    async def send_email(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Send an email using the configured email provider.

        Automatically checks user preferences if user_id is provided.
        Triggers before_send_email and after_send_email hooks.

        Args:
            params: Email parameters including:
                - to: Recipient email address
                - subject: Email subject (required in direct mode)
                - html_body: HTML email body (direct mode)
                - text_body: Plain text email body (direct mode)
                - template_name: Template name (no extension), resolved from notifications/templates/email/ under the assets path
                - template_params: Parameters passed to the template's get_template()
                - from_email: Sender address; falls back to email_from_address in kirak.json
                - provider: (Optional) email provider instance name; the email default if omitted
                - user_id: (Optional) User ID for preference checking
                - event_type: (Optional) Event type for event-level preference checking

        Returns:
            Result dictionary with success status and id (provider message ID)

        Example:
            result = await notifications.send_email({
                'to': 'user@example.com',
                'subject': 'Hello',
                'html_body': '<p>Welcome to Kirak!</p>',
                'text_body': 'Welcome to Kirak!',
                'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a',  # Optional: enables preference checking
                'event_type': 'marketing'  # Optional: event-level check
            })
        """
        return await self._send("email", params)

    async def send_sms(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Send an SMS using the configured SMS provider.

        Automatically checks user preferences if user_id is provided.
        Triggers before_send_sms and after_send_sms hooks.

        Args:
            params: SMS parameters including:
                - to: Recipient phone number
                - message: SMS message text
                - provider: (Optional) SMS provider instance name; the SMS default if omitted
                - user_id: (Optional) User ID for preference checking
                - event_type: (Optional) Event type for event-level preference checking

        Returns:
            Result dictionary with success status and id (provider message ID)
        """
        return await self._send("sms", params)

    async def send_push(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Send a push notification using the configured push provider.

        Automatically checks user preferences if user_id is provided.
        Triggers before_send_push and after_send_push hooks.

        Args:
            params: Push notification parameters including:
                - to: Recipient device token (str) or list of tokens
                - title: Notification title
                - body: Notification body
                - data: (Optional) Custom key-value payload dict
                - provider: (Optional) push provider instance name; the push default if omitted
                - user_id: (Optional) User ID for preference checking
                - event_type: (Optional) Event type for event-level preference checking

        Returns:
            Result dictionary with success status, success_count, and failure_count
        """
        return await self._send("push", params)

    async def send_im(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Send a chat / workspace message (Slack, Discord, Telegram, ...).

        Automatically checks user preferences if user_id is provided.
        Triggers before_send_im and after_send_im hooks.

        Args:
            params: Chat parameters including:
                - to: Channel, user or chat id in the platform's own addressing
                - text: Message text
                - blocks: (Optional) Rich layout, used by providers that support it (Slack)
                - provider: (Optional) im provider instance name; the im default if omitted
                - user_id: (Optional) User ID for preference checking
                - event_type: (Optional) Event type for event-level preference checking

        Returns:
            Success envelope with the provider's result (message "id")
        """
        return await self._send("im", params)

    async def send_webhook(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Deliver an event to an external system as a signed HTTP POST.

        Automatically checks user preferences if user_id is provided.
        Triggers before_send_webhook and after_send_webhook hooks.

        Args:
            params: Webhook parameters including:
                - event: Event name, e.g. "order.shipped"
                - data: (Optional) JSON-serialisable payload dict
                - to: (Optional) URL override; only honoured when the provider sets allow_url_override
                - provider: (Optional) webhook provider instance name; the webhook default if omitted
                - user_id: (Optional) User ID for preference checking
                - event_type: (Optional) Event type for event-level preference checking

        Returns:
            Success envelope with the delivery result (status_code)
        """
        return await self._send("webhook", params)

    async def send_inbox(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Create an in-app notification (stored in the inbox, database backed).

        Automatically checks user preferences. Raises KirakException on failure;
        returns create_success_response(data=...) on success. Fires the
        before_send_inbox and after_send_inbox hooks.
        """
        return await self.dispatch(self.model_name, "send_inbox", params)

    async def send_multi(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Send notification to multiple channels simultaneously.

        Raises KirakException only if every requested channel fails. Partial
        success returns create_success_response(data={"results": {...}}) where
        each per-channel entry is either the channel's own success envelope or
        {"success": False, "error": str} for that channel's failure -- a
        multi-channel send legitimately has partial outcomes, so this is the one
        method in the module that reports per-item results instead of raising.
        An event_type that is not declared, or not sent on one of the requested
        channels, raises 400 before any channel sends. A channel the user opted out
        of reports PREFERENCE_DENIED (403) in its entry.
        """
        if not params:
            raise KirakException("Multi-channel parameters are required", code="MISSING_PARAMS", status_code=400)

        user_id = params.get('user_id')
        if not user_id:
            raise KirakException("user_id is required for multi-channel send", code="MISSING_USER_ID", status_code=400)

        channels = params.get('channels', [])
        if not channels:
            raise KirakException("At least one channel must be specified", code="MISSING_CHANNELS", status_code=400)

        results: Dict[str, Any] = {}

        # A bad event type or channel fails the whole request before any channel sends;
        # each channel's preference check runs in its own send_* (a locked type skips it).
        event_type = params.get('event_type')
        if event_type and self.preferences.event_types_declared():
            for channel in channels:
                if channel in MULTI_CHANNELS:
                    self.preferences.require_event_type(event_type, channel)

        for channel in channels:
            channel_data = params.get('data', {}).get(channel, {})
            if user_id:
                channel_data['user_id'] = user_id
            if event_type:
                channel_data['event_type'] = event_type

            try:
                if channel == 'email':
                    results['email'] = await self.send_email(channel_data)
                elif channel == 'sms':
                    results['sms'] = await self.send_sms(channel_data)
                elif channel == 'push':
                    results['push'] = await self.send_push(channel_data)
                elif channel == 'im':
                    results['im'] = await self.send_im(channel_data)
                elif channel == 'webhook':
                    results['webhook'] = await self.send_webhook(channel_data)
                elif channel == 'in_app':
                    results['in_app'] = await self.send_inbox(channel_data)
                else:
                    results[channel] = {
                        "statusCode": 400, "status": "error",
                        "error": "UNKNOWN_CHANNEL", "message": f"Unknown channel: {channel}",
                    }
            except KirakException as e:
                from ..core.error_response import create_error_response
                results[channel] = create_error_response(e)

        any_success = any(
            (isinstance(r, dict) and r.get('status') == 'success') for r in results.values()
        )
        if not any_success:
            raise KirakException(
                "All requested channels failed", code="MULTI_SEND_FAILED", status_code=500,
                details={"results": results},
            )

        return create_success_response(data={"results": results})

    def router(self) -> Any:
        return get_router(self)