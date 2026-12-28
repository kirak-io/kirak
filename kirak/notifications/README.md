# Kirak Notifications Module

> [!NOTE]
> For the complete public API guide, configuration options, and provider setups, see the official [Notifications Module Documentation](../../docs/modules/notifications.md).

The Notifications module provides comprehensive notification capabilities including:
- **Email notifications** (AWS SES, SendGrid, SMTP, Mailgun, Postmark, SparkPost, Brevo, Resend)
- **SMS notifications** (AWS SNS, Twilio, Vonage, Plivo, MessageBird, Africa's Talking, Termii, FastSMS)
- **Push notifications** (Firebase FCM, Apple Push, Huawei Push Kit, Expo)
- **Chat notifications** (Slack, Discord, Telegram)
- **Webhooks** (signed HTTP POST to your own systems)
- **In-app notifications** (Database-backed inbox)
- **User preferences** (Channel and event-level controls)
- **Multi-channel sending** (Send to multiple channels simultaneously)

## Features

### 1. Channel-Based Notifications

Send notifications through different channels:

```python
# Email
await kirak.notifications.send_email({
    'to': 'user@example.com',
    'subject': 'Welcome!',
    'html_body': '<p>Thanks for joining</p>',
    'text_body': 'Thanks for joining',
    'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'  # Optional: enables preference checking
})

# SMS
await kirak.notifications.send_sms({
    'to': '+1234567890',
    'message': 'Your order has shipped',
    'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'
})

# Push
await kirak.notifications.send_push({
    'to': 'device_token',
    'title': 'New Message',
    'body': 'You have a new message',
    'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'
})

# Chat (Slack, Discord, Telegram)
await kirak.notifications.send_im({
    'to': 'C0123456789',
    'text': 'Deploy finished',
})

# Webhook
await kirak.notifications.send_webhook({
    'event': 'order.shipped',
    'data': {'order_id': 456},
})

# In-app notification
await kirak.notifications.send_inbox({
    'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a',
    'type': 'order_shipped',
    'title': 'Order Shipped!',
    'message': 'Your order #456 has been shipped',
    'data': {'order_id': 456},
    'link': '/orders/456'
})
```

### 2. In-App Notification Inbox

Manage persistent in-app notifications. Every method takes one params dict and returns the
response envelope:

```python
inbox = kirak.notifications.inbox

# Fetch unread notifications
unread = (await inbox.fetch_unread({'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'limit': 50}))['data']

# Fetch all notifications
all_notifs = (await inbox.fetch_all({'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'limit': 50, 'offset': 0}))['data']

# Count unread
count = (await inbox.count_unread({'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}))['data']['count']

# Mark as read
await inbox.mark_read({'notification_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001', 'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'})

# Mark all as read
await inbox.mark_all_read({'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'})

# Delete notification
await inbox.delete({'notification_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001', 'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'})

# Broadcast to multiple users
await inbox.create_bulk({
    'user_ids': [1, 2, 3, 4, 5],
    'notification_data': {
        'type': 'info',
        'title': 'System Maintenance',
        'message': 'Scheduled maintenance on Sunday'
    }
})
```

### 3. User Notification Preferences

Allow users to control which notifications they receive:

```python
prefs = kirak.notifications.preferences

# Check if user has email enabled
email_enabled = (await prefs.is_channel_enabled({'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'channel': 'email'}))['data']['enabled']

# Disable email notifications for user
await prefs.set_channel_preference({'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'channel': 'email', 'enabled': False})

# Check one event type on one channel (event types are declared in kirak.json)
marketing_enabled = (await prefs.is_event_enabled(
    {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'event_type': 'marketing', 'channel': 'email'}))['data']['enabled']

# Turn marketing on by email, off by SMS (channels left out keep their value)
await prefs.set_event_preference(
    {'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a', 'event_type': 'marketing', 'channels': {'email': True, 'sms': False}})

# Get all preferences
all_prefs = (await prefs.get_all_preferences({'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'}))['data']
# {
#     'channels': {'email': True, 'sms': False, 'push': True, 'im': True, 'webhook': True, 'in_app': True},
#     'events': {'marketing': {'label': 'Offers and news', 'description': None, 'default': False,
#                              'locked': False, 'channels': {'email': True, 'sms': False}}}
# }

# Reset to defaults (all enabled)
await prefs.reset_to_defaults({'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'})
```

### 4. Multi-Channel Sending

Send to multiple channels at once:

```python
result = await kirak.notifications.send_multi({
    'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a',
    'channels': ['email', 'in_app', 'push', 'im'],
    'event_type': 'order_updates',
    'data': {
        'email': {
            'to': 'user@example.com',
            'subject': 'Order Shipped!',
            'html_body': '<p>Your order has shipped</p>',
            'text_body': 'Your order has shipped',
        },
        'in_app': {
            'title': 'Order Shipped!',
            'message': 'Your order #456 has shipped',
            'link': '/orders/456'
        },
        'push': {
            'to': 'device_token',
            'title': 'Order Shipped!',
            'body': 'Your order has shipped'
        },
        'im': {
            'to': 'C0123456789',
            'text': 'Order #456 shipped'
        }
    }
})

# Returns (each channel's entry is its own envelope on success, or a
# {'success': False, 'error': <code>} entry when it failed or the user opted out):
# {
#     'statusCode': 200, 'status': 'success', 'message': 'Success',
#     'data': {'results': {
#         'email': {'statusCode': 200, 'status': 'success', 'message': 'Success',
#                   'data': {'message': 'Email sent via AWS SES', 'id': 'ses-message-id'}},
#         'in_app': {'statusCode': 200, 'status': 'success', 'message': 'Success', 'data': {'id': 123, ...}},
#         'push': {'success': False, 'error': 'user_opted_out'},
#         'im': {'success': False, 'error': 'PROVIDER_NOT_CONFIGURED', 'message': '...'},
#     }}
# }
```

## Setup

### 1. Add Models to models.json

To use in-app notifications and preferences, add these models to your `models.json`:

```json
{
  "notifications": {
    "table_name": "notifications_messages",
    "soft_delete": true,
    "default_order": "created_at DESC",
    "auth": {
      "fetch": ["user", "admin"],
      "create": ["system", "admin"],
      "update": ["user", "admin"],
      "delete": ["admin"]
    },
    "fields": {
      "id": {"type": "integer", "primary_key": true, "auto_increment": true},
      "user_id": {"type": "uuid", "required": true},
      "type": {"type": "string", "enum": ["info", "warning", "success", "error", "custom"], "default": "info"},
      "event_type": {"type": "string", "required": false},
      "title": {"type": "string", "required": true, "max_length": 255},
      "message": {"type": "text", "required": true},
      "data": {"type": "json", "required": false},
      "link": {"type": "string", "required": false},
      "read_at": {"type": "timestamp", "default": null},
      "created_at": {"type": "timestamp", "default": "CURRENT_TIMESTAMP"},
      "deleted_at": {"type": "timestamp", "default": null}
    }
  },
  "notification_preferences": {
    "table_name": "notifications_preferences",
    "soft_delete": false,
    "auth": {
      "fetch": ["user", "admin"],
      "create": ["user", "admin"],
      "update": ["user", "admin"],
      "delete": ["user", "admin"]
    },
    "fields": {
      "id": {"type": "integer", "primary_key": true, "auto_increment": true},
      "user_id": {"type": "uuid", "required": true},
      "preference_type": {"type": "string", "enum": ["channel", "event"], "required": true},
      "channel": {"type": "string", "enum": ["email", "sms", "push", "in_app"], "required": false},
      "event_type": {"type": "string", "required": false},
      "enabled": {"type": "boolean", "default": true, "required": true},
      "created_at": {"type": "timestamp", "default": "CURRENT_TIMESTAMP"},
      "updated_at": {"type": "timestamp", "default": "CURRENT_TIMESTAMP", "on_update": "CURRENT_TIMESTAMP"}
    }
  }
}
```

See `notification_models.json` for the complete model definitions.

### 2. Configure Providers

Declare each channel's provider instances and default in `kirak.json`; credentials are environment variables (`KIRAK_NOTIFICATION_<CHANNEL>_<INSTANCE>_<FIELD>`).

```json
{
  "notifications": {
    "email_from_address": "noreply@yourapp.com",
    "email_from_name": "Your App",
    "sms_from_number": "+1234567890",
    "email": {
      "default_provider": "ses",
      "providers": { "ses": { "type": "aws_ses", "aws_region": "us-east-1" } }
    },
    "sms": {
      "default_provider": "sns",
      "providers": { "sns": { "type": "aws_sns", "aws_region": "us-east-1" } }
    },
    "push": {
      "default_provider": "fcm",
      "providers": { "fcm": { "type": "firebase" } }
    }
  }
}
```

```bash
# Credentials for the instances above (optional for AWS: the AWS default credential chain)
KIRAK_NOTIFICATION_EMAIL_SES_ACCESS_KEY=xxx
KIRAK_NOTIFICATION_EMAIL_SES_SECRET_KEY=xxx
KIRAK_NOTIFICATION_SMS_SNS_ACCESS_KEY=xxx
KIRAK_NOTIFICATION_SMS_SNS_SECRET_KEY=xxx
KIRAK_NOTIFICATION_PUSH_FCM_CREDENTIALS_JSON='{"type": "service_account", "project_id": "...", ...}'  # the key file, on one line
```

Pass `"provider": "<instance name>"` in a `send_email` / `send_sms` / `send_push` call to use a non-default instance. See `docs/modules/notifications.md` for the full reference.

### 3. Initialize Kirak

```python
from kirak import create_kirak_app

# kirak.json: "modules": ["notifications"]
app = create_kirak_app(models_path="./models/models.json")
```

## API Endpoints

When the notifications module is enabled, the following endpoints are available:

### Channel Send Endpoints

- `POST /notifications/send-email` - Send email
- `POST /notifications/send-sms` - Send SMS
- `POST /notifications/send-push` - Send push notification
- `POST /notifications/send-im` - Send a chat message
- `POST /notifications/send-webhook` - Deliver a signed webhook
- `POST /notifications/send-inbox` - Create in-app notification
- `POST /notifications/send-multi` - Send to multiple channels

### Inbox Endpoints

- `GET /notifications/inbox/unread?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f007b` - Get unread notifications
- `GET /notifications/inbox?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f007b&limit=50&offset=0` - Get all notifications
- `GET /notifications/inbox/count/unread?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f007b` - Get unread count
- `PUT /notifications/inbox/{notification_id}/read?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f007b` - Mark as read
- `PUT /notifications/inbox/read-all?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f007b` - Mark all as read
- `DELETE /notifications/inbox/{notification_id}?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f007b` - Delete notification

### Preference Endpoints

- `GET /notifications/event-types` - List the declared event types, in declaration order
- `GET /notifications/preferences?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f007b` - Get all preferences
- `PUT /notifications/preferences/channel/{channel}` - Update channel preference
  - Body: `{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f007b", "enabled": false}`
- `PUT /notifications/preferences/event/{event_type}` - Turn channels of an event type on or off
  - Body: `{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f007b", "channels": {"email": false}}`
- `POST /notifications/preferences/reset` - Reset to defaults
  - Body: `{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f007b"}`

## Automatic Preference Checking

When you include `user_id` in notification parameters, preferences are automatically checked:

```python
# This will check user preferences before sending
result = await kirak.notifications.send_email({
    'to': 'user@example.com',
    'subject': 'Order Update',
    'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a',  # Triggers preference check
    'event_type': 'order_updates'  # A declared event type; also checks its email switch
})

# If the user turned email off, or order_updates off by email, it raises
# KirakException(code='PREFERENCE_DENIED', status_code=403) with
# details={'reason': 'user_opted_out_of_email'} (or 'user_opted_out_of_order_updates',
# 'channel': 'email'). send_multi instead reports it in that channel's result entry.
# An undeclared event_type, or a channel the type does not list, is a 400.
```

## Preference Model

Users can control notifications at two levels:

### Channel-Level (per delivery method)
- `email` - Email notifications
- `sms` - SMS notifications
- `push` - Push notifications
- `in_app` - In-app notifications

### Event-Level (per event type and channel)
Declared in `kirak.json`; each type lists the channels it is sent on, and the user gets one
switch per channel:

```json
"notifications": {
  "event_types": {
    "order_updates":  {"label": "Order updates", "channels": ["email", "sms", "push", "im", "in_app"]},
    "marketing":      {"label": "Offers and news", "channels": ["email", "sms"], "default": false},
    "security_alert": {"label": "Security alerts", "channels": ["email", "sms"], "locked": true}
  }
}
```

**Default behavior**: every channel is on until the user turns it off; each event type's channels
follow its `default` (`true` unless set). A `locked` type is always sent, even on a channel the
user turned off. Without `event_types`, `event_type` is a free-form label and only channel
preferences apply.

## Graceful Degradation

The notifications module works without database configuration:

- **Without database**: External notifications (email/SMS/push) work normally
- **Without database**: Preferences default to "all enabled" (no preference checking)
- **Without database**: In-app notifications raise KirakException (`INBOX_NOT_CONFIGURED`)

```python
# If database not configured, this still works:
await kirak.notifications.send_email({...})

# But this will fail gracefully:
try:
    await kirak.notifications.send_inbox({...})
except KirakException as e:
    # Handle error: database not configured
    pass
```

## Best Practices

1. **Always include user_id** when sending to enable preference checking
2. **Declare event types** in `notifications.event_types` and pass `event_type` on every send
3. **Make consent-based types opt-in** (`"default": false`) and mandatory ones `"locked": true`
4. **Provide opt-out UI** for users to manage their preferences
5. **Use send_multi** for critical notifications to reach users on multiple channels
6. **Monitor unread counts** to avoid overwhelming users with notifications

## Example: Complete Notification Flow

```python
# 1. Send multi-channel notification
result = await kirak.notifications.send_multi({
    'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a',
    'channels': ['email', 'in_app'],
    'event_type': 'order_updates',
    'data': {
        'email': {
            'to': 'user@example.com',
            'subject': 'Order #456 Shipped!',
            'html_body': '<p>Your order has been shipped and is on its way!</p>',
            'text_body': 'Your order has been shipped and is on its way!',
        },
        'in_app': {
            'type': 'success',
            'title': 'Order Shipped!',
            'message': 'Order #456 is on its way',
            'data': {'order_id': 456},
            'link': '/orders/456'
        }
    }
})

# 2. User views notification in-app
unread = await kirak.notifications.inbox.fetch_unread({'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a'})

# 3. User marks as read
await kirak.notifications.inbox.mark_read({
    'notification_id': unread['data'][0]['id'],
    'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a',
})

# 4. User opts out of marketing emails
await kirak.notifications.preferences.set_event_preference({
    'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a',
    'event_type': 'marketing',
    'channels': {'email': False},
})

# 5. Future marketing emails are blocked
await kirak.notifications.send_email({
    'to': 'user@example.com',
    'subject': 'Special Offer!',
    'user_id': '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a',
    'event_type': 'marketing'
})
# Raises KirakException(code='PREFERENCE_DENIED', status_code=403),
# details={'reason': 'user_opted_out_of_marketing', 'channel': 'email'}
```

## Troubleshooting

### In-app notifications not working

**Error**: `KirakException` with code `INBOX_NOT_CONFIGURED`

**Solution**: Ensure `"notifications"` is listed in the `modules` array in `kirak.json` and database migrations have been applied (`kirak db migrate`).

### Preferences not being enforced

**Warning**: `Preferences not available: database not configured`

**Solution**: Ensure `"notifications"` is listed in the `modules` array in `kirak.json` and database connectivity is active.

### All notifications being sent despite preferences

**Issue**: Not including `user_id` in notification parameters

**Solution**: Always include `user_id` in parameters to enable preference checking.
