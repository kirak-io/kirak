# Notifications

The **Notifications Module** delivers multi-channel communications across email, SMS, mobile push, workspace chat (Slack, Discord, Telegram), outgoing signed webhooks, and in-app inboxes with built-in preference checking and template rendering.

Kirak currently launches with an initial set of 25+ built-in providers across these channels, with additional gateways and regional carriers continuously being integrated by both the core team and community contributors. Custom providers can also be plugged in seamlessly: see [Adding a Custom Notification Provider](#adding-a-custom-notification-provider).

All channels fire `before_*` and `after_*` hooks on success, trigger dedicated `on_*_error` hooks on delivery failure, and automatically check user preferences when a `user_id` is provided.

| Channel | Method | Currently Supported Providers |
|---|---|---|
| **Email** | `send_email` | AWS SES, SendGrid, SMTP, Mailgun, Postmark, SparkPost, Brevo, Resend |
| **SMS** | `send_sms` | AWS SNS, Twilio, Vonage, Plivo, MessageBird, Africa's Talking, Termii, FastSMS |
| **Push** | `send_push` | Firebase (FCM v1), Apple Push (APNs), Huawei Push Kit, Expo |
| **Chat (`im`)** | `send_im` | Slack, Discord, Telegram |
| **Webhook** | `send_webhook` | Generic signed HTTP POST with HMAC-SHA256 signatures |
| **In-app inbox** | `send_inbox` | Database-backed `notifications` model |
| **Multi-channel** | `send_multi` | Broadcasts to any combination of the above in a single call |

Any other provider can be added without modifying the Kirak core: see [Adding a Custom Notification Provider](#adding-a-custom-notification-provider).

---

## Installation & Setup

Install provider-specific extras as needed:

```bash
pip install "kirak[notifications-ses]"      # Amazon SES (Jinja2 templates; no AWS package)
pip install "kirak[notifications-sns]"      # Amazon SNS (no extra package)
pip install "kirak[notifications-twilio]"   # Twilio SMS SDK
pip install "kirak[notifications-apn]"      # Apple Push Notifications (aioapns)
pip install "kirak[all-notifications]"      # All notification providers and SDKs
```

> **Zero-Dependency Fast Path:** SendGrid, SMTP, Mailgun, Postmark, SparkPost, Brevo, Resend, Vonage, Plivo, MessageBird, Africa's Talking, Termii, FastSMS, Firebase, Huawei, Expo, Slack, Discord, Telegram, and generic Webhooks call HTTP/REST endpoints directly via `httpx` (bundled with Kirak) and require no extra pip packages.

The AWS providers run on Kirak's own AWS client and need no AWS package. Without keys in Kirak they use the AWS default credential chain: see [AWS Credentials](../reference/aws-credentials.md).

**Enable the module** in `kirak.json`:

```json
{
  "modules": ["notifications"]
}
```

---

## Architectural Pipeline

When an application invokes any notification method, Kirak processes the request through a standardized pipeline ensuring validation, security, preference enforcement, template rendering, and hook execution.

```mermaid
flowchart TD
    Start["Call send_email / send_sms / send_push / send_im / send_webhook"] --> ValInput["Validate Parameters & Prevent Injection<br/>(Header checks, template paths, attachments)"]
    ValInput --> HookBefore["Execute before_send_* Hook"]
    HookBefore --> CheckDeclared{"event_type given and<br/>event_types declared?"}

    CheckDeclared -- "Yes" --> EvalName{"Type declared and<br/>sent on this channel?"}
    EvalName -- "No" --> DenyName["Raise KirakException<br/>(400 UNKNOWN_EVENT_TYPE /<br/>EVENT_CHANNEL_NOT_DECLARED)"]
    EvalName -- "Yes" --> CheckLocked{"Type locked?"}
    CheckLocked -- "Yes" --> ResolveContent["Resolve Content<br/>(Direct payload or Template compile)"]
    CheckLocked -- "No" --> CheckUser{"Is user_id<br/>provided?"}
    CheckDeclared -- "No" --> CheckUser

    CheckUser -- "No" --> ResolveContent
    CheckUser -- "Yes" --> EvalChannel{"User turned<br/>the channel off?"}
    EvalChannel -- "Yes" --> DenyPref["Raise KirakException<br/>(403 PREFERENCE_DENIED)"]
    EvalChannel -- "No" --> EvalEvent{"Event type declared and off<br/>for the user on this channel?"}
    EvalEvent -- "Yes" --> DenyPref
    EvalEvent -- "No" --> ResolveContent

    ResolveContent --> BrandingInject["Inject Branding Defaults<br/>(company_logo, support_email, website_url)"]
    BrandingInject --> ProviderRes["Resolve Named Provider Instance<br/>(Read credentials from env vars)"]
    ProviderRes --> DispatchGate["Dispatch to External Gateway<br/>(AWS, SendGrid, Twilio, Firebase, etc.)"]

    DispatchGate -- "Success" --> HookAfter["Execute after_send_* Hook"]
    HookAfter --> ReturnSuccess["Return Success Envelope<br/>(status=200, data.id)"]

    DispatchGate -- "Failure / Exception" --> HookError["Execute on_send_*_error Hook<br/>(Audit logging / Dead-letter queues)"]
    HookError --> RaiseError["Raise KirakException<br/>(EMAIL_ERROR, SMS_ERROR, etc.)"]
```

---

## Quick Start

```python
# From any route, hook, or background task:

# 1. Email (Direct or Template)
await kirak.notifications.send_email({
    "to": "alice@example.com",
    "subject": "Welcome to Kirak!",
    "html_body": "<h1>Welcome aboard, Alice!</h1>",
    "text_body": "Welcome aboard, Alice!",
})

# 2. SMS
await kirak.notifications.send_sms({
    "to": "+14155552671",
    "message": "Your verification code is 482913",
})

# 3. Mobile Push
await kirak.notifications.send_push({
    "to": "device-fcm-token-here",
    "title": "New message",
    "body": "You received a new message from Alice",
    "data": {"chat_id": 42},
})

# 4. Workspace Chat / IM
await kirak.notifications.send_im({
    "to": "C0123456789",            # Slack channel id
    "text": "Deployment to production finished successfully.",
})

# 5. Outgoing Signed Webhook
await kirak.notifications.send_webhook({
    "event": "order.shipped",
    "data": {"order_id": 1234, "tracking_number": "TRK987654"},
})

# 6. In-App User Inbox
await kirak.notifications.send_inbox({
    "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a",
    "type": "success",
    "title": "Order Shipped!",
    "message": "Your order #1234 is on its way.",
    "data": {"order_id": 1234},
    "link": "/orders/1234",
})
```

---

## `send_email`

The `send_email` method delivers emails via direct parameters or reusable Python templates.

```python
result = await kirak.notifications.send_email({
    # Required
    "to": "alice@example.com",

    # Direct Mode (inline content)
    "subject": "Welcome to Acme",
    "html_body": "<p>Hello Alice!</p>",
    "text_body": "Hello Alice!",

    # Template Mode (overrides direct content when template_name is set)
    # "template_name": "welcome",
    # "template_params": {"first_name": "Alice"},

    # Attachments (optional)
    # "attachments": True,
    # "attachment_names": ["invoice.pdf"],

    # Optional Preference & Sender Overrides
    "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a",                      # Enables preference checking
    "event_type": "account",            # A declared event type (see Event Types)
    "from_email": "billing@acme.com",   # Overrides email_from_address from kirak.json
    "provider": "smtp",                 # Explicit provider instance (default: channel default)
})
```

### Security Validations

Kirak performs strict input sanitization before dispatching email requests:

1. **Header Injection Prevention**: Any carriage return (`\r`) or newline (`\n`) detected in `to`, `from_email`, or `subject` fails immediately with status `400` (`INVALID_EMAIL_HEADER`). This prevents malicious injection of `Bcc:`, `Cc:`, or alternate headers.
2. **Template Path Traversal Protection**: Passing a `template_name` containing relative directory traversal tokens (e.g. `../../secret`) is trapped by the asset resolver and raises `400` (`INVALID_TEMPLATE_NAME`).
3. **Attachment Path Confinement**: Attachment names are resolved against `notifications.attachment_base_path`. Any filename attempting to escape that directory raises `400` (`INVALID_ATTACHMENT_PATHS`).

### Email Templates & Automatic Branding Injection

Templates are standalone Python `.py` files resolved through [Asset Resolution](../concepts/architecture.md#asset-resolution). Kirak looks for `{assets_path or "assets"}/notifications/templates/email/{template_name}.py` in your project, falling back to core bundled templates.

```python
# assets/notifications/templates/email/welcome.py
from html import escape


def get_template(params: dict) -> dict:
    name = params.get("first_name", "there")
    company_logo = params.get("company_logo", "")
    support_email = params.get("support_email", "support@example.com")

    return {
        "subject": f"Welcome to Acme, {name}!",
        "html_body": f"""
            <div style="font-family: sans-serif;">
                <img src="{escape(company_logo)}" alt="Logo" width="120"/>
                <h1>Welcome aboard, {escape(name)}!</h1>
                <p>If you have any questions, reach out to {escape(support_email)}.</p>
            </div>
        """,
        "text_body": f"Welcome aboard, {name}! Need help? Email {support_email}.",
    }
```

> **Automatic Branding Defaults:** When `branding` is declared in `kirak.json` (`branding.logo`, `branding.support_email`, `branding.website_url`), Kirak automatically populates `template_params` with:
> - `company_logo`
> - `support_email`
> - `website_url`
>
> Any value passed explicitly in `template_params` takes precedence over the `kirak.json` branding default.

> **Important Security Rule:** Always escape dynamic values inserted into `html_body` using `html.escape`. Kirak does not auto-escape HTML because the same parameters are often used for unescaped plain-text bodies (`text_body`).

---

## Configuring Providers

Each notification channel (`email`, `sms`, `push`, `im`, `webhook`) supports multiple named provider **instances** configured in `kirak.json`. Secrets are **never** stored in `kirak.json`; they are read from environment variables matching `KIRAK_NOTIFICATION_<CHANNEL>_<INSTANCE>_<FIELD>`.

```json
{
  "notifications": {
    "email_from_address": "no-reply@acme.com",
    "email_from_name": "Acme Notifications",
    "sms_from_number": "+15551234567",
    "attachment_base_path": "assets/attachments",

    "email": {
      "default_provider": "ses",
      "providers": {
        "ses":  { "type": "aws_ses", "aws_region": "us-east-1" },
        "smtp": { "type": "smtp", "smtp_host": "smtp.mailgun.org", "smtp_port": 587 }
      }
    },
    "sms": {
      "default_provider": "sns",
      "providers": {
        "sns":    { "type": "aws_sns", "aws_region": "us-east-1" },
        "twilio": { "type": "twilio", "from_number": "+15559876543" }
      }
    },
    "push": {
      "default_provider": "fcm",
      "providers": {
        "fcm":    { "type": "firebase" },
        "ios":    { "type": "apn", "apn_key_path": "certs/AuthKey.p8", "apn_key_id": "ABC123DEFG",
                    "apn_team_id": "TEAM123456", "apn_bundle_id": "com.acme.app" },
        "huawei": { "type": "huawei", "app_id": "1234567" },
        "expo":   { "type": "expo" }
      }
    },
    "im": {
      "default_provider": "ops_slack",
      "providers": {
        "ops_slack":   { "type": "slack" },
        "eng_discord": { "type": "discord" },
        "alerts_tg":   { "type": "telegram" }
      }
    },
    "webhook": {
      "default_provider": "billing",
      "providers": {
        "billing": { "type": "generic", "url": "https://billing.internal/webhooks/kirak" }
      }
    }
  }
}
```

<details>
<summary><strong>View All Supported Provider Types, Settings & Environment Variables</strong></summary>

<!-- TABLE START: notifications-settings (generated by scripts/gen_reference.py; do not edit) -->

| `notifications` key | Type | Description |
|---|---|---|
| `email_from_address` | string or null | Sender address, e.g. no-reply@example.com. |
| `email_from_name` | string or null | Sender display name. |
| `sms_from_number` | string or null | SMS sender number or name, used when a provider instance sets none. |
| `attachment_base_path` | string or null | Directory email attachment paths are resolved from. |
| `email` | object | Email providers (e.g. aws_ses, sendgrid, smtp). |
| `sms` | object | SMS providers (e.g. aws_sns, twilio). |
| `push` | object | Push providers (e.g. firebase, apn, huawei). |
| `im` | object | Instant messaging providers (e.g. slack, discord, telegram). |
| `webhook` | object | Outgoing webhook providers (e.g. generic). |
| `event_types` | object | Event types users can set preferences for, by name, e.g. {"marketing": {"label": "Offers", "channels": ["email"], "default": false}}. Once declared, a send with an event_type not listed here, or on a channel its entry does not list, is refused with 400. Empty (default): event_type is a free-form label and is not checked against preferences. |

<!-- TABLE END: notifications-settings -->

<!-- TABLE START: notifications-providers (generated by scripts/gen_reference.py; do not edit) -->

`<INSTANCE>` is the provider instance's name in kirak.json, upper-cased: an instance
named `main` reads `..._MAIN_...`.

**`email` / `aws_ses`** (`pip install "kirak[notifications-ses]"`) -- Email through Amazon SES.

Credential check (`check()`): GetSendQuota (also: is the account in the sandbox); a send-only IAM user cannot read it, so that result is unverified.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `aws_region` | kirak.json | required | AWS region, e.g. us-east-1. |
| `KIRAK_NOTIFICATION_EMAIL_<INSTANCE>_ACCESS_KEY` | environment |  | AWS access key ID. Optional: the AWS default credential chain is used when unset. |
| `KIRAK_NOTIFICATION_EMAIL_<INSTANCE>_SECRET_KEY` | environment |  | AWS secret access key. Set together with the access key. |

**`email` / `sendgrid`** (no extra install) -- Email through SendGrid.

Credential check (`check()`): GET /v3/scopes; mail.send must be granted.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `KIRAK_NOTIFICATION_EMAIL_<INSTANCE>_API_KEY` | environment | required | SendGrid API key (starts with SG.). |

**`email` / `smtp`** (no extra install) -- Email through any SMTP server.

Credential check (`check()`): Connect, STARTTLS as configured, LOGIN, QUIT; nothing is sent.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `smtp_host` | kirak.json | required | SMTP server host. |
| `smtp_port` | kirak.json | default `587` | SMTP server port. |
| `smtp_use_tls` | kirak.json | default `True` | Use STARTTLS. |
| `KIRAK_NOTIFICATION_EMAIL_<INSTANCE>_USERNAME` | environment |  | SMTP username. Leave unset for a server without authentication. |
| `KIRAK_NOTIFICATION_EMAIL_<INSTANCE>_PASSWORD` | environment |  | SMTP password. |

**`email` / `mailgun`** (no extra install) -- Email through Mailgun.

Credential check (`check()`): GET /v3/domains/<domain> (also: is the domain verified).

| Name | Where | Required / default | Description |
|---|---|---|---|
| `domain` | kirak.json | required | Sending domain, e.g. mg.example.com. |
| `region` | kirak.json | default `us` | Account region: us or eu. |
| `KIRAK_NOTIFICATION_EMAIL_<INSTANCE>_API_KEY` | environment | required | Mailgun API key. |

**`email` / `postmark`** (no extra install) -- Email through Postmark.

Credential check (`check()`): GET /server.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `message_stream` | kirak.json | default `outbound` | Message stream to send through. |
| `KIRAK_NOTIFICATION_EMAIL_<INSTANCE>_SERVER_TOKEN` | environment | required | Postmark server API token. |

**`email` / `sparkpost`** (no extra install) -- Email through SparkPost.

Credential check (`check()`): GET /api/v1/account; a send-only key cannot read it, so that result is unverified.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `region` | kirak.json | default `us` | Account region: us or eu. |
| `KIRAK_NOTIFICATION_EMAIL_<INSTANCE>_API_KEY` | environment | required | SparkPost API key with the Transmissions: Read/Write permission. |

**`email` / `brevo`** (no extra install) -- Email through Brevo (formerly Sendinblue).

Credential check (`check()`): GET /v3/account.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `KIRAK_NOTIFICATION_EMAIL_<INSTANCE>_API_KEY` | environment | required | Brevo API key (xkeysib-...). |

**`email` / `resend`** (no extra install) -- Email through Resend.

Credential check (`check()`): GET /domains; a sending-only key is reported as valid.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `KIRAK_NOTIFICATION_EMAIL_<INSTANCE>_API_KEY` | environment | required | Resend API key (re_...). |

**`sms` / `aws_sns`** (`pip install "kirak[notifications-sns]"`) -- SMS through Amazon SNS.

Credential check (`check()`): GetSMSSandboxAccountStatus.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `aws_region` | kirak.json | required | AWS region, e.g. us-east-1. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_ACCESS_KEY` | environment |  | AWS access key ID. Optional: the AWS default credential chain is used when unset. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_SECRET_KEY` | environment |  | AWS secret access key. Set together with the access key. |

**`sms` / `twilio`** (`pip install "kirak[notifications-twilio]"`) -- SMS through Twilio.

Credential check (`check()`): GET /2010-04-01/Accounts/<sid>.json (status, trial).

| Name | Where | Required / default | Description |
|---|---|---|---|
| `from_number` | kirak.json |  | Sender number. Default: notifications.sms_from_number. |
| `messaging_service_sid` | kirak.json |  | Twilio Messaging Service to send from; wins over from_number. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_ACCOUNT_SID` | environment | required | Twilio account SID. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_AUTH_TOKEN` | environment | required | Twilio auth token. |

**`sms` / `vonage`** (no extra install) -- SMS through Vonage (formerly Nexmo).

Credential check (`check()`): GET /account/get-balance.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `from_number` | kirak.json |  | Sender: a phone number, or an alphanumeric sender ID where the provider and country allow one. Default: notifications.sms_from_number. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_API_KEY` | environment | required | Vonage API key. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_API_SECRET` | environment | required | Vonage API secret. |

**`sms` / `plivo`** (no extra install) -- SMS through Plivo.

Credential check (`check()`): GET /v1/Account/<auth_id>/.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `from_number` | kirak.json |  | Sender: a phone number, or an alphanumeric sender ID where the provider and country allow one. Default: notifications.sms_from_number. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_AUTH_ID` | environment | required | Plivo Auth ID. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_AUTH_TOKEN` | environment | required | Plivo Auth Token. |

**`sms` / `messagebird`** (no extra install) -- SMS through MessageBird (Bird).

Credential check (`check()`): GET /balance.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `from_number` | kirak.json |  | Sender: a phone number, or an alphanumeric sender ID where the provider and country allow one. Default: notifications.sms_from_number. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_ACCESS_KEY` | environment | required | MessageBird access key. |

**`sms` / `africastalking`** (no extra install) -- SMS through Africa's Talking.

Credential check (`check()`): GET /version1/user (the account balance); username sandbox is test mode.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `username` | kirak.json | required | Africa's Talking app username; sandbox uses the sandbox API. |
| `from_number` | kirak.json |  | Registered short code or alphanumeric sender ID. Default: notifications.sms_from_number, else Africa's Talking's shared sender. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_API_KEY` | environment | required | Africa's Talking API key. |

**`sms` / `termii`** (no extra install) -- SMS through Termii.

Credential check (`check()`): GET /api/get-balance.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `base_url` | kirak.json | default `https://api.ng.termii.com` | Your account's API base URL, shown on the Termii dashboard. |
| `channel` | kirak.json | default `generic` | Route: generic (promotional) or dnd (transactional, e.g. OTPs; needs activation by Termii). |
| `from_number` | kirak.json |  | Sender: a phone number, or an alphanumeric sender ID where the provider and country allow one. Default: notifications.sms_from_number. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_API_KEY` | environment | required | Termii API key. |

**`sms` / `fastsms`** (no extra install) -- SMS through FastSMS (UK).

Credential check (`check()`): Action=CheckCredits.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `from_number` | kirak.json |  | Sender: a phone number, or an alphanumeric sender ID where the provider and country allow one. Default: notifications.sms_from_number. |
| `KIRAK_NOTIFICATION_SMS_<INSTANCE>_TOKEN` | environment | required | FastSMS API token (NetMessenger account settings). |

**`push` / `firebase`** (no extra install) -- Push notifications through Firebase Cloud Messaging.

Credential check (`check()`): An OAuth token for the service account, then a dry-run send to an invalid device token; nothing is delivered.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `firebase_project_id` | kirak.json |  | Firebase project ID. Default: the project_id in the service account key. |
| `KIRAK_NOTIFICATION_PUSH_<INSTANCE>_CREDENTIALS_JSON` | environment | required | Firebase service account key file contents (JSON, on one line). |

**`push` / `apn`** (`pip install "kirak[notifications-apn]"`) -- Push notifications to Apple devices through APNs.

Credential check (`check()`): A push to an invalid device token; nothing is delivered.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `apn_key_path` | kirak.json | required | Path of the .p8 signing key file. |
| `apn_key_id` | kirak.json | required | Key ID of the signing key. |
| `apn_team_id` | kirak.json | required | Apple developer team ID. |
| `apn_bundle_id` | kirak.json | required | App bundle ID (the APNs topic). |
| `apn_use_sandbox` | kirak.json | default `False` | Send through the APNs sandbox (development builds). |

**`push` / `huawei`** (no extra install) -- Push notifications to Huawei devices through Push Kit.

Credential check (`check()`): POST the OAuth token URL (client credentials).

| Name | Where | Required / default | Description |
|---|---|---|---|
| `app_id` | kirak.json | required | Huawei app ID. |
| `KIRAK_NOTIFICATION_PUSH_<INSTANCE>_CLIENT_SECRET` | environment | required | Huawei app client secret. |

**`push` / `expo`** (no extra install) -- Push notifications to Expo apps through the Expo push service.

Credential check (`check()`): None: Expo has no endpoint that checks an access token without sending.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `KIRAK_NOTIFICATION_PUSH_<INSTANCE>_ACCESS_TOKEN` | environment |  | Expo access token, needed only when push security is enabled for the project. |

**`im` / `slack`** (no extra install) -- Messages to Slack channels.

Credential check (`check()`): POST auth.test; the token must have chat:write.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `KIRAK_NOTIFICATION_IM_<INSTANCE>_BOT_TOKEN` | environment | required | Bot token. |

**`im` / `discord`** (no extra install) -- Messages to Discord channels.

Credential check (`check()`): GET /users/@me.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `KIRAK_NOTIFICATION_IM_<INSTANCE>_BOT_TOKEN` | environment | required | Bot token. |

**`im` / `telegram`** (no extra install) -- Messages to Telegram chats.

Credential check (`check()`): getMe.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `KIRAK_NOTIFICATION_IM_<INSTANCE>_BOT_TOKEN` | environment | required | Bot token. |

**`webhook` / `generic`** (no extra install) -- Signed HTTP POST to your own systems.

Credential check (`check()`): None: a receiver can only be tested by sending to it; the url is checked.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `url` | kirak.json |  | Destination URL. |
| `allow_url_override` | kirak.json | default `False` | Let a call pass its own destination URL. |
| `timeout` | kirak.json | default `10.0` | Request timeout in seconds. |
| `KIRAK_NOTIFICATION_WEBHOOK_<INSTANCE>_SECRET_KEY` | environment |  | HMAC signing key; requests are unsigned when unset. |

<!-- TABLE END: notifications-providers -->

</details>

---

## Error Handling & Failure Categories

When a notification gateway cannot deliver, Kirak raises a `KirakException` with the channel's specific error code (`EMAIL_ERROR`, `SMS_ERROR`, `PUSH_ERROR`, `IM_ERROR`, `WEBHOOK_ERROR`). 

The `details.kind` field categorizes the root cause:

| `details.kind` | HTTP Status | Meaning | Recovery / Action |
|---|---|---|---|
| `rejected` | **400** | The provider rejected the payload (invalid email format, blocked bot, invalid phone number, unregistered push device tokens). | Do not retry automatically. Fix the recipient address or token. |
| `unavailable` | **502** | Gateway is down, timed out, rate-limited, or provider account is exhausted / credentials invalid. | Safe to retry with exponential backoff via the Scheduler module. |
| `unexpected` | **500** | Internal library or unexpected server exception. | Inspect application trace logs. |

---

## `send_sms`

```python
result = await kirak.notifications.send_sms({
    "to": "+14155552671",  # International E.164 format
    "message": "Your verification code is 482913. Expires in 10 minutes.",
    "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a",                    # Optional: checks user preference
    "event_type": "security_alert",   # Optional: a declared event type (locked: always sent)
})
```

SMS templates are loaded from `assets/notifications/templates/sms/{template_name}.py`:

```python
# Using the built-in 'otp' template
await kirak.notifications.send_sms({
    "to": "+14155552671",
    "template_name": "otp",
    "template_params": {"otp": "482913", "expires_minutes": 10},
})
```

---

## `send_push`

Delivers mobile push notifications to Android, iOS, and cross-platform Expo apps:

```python
result = await kirak.notifications.send_push({
    "to": "fcm-registration-token-or-list",  # Single token str or list of tokens
    "title": "New Order Received",
    "body": "Order #1234 has been confirmed.",
    "data": {"order_id": 1234, "status": "confirmed"},
    "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a",
    "provider": "fcm",                       # Optional instance name
})
```

Every push provider (APNs, Firebase, Expo, Huawei) answers with the same keys:

```json
{"data": {
  "message": "Push notification sent via Firebase FCM",
  "success_count": 1,
  "failure_count": 1,
  "ids": ["projects/my-app/messages/0:1712"],
  "failures": [
    {"token": "dX9...", "error": "INVALID_TOKEN", "gateway_error": "UNREGISTERED", "invalid_token": true}
  ]
}}
```

- `ids`: the provider's message ids of the delivered sends. Huawei gives one id for the whole send.
- `failures`: one entry per token the provider reported as failed. `error` is the same on every provider: `INVALID_TOKEN` (the token is malformed or no longer registered: delete it), `UNAVAILABLE` (the provider was not reached or throttled: retry later) or `REJECTED` (anything else). `gateway_error` is the provider's own code (`Unregistered`, `UNREGISTERED`, `DeviceNotRegistered`...). Huawei names only its illegal tokens, so its `failure_count` can be larger than its `failures` list.

If some tokens fail while others succeed, the send returns `200 OK` with the counts. It raises `PUSH_ERROR` only when *no* token was delivered; the error's `details.failures` then has the same entries, so an app can still delete the dead tokens:

```python
try:
    await kirak.notifications.send_push({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "title": "Hi", "body": "..."})
except KirakException as e:
    dead = [f["token"] for f in (e.details or {}).get("failures", []) if f["invalid_token"]]
```

---

## `send_im` (Chat / Workspaces)

Posts messages to team chat platforms:

```python
result = await kirak.notifications.send_im({
    "to": "C0123456789",                     # Slack channel ID or Telegram chat ID
    "text": "Production deployment complete", # Plain-text message
    "blocks": [                              # Optional Slack Block Kit blocks
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "*Deploy Succeeded*\nVersion: `v1.2.0`"}
        }
    ],
    "provider": "ops_slack",                 # Target instance under notifications.im
})
```

---

## `send_webhook`

Dispatches signed HTTP POST events to external systems:

```python
result = await kirak.notifications.send_webhook({
    "event": "order.completed",
    "data": {"order_id": 1234, "total": 99.00},
    "provider": "billing",
})
```

### Webhook Signatures & Verification

When the webhook instance is configured with a secret key (`KIRAK_NOTIFICATION_WEBHOOK_<INSTANCE>_SECRET_KEY`), Kirak signs every payload and includes verification headers:
- `X-Kirak-Timestamp`: Unix epoch timestamp in seconds.
- `X-Kirak-Signature`: `sha256=` followed by the hex HMAC-SHA256 signature calculated over `"<timestamp>.<raw_body>"`.

**Receiver Verification Example (Python):**

```python
import hashlib
import hmac


def verify_kirak_webhook(secret: str, timestamp: str, raw_body: bytes, signature_header: str) -> bool:
    payload_to_sign = f"{timestamp}.".encode("utf-8") + raw_body
    expected_sig = "sha256=" + hmac.new(secret.encode("utf-8"), payload_to_sign, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_sig, signature_header)
```

> **SSRF Protection:** If `allow_url_override: true` is configured, callers can supply a custom destination via `"to": "https://..."`. Kirak resolves the target domain before connecting and **blocks** private IP ranges (RFC 1918), localhost, loopback addresses, and link-local cloud metadata services (`169.254.169.254`) with status `400` (`WEBHOOK_URL_NOT_ALLOWED`).

> **Do not pass user input as `to`.** The check resolves the host once and does not pin the address it found, so a host can resolve to a public address during the check and to a private one when the request connects (DNS rebinding). Set the webhook URL in `kirak.json` or from server-side configuration.

---

## `send_inbox` (Database In-App Inbox)

Stores in-app notifications in the database (the `notifications` model):

```python
result = await kirak.notifications.send_inbox({
    "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a",                              # Required recipient
    "type": "info",                             # "info", "warning", "success", "error", "custom"
    "title": "Welcome Bonus Applied",
    "message": "You received 50 free credits.",
    "data": {"credits": 50},                   # Arbitrary JSON metadata
    "link": "/billing/credits",                # Deep link in frontend
    "event_type": "account",                   # A declared event type (see Event Types)
})
```

`user_id`, `title` and `message` are required; any other key is refused (400 `VALIDATION_ERROR`).
The send fires `before_send_inbox` and `after_send_inbox`, as the other channels do. REST:
`POST /notifications/send-inbox` (admin or system).

### Managing the Inbox Programmatically

Access the inbox API via `kirak.notifications.inbox`:

```python
inbox = kirak.notifications.inbox

# 1. Fetch unread notifications
unread = (await inbox.fetch_unread({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "limit": 20}))["data"]

# 2. Fetch all notifications with pagination
all_items = (await inbox.fetch_all({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "limit": 20, "offset": 0}))["data"]

# 3. Get unread count for badge indicators
count = (await inbox.count_unread({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}))["data"]["count"]

# 4. Mark notifications read
await inbox.mark_read({"notification_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"})
await inbox.mark_all_read({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"})

# 5. Delete notification (soft delete)
await inbox.delete({"notification_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"})
```

---

## `send_multi` (Multi-Channel Broadcast)

`send_multi` broadcasts an alert across multiple channels. Each channel runs its own send, with
that channel's preference checks; a channel the user turned off reports `PREFERENCE_DENIED` in
its result and the others still send. When event types are declared, an `event_type` that is not
declared, or not sent on one of the requested channels, fails the whole request with 400 before
any channel sends.

```mermaid
flowchart TD
    Start["Call send_multi(channels=['email', 'sms', 'in_app'], event_type='order_updates')"] --> NameCheck{"event_type declared and<br/>sent on every channel?"}
    NameCheck -- "No" --> AbortAll["Abort Entire Request<br/>Raise 400"]
    NameCheck -- "Yes / no event types declared" --> Loop["Iterate Over Requested Channels"]

    Loop --> DispatchChan["Dispatch send_<channel>()<br/>(runs the channel's preference checks)"]

    DispatchChan -- "Success" --> RecordSuccess["results[channel] = Success Envelope"]
    DispatchChan -- "Error / 403 PREFERENCE_DENIED" --> RecordError["results[channel] = Error Envelope"]

    RecordSuccess --> CheckDone
    RecordError --> CheckDone

    CheckDone -- "No" --> Loop
    CheckDone -- "Yes" --> EvalTotal{"Did at least ONE<br/>channel succeed?"}

    EvalTotal -- "Yes" --> ReturnPartial["Return 200 OK<br/>data.results = {email: 200, sms: 403, ...}"]
    EvalTotal -- "No (All Failed)" --> RaiseTotal["Raise 500 MULTI_SEND_FAILED<br/>details.results contains all errors"]
```

```python
result = await kirak.notifications.send_multi({
    "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a",
    "channels": ["email", "sms", "in_app"],
    "event_type": "security_alert",
    "data": {
        "email": {
            "to": "alice@example.com",
            "subject": "New sign-in from Chrome",
            "html_body": "<p>A new sign-in occurred on your account.</p>",
        },
        "sms": {
            "to": "+14155552671",
            "message": "Acme Security: New sign-in detected on your account.",
        },
        "in_app": {
            "type": "warning",
            "title": "New Sign-in",
            "message": "New sign-in detected from 192.0.2.1.",
            "link": "/security/sessions",
        },
    },
})
```

**Response Format on Partial Success:**

```json
{
  "statusCode": 200,
  "status": "success",
  "data": {
    "results": {
      "email": {
        "statusCode": 200,
        "status": "success",
        "data": { "id": "ses-msg-12345" }
      },
      "sms": {
        "statusCode": 403,
        "status": "error",
        "error": "PREFERENCE_DENIED",
        "message": "User has disabled sms notifications"
      },
      "in_app": {
        "statusCode": 200,
        "status": "success",
        "data": { "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0069", "title": "New Sign-in" }
      }
    }
  }
}
```

---

## Event Types

An app that lets users choose which kinds of notification they get declares its event types in
`kirak.json`, with the channels each one is sent on:

```json
"notifications": {
  "event_types": {
    "account":        {"label": "Account", "channels": ["email", "in_app"]},
    "order_updates":  {"label": "Order updates", "description": "Shipping and delivery news.",
                       "channels": ["email", "sms", "push", "in_app"]},
    "marketing":      {"label": "Offers and news", "channels": ["email", "sms", "in_app"], "default": false},
    "security_alert": {"label": "Security alerts", "channels": ["email", "sms", "in_app"], "locked": true}
  }
}
```

| Field | Default | Meaning |
|---|---|---|
| `label` | the name | Text a preferences UI shows |
| `description` | none | Longer text for the UI |
| `channels` | required | Channels the type is sent on (`email`, `sms`, `push`, `im`, `webhook`, `in_app`); the user gets one switch per channel |
| `default` | `true` | Each channel's value for a user who never set it; `false` makes the type opt-in (consent-based marketing) |
| `locked` | `false` | Always sent on its channels, even on a channel the user turned off; users cannot change it. Cannot be combined with `default: false` |

Names are lowercase letters, digits and `_`, starting with a letter (at most 64 characters).

Once event types are declared:

- A send with an `event_type` that is not declared fails with 400 `UNKNOWN_EVENT_TYPE`; a send on
  a channel the type does not list fails with 400 `EVENT_CHANNEL_NOT_DECLARED`. Both are checked
  whether or not the send has a `user_id`, so a typo fails on the first send.
- A send to a `user_id` is refused with 403 `PREFERENCE_DENIED` when the user turned the channel
  off, or turned the event type off on that channel (`details.reason` is
  `user_opted_out_of_<event_type>`), or never turned on an opt-in type
  (`user_not_opted_in_to_<event_type>`). `details.channel` names the channel.
- A locked type skips every preference check.

Without `event_types`, `event_type` is a free-form label: it is stored on inbox rows and passed to
hooks, never checked, and only the user's channel preferences apply. The event preference methods
and route then refuse with 400 `EVENT_TYPES_NOT_DECLARED`.

`GET /notifications/event-types` lists the declared types in declaration order, for a preferences
UI to render:

```json
[
  {"name": "account", "label": "Account", "description": null,
   "channels": ["email", "in_app"], "default": true, "locked": false},
  {"name": "marketing", "label": "Offers and news", "description": null,
   "channels": ["email", "sms", "in_app"], "default": false, "locked": false}
]
```

---

## User Preferences Engine

Each user has a switch per channel (all on until the user turns one off) and, for each declared
event type, a switch per channel of that type (the type's `default` until the user sets it).
A send needs both on, unless the event type is locked.

```python
prefs = kirak.notifications.preferences

# 1. Query current channel status
is_email_on = (await prefs.is_channel_enabled({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "channel": "email"}))["data"]["enabled"]

# 2. Query one event type on one channel; data.source is "user", "default" or "locked"
check = await prefs.is_event_enabled({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "event_type": "marketing", "channel": "email"})
is_marketing_email_on = check["data"]["enabled"]

# 3. Update preferences: a whole channel, or some channels of one event type
await prefs.set_channel_preference({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "channel": "sms", "enabled": False})
await prefs.set_event_preference({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "event_type": "marketing",
                                  "channels": {"email": True, "sms": False}})

# 4. Fetch all user preferences
all_prefs = (await prefs.get_all_preferences({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}))["data"]

# 5. Reset preferences back to system defaults
await prefs.reset_to_defaults({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"})
```

`set_event_preference` takes a partial `channels` map: channels left out keep their value. It
refuses (400) an undeclared type, a channel the type does not list, a locked type, and an empty or
non-boolean map.

`get_all_preferences` returns every channel and every declared event type with the user's
effective values (`events` is an object keyed by type name; take the display order from
`GET /notifications/event-types`):

```json
{
  "channels": {"email": true, "sms": true, "push": true, "im": true, "webhook": true, "in_app": true},
  "events": {
    "order_updates": {"label": "Order updates", "description": "Shipping and delivery news.",
                      "default": true, "locked": false,
                      "channels": {"email": true, "sms": false, "push": true, "in_app": true}},
    "marketing": {"label": "Offers and news", "description": null, "default": false, "locked": false,
                  "channels": {"email": false, "sms": false, "in_app": false}}
  }
}
```

Saved switches for an event type or channel that is no longer declared are ignored.

> **System Permission Elevation:** When Kirak checks preferences during a send, it reads the preference table in system context (`as_system()`). This ensures that background tasks, webhooks, or routes executed by other users can verify recipient preferences without being blocked by row-level access control.

---

## Hooks & Error Interception

All notification channels fire lifecycle hooks allowing custom logging, auditing, and fallback handling:

```python
# 1. Success Hook: Executes only after successful gateway delivery
@kirak.notifications.hook("after_send_email")
async def audit_email_delivery(result):
    message_id = result["data"]["id"]
    print(f"Email delivered with ID: {message_id}")
    return result

# 2. Error Hook: Executes when a provider fails or network fails
@kirak.notifications.hook("on_send_email_error")
async def handle_email_failure(payload):
    # payload contains:
    # - payload["params"]: Original send parameters
    # - payload["provider"]: Provider instance name
    # - payload["error"]: {"code", "message", "status_code", "details"}
    print(f"Email delivery to {payload['params'].get('to')} failed: {payload['error']}")
    # Enqueue fallback SMS or push alert here...
```

The error hooks available across the channels are:
- `on_send_email_error`
- `on_send_sms_error`
- `on_send_push_error`
- `on_send_im_error`
- `on_send_webhook_error`

---

## HTTP REST Endpoints

When `"notifications"` is enabled in `kirak.json`, the router exposes REST endpoints under `/notifications`:

### Send Operations (Admin / System Role Required)

| Method | Path | Description |
|---|---|---|
| `POST` | `/notifications/send-email` | Dispatches an email |
| `POST` | `/notifications/send-sms` | Dispatches an SMS |
| `POST` | `/notifications/send-push` | Dispatches a push notification |
| `POST` | `/notifications/send-im` | Posts a chat message |
| `POST` | `/notifications/send-webhook` | Sends a signed webhook |
| `POST` | `/notifications/send-inbox` | Creates an in-app inbox notification |
| `POST` | `/notifications/send-multi` | Broadcasts to multiple channels |

### Inbox & Preferences Operations (Authenticated User Scoped to Own `user_id`)

| Method | Path | Query / Body | Description |
|---|---|---|---|
| `GET` | `/notifications/inbox` | `?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a&limit=50&offset=0` | Retrieve inbox items |
| `GET` | `/notifications/inbox/unread` | `?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a&limit=50` | Retrieve unread items |
| `GET` | `/notifications/inbox/count/unread` | `?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a` | Count unread items |
| `PUT` | `/notifications/inbox/{id}/read` | `?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a` | Mark single item as read |
| `PUT` | `/notifications/inbox/read-all` | `?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a` | Mark all items as read |
| `DELETE` | `/notifications/inbox/{id}` | `?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a` | Delete item (soft delete) |
| `GET` | `/notifications/event-types` | | List the declared event types |
| `GET` | `/notifications/preferences` | `?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a` | Retrieve all user preferences |
| `PUT` | `/notifications/preferences/channel/{channel}` | `{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "enabled": false}` | Turn a channel on or off |
| `PUT` | `/notifications/preferences/event/{event_type}` | `{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "channels": {"email": false}}` | Turn channels of an event type on or off |
| `POST` | `/notifications/preferences/reset` | `{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}` | Reset preferences to defaults |

---

## Adding a Custom Notification Provider

Create a custom provider by subclassing the base class for the channel (`EmailProvider`, `SMSProvider`, `PushProvider`, `IMProvider`, or `WebhookProvider` from `kirak.notifications.providers.base`):

```python
import httpx
from kirak.core.http import KIND_UNAVAILABLE, kind_for_status, provider_error
from kirak.notifications.providers.base import EmailProvider


class CustomMailProvider(EmailProvider):
    TYPE_NAME = "custom_mail"
    SECRET_FIELDS = ("api_key",)  # Reads KIRAK_NOTIFICATION_EMAIL_<INSTANCE>_API_KEY

    def __init__(self, config, notifications=None):
        super().__init__(config, notifications)
        self._require("api_key", "endpoint")

    async def send(self, to_email, from_email, subject, html_body, text_body, attachments=None, **kwargs):
        try:
            async with httpx.AsyncClient() as client:
                res = await client.post(
                    self.config["endpoint"],
                    json={
                        "to": to_email,
                        "from": from_email,
                        "subject": subject,
                        "html": html_body,
                        "text": text_body,
                    },
                    headers={"Authorization": f"Bearer {self.config['api_key']}"},
                    timeout=10.0,
                )
                res.raise_for_status()
                data = res.json()
                return {"id": data.get("message_id")}
        except httpx.HTTPStatusError as e:
            raise provider_error(
                "EMAIL_ERROR",
                kind_for_status(e.response.status_code),
                reason=e.response.reason_phrase,
                provider_status=e.response.status_code,
            ) from e
        except httpx.TransportError as e:
            raise provider_error("EMAIL_ERROR", KIND_UNAVAILABLE, reason="Connection failed") from e
```

Register the provider in your application's `on_kirak_ready` hook:

```python
def on_kirak_ready(kirak):
    kirak.notifications.register_provider("email", "custom_mail", CustomMailProvider)
```

Configure your custom instance in `kirak.json`:

```json
{
  "notifications": {
    "email": {
      "default_provider": "my_mail",
      "providers": {
        "my_mail": {
          "type": "custom_mail",
          "endpoint": "https://api.custom-mail.io/v1/send"
        }
      }
    }
  }
}
```
