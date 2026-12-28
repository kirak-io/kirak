# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Notifications module and its built-in providers, one provider set per channel."""
from kirak.catalog.types import (
    ARRAY,
    BOOLEAN,
    INTEGER,
    NUMBER,
    OBJECT,
    STRING,
    WRITE,
    HookEventSpec,
    ModuleSpec,
    OperationSpec,
    ParamSpec,
    ProviderKindSpec,
    ProviderSpec,
    SecretSpec,
    SettingSpec,
)

_AWS_REGION = SettingSpec("aws_region", STRING, "AWS region, e.g. us-east-1.", required=True)
_AWS_SECRETS = (
    SecretSpec("access_key", "AWS access key ID. Optional: the AWS default credential chain is used when unset.",
               required=False),
    SecretSpec("secret_key", "AWS secret access key. Set together with the access key.", required=False),
)
_BOT_TOKEN = (SecretSpec("bot_token", "Bot token."),)
_SMS_FROM = SettingSpec("from_number", STRING, "Sender: a phone number, or an alphanumeric sender ID where the "
                                               "provider and country allow one. Default: notifications.sms_from_number.")

AWS_SES = ProviderSpec(
    type="aws_ses",
    website="https://aws.amazon.com/ses/",
    summary="Email through Amazon SES.",
    class_path="kirak.notifications.services.aws_ses:AwsSesProvider",
    verifies="GetSendQuota (also: is the account in the sandbox); a send-only IAM user cannot read it, so "
             "that result is unverified",
    pip_extra="notifications-ses",
    settings=(_AWS_REGION,),
    secrets=_AWS_SECRETS,
)
SENDGRID = ProviderSpec(
    type="sendgrid",
    website="https://sendgrid.com/",
    summary="Email through SendGrid.",
    class_path="kirak.notifications.services.sendgrid:SendgridProvider",
    verifies="GET /v3/scopes; mail.send must be granted",
    secrets=(SecretSpec("api_key", "SendGrid API key (starts with SG.)."),),
)
SMTP = ProviderSpec(
    type="smtp",
    workers="smtplib opens its own TCP connections; Workers allow only fetch() for outbound traffic",
    summary="Email through any SMTP server.",
    class_path="kirak.notifications.services.smtp:SmtpProvider",
    verifies="Connect, STARTTLS as configured, LOGIN, QUIT; nothing is sent",
    settings=(
        SettingSpec("smtp_host", STRING, "SMTP server host.", required=True),
        SettingSpec("smtp_port", INTEGER, "SMTP server port.", default=587),
        SettingSpec("smtp_use_tls", BOOLEAN, "Use STARTTLS.", default=True),
    ),
    secrets=(
        SecretSpec("username", "SMTP username. Leave unset for a server without authentication.", required=False),
        SecretSpec("password", "SMTP password.", required=False),
    ),
)
MAILGUN = ProviderSpec(
    type="mailgun",
    website="https://www.mailgun.com/",
    summary="Email through Mailgun.",
    class_path="kirak.notifications.services.mailgun:MailgunProvider",
    verifies="GET /v3/domains/<domain> (also: is the domain verified)",
    settings=(
        SettingSpec("domain", STRING, "Sending domain, e.g. mg.example.com.", required=True),
        SettingSpec("region", STRING, "Account region: us or eu.", default="us"),
    ),
    secrets=(SecretSpec("api_key", "Mailgun API key."),),
)
POSTMARK = ProviderSpec(
    type="postmark",
    website="https://postmarkapp.com/",
    summary="Email through Postmark.",
    class_path="kirak.notifications.services.postmark:PostmarkProvider",
    verifies="GET /server",
    settings=(SettingSpec("message_stream", STRING, "Message stream to send through.", default="outbound"),),
    secrets=(SecretSpec("server_token", "Postmark server API token."),),
)
SPARKPOST = ProviderSpec(
    type="sparkpost",
    website="https://www.sparkpost.com/",
    summary="Email through SparkPost.",
    class_path="kirak.notifications.services.sparkpost:SparkpostProvider",
    verifies="GET /api/v1/account; a send-only key cannot read it, so that result is unverified",
    settings=(SettingSpec("region", STRING, "Account region: us or eu.", default="us"),),
    secrets=(SecretSpec("api_key", "SparkPost API key with the Transmissions: Read/Write permission."),),
)
BREVO = ProviderSpec(
    type="brevo",
    website="https://www.brevo.com/",
    summary="Email through Brevo (formerly Sendinblue).",
    class_path="kirak.notifications.services.brevo:BrevoProvider",
    verifies="GET /v3/account",
    secrets=(SecretSpec("api_key", "Brevo API key (xkeysib-...)."),),
)
RESEND = ProviderSpec(
    type="resend",
    website="https://resend.com/",
    summary="Email through Resend.",
    class_path="kirak.notifications.services.resend:ResendProvider",
    verifies="GET /domains; a sending-only key is reported as valid",
    secrets=(SecretSpec("api_key", "Resend API key (re_...)."),),
)
AWS_SNS = ProviderSpec(
    type="aws_sns",
    website="https://aws.amazon.com/sns/",
    summary="SMS through Amazon SNS.",
    class_path="kirak.notifications.services.aws_sns:AwsSnsProvider",
    verifies="GetSMSSandboxAccountStatus",
    pip_extra="notifications-sns",
    settings=(_AWS_REGION,),
    secrets=_AWS_SECRETS,
)
TWILIO = ProviderSpec(
    type="twilio",
    website="https://www.twilio.com/",
    summary="SMS through Twilio.",
    class_path="kirak.notifications.services.twilio:TwilioProvider",
    verifies="GET /2010-04-01/Accounts/<sid>.json (status, trial)",
    pip_extra="notifications-twilio",
    install_check="twilio",
    settings=(
        SettingSpec("from_number", STRING, "Sender number. Default: notifications.sms_from_number."),
        SettingSpec("messaging_service_sid", STRING, "Twilio Messaging Service to send from; wins over from_number."),
    ),
    secrets=(
        SecretSpec("account_sid", "Twilio account SID."),
        SecretSpec("auth_token", "Twilio auth token."),
    ),
)
VONAGE = ProviderSpec(
    type="vonage",
    website="https://www.vonage.com/communications-apis/",
    summary="SMS through Vonage (formerly Nexmo).",
    class_path="kirak.notifications.services.vonage:VonageProvider",
    verifies="GET /account/get-balance",
    settings=(_SMS_FROM,),
    secrets=(
        SecretSpec("api_key", "Vonage API key."),
        SecretSpec("api_secret", "Vonage API secret."),
    ),
)
PLIVO = ProviderSpec(
    type="plivo",
    website="https://www.plivo.com/",
    summary="SMS through Plivo.",
    class_path="kirak.notifications.services.plivo:PlivoProvider",
    verifies="GET /v1/Account/<auth_id>/",
    settings=(_SMS_FROM,),
    secrets=(
        SecretSpec("auth_id", "Plivo Auth ID."),
        SecretSpec("auth_token", "Plivo Auth Token."),
    ),
)
MESSAGEBIRD = ProviderSpec(
    type="messagebird",
    website="https://bird.com/",
    summary="SMS through MessageBird (Bird).",
    class_path="kirak.notifications.services.messagebird:MessagebirdProvider",
    verifies="GET /balance",
    settings=(_SMS_FROM,),
    secrets=(SecretSpec("access_key", "MessageBird access key."),),
)
AFRICASTALKING = ProviderSpec(
    type="africastalking",
    website="https://africastalking.com/",
    summary="SMS through Africa's Talking.",
    class_path="kirak.notifications.services.africastalking:AfricastalkingProvider",
    verifies="GET /version1/user (the account balance); username sandbox is test mode",
    settings=(
        SettingSpec("username", STRING, "Africa's Talking app username; sandbox uses the sandbox API.",
                    required=True),
        SettingSpec("from_number", STRING, "Registered short code or alphanumeric sender ID. Default: "
                                           "notifications.sms_from_number, else Africa's Talking's shared "
                                           "sender."),
    ),
    secrets=(SecretSpec("api_key", "Africa's Talking API key."),),
)
TERMII = ProviderSpec(
    type="termii",
    website="https://termii.com/",
    summary="SMS through Termii.",
    class_path="kirak.notifications.services.termii:TermiiProvider",
    verifies="GET /api/get-balance",
    settings=(
        SettingSpec("base_url", STRING, "Your account's API base URL, shown on the Termii dashboard.",
                    default="https://api.ng.termii.com"),
        SettingSpec("channel", STRING, "Route: generic (promotional) or dnd (transactional, e.g. OTPs; needs "
                                       "activation by Termii).", default="generic"),
        _SMS_FROM,
    ),
    secrets=(SecretSpec("api_key", "Termii API key."),),
)
FASTSMS = ProviderSpec(
    type="fastsms",
    website="https://fastsms.co.uk/",
    summary="SMS through FastSMS (UK).",
    class_path="kirak.notifications.services.fastsms:FastsmsProvider",
    verifies="Action=CheckCredits",
    settings=(_SMS_FROM,),
    secrets=(SecretSpec("token", "FastSMS API token (NetMessenger account settings)."),),
)
FIREBASE = ProviderSpec(
    type="firebase",
    website="https://firebase.google.com/",
    summary="Push notifications through Firebase Cloud Messaging.",
    class_path="kirak.notifications.services.firebase:FirebaseProvider",
    verifies="An OAuth token for the service account, then a dry-run send to an invalid device token; "
             "nothing is delivered",
    settings=(
        SettingSpec("firebase_project_id", STRING, "Firebase project ID. Default: the project_id in the service "
                                                   "account key."),
    ),
    secrets=(SecretSpec("credentials_json", "Firebase service account key file contents (JSON, on one line)."),),
)
APN = ProviderSpec(
    type="apn",
    workers="aioapns sends HTTP/2 over sockets it opens itself; Workers allow only fetch() for outbound traffic",
    website="https://developer.apple.com/notifications/",
    summary="Push notifications to Apple devices through APNs.",
    class_path="kirak.notifications.services.apn:ApnProvider",
    verifies="A push to an invalid device token; nothing is delivered",
    pip_extra="notifications-apn",
    install_check="aioapns",
    settings=(
        SettingSpec("apn_key_path", STRING, "Path of the .p8 signing key file.", required=True),
        SettingSpec("apn_key_id", STRING, "Key ID of the signing key.", required=True),
        SettingSpec("apn_team_id", STRING, "Apple developer team ID.", required=True),
        SettingSpec("apn_bundle_id", STRING, "App bundle ID (the APNs topic).", required=True),
        SettingSpec("apn_use_sandbox", BOOLEAN, "Send through the APNs sandbox (development builds).", default=False),
    ),
)
HUAWEI = ProviderSpec(
    type="huawei",
    website="https://developer.huawei.com/consumer/en/hms/huawei-pushkit/",
    summary="Push notifications to Huawei devices through Push Kit.",
    class_path="kirak.notifications.services.huawei:HuaweiProvider",
    verifies="POST the OAuth token URL (client credentials)",
    settings=(SettingSpec("app_id", STRING, "Huawei app ID.", required=True),),
    secrets=(SecretSpec("client_secret", "Huawei app client secret."),),
)
EXPO = ProviderSpec(
    type="expo",
    website="https://expo.dev/",
    summary="Push notifications to Expo apps through the Expo push service.",
    class_path="kirak.notifications.services.expo:ExpoProvider",
    verifies="None: Expo has no endpoint that checks an access token without sending",
    secrets=(SecretSpec("access_token", "Expo access token, needed only when push security is enabled for the "
                                        "project.", required=False),),
)
SLACK = ProviderSpec(
    type="slack",
    website="https://slack.com/",
    summary="Messages to Slack channels.",
    class_path="kirak.notifications.services.slack:SlackProvider",
    verifies="POST auth.test; the token must have chat:write",
    secrets=_BOT_TOKEN,
)
DISCORD = ProviderSpec(
    type="discord",
    website="https://discord.com/",
    summary="Messages to Discord channels.",
    class_path="kirak.notifications.services.discord:DiscordProvider",
    verifies="GET /users/@me",
    secrets=_BOT_TOKEN,
)
TELEGRAM = ProviderSpec(
    type="telegram",
    website="https://telegram.org/",
    summary="Messages to Telegram chats.",
    class_path="kirak.notifications.services.telegram:TelegramProvider",
    verifies="getMe",
    secrets=_BOT_TOKEN,
)
GENERIC_WEBHOOK = ProviderSpec(
    type="generic",
    summary="Signed HTTP POST to your own systems.",
    class_path="kirak.notifications.services.webhook:GenericWebhookProvider",
    verifies="None: a receiver can only be tested by sending to it; the url is checked",
    settings=(
        SettingSpec("url", STRING, "Destination URL."),
        SettingSpec("allow_url_override", BOOLEAN, "Let a call pass its own destination URL.", default=False),
        SettingSpec("timeout", NUMBER, "Request timeout in seconds.", default=10.0),
    ),
    secrets=(
        SecretSpec("secret_key", "HMAC signing key; requests are unsigned when unset.", required=False),
    ),
)

CHANNEL_PROVIDERS = {
    "email": (AWS_SES, SENDGRID, SMTP, MAILGUN, POSTMARK, SPARKPOST, BREVO, RESEND),
    "sms": (AWS_SNS, TWILIO, VONAGE, PLIVO, MESSAGEBIRD, AFRICASTALKING, TERMII, FASTSMS),
    "push": (FIREBASE, APN, HUAWEI, EXPO),
    "im": (SLACK, DISCORD, TELEGRAM),
    "webhook": (GENERIC_WEBHOOK,),
}

def _provider(channel: str) -> ParamSpec:
    return ParamSpec("provider", STRING, f"The {channel} provider instance. Default: the channel's default instance.",
                     instances=f"notifications.{channel}")


_USER_ID = ParamSpec("user_id", STRING, "The recipient's user id. When given, the send is refused if the user "
                     "turned the channel (or event_type) off.")
_EVENT_TYPE = ParamSpec("event_type", STRING, "The kind of message. When kirak.json declares "
                        "notifications.event_types, one of those types, sent on one of its channels (otherwise "
                        "400), and checked against the user's preferences; otherwise a free-form label.")
_TEMPLATE_PARAMS = ParamSpec("template_params", OBJECT, "Values the template fills in.")

# What each operation answers with: the JSON Schema of the success envelope's `data` (OperationSpec.result).
# openapi.json publishes it as the route's 200 answer and MCP checks a tool's result against it. Every
# provider sends the keys listed; a provider may add its own (Slack's channel). `examples` give API docs
# and Studio their sample values.
_NULLABLE_STRING = ["string", "null"]


def _result(properties: dict, required: tuple = ()) -> dict:
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return schema


# A notification in a user's inbox (the notifications model): send_inbox's result, and the inbox
# routes' items
INBOX_RECORD = _result({
    "id": {"type": ["integer", "string"], "examples": [12]},
    "user_id": {"type": ["integer", "string"], "examples": [42]},
    "type": {"type": "string", "examples": ["info"]},
    "event_type": {"type": _NULLABLE_STRING},
    "title": {"type": "string", "examples": ["Your order shipped"]},
    "message": {"type": "string", "examples": ["Order #1001 is on its way."]},
    "data": {"type": ["object", "null"]},
    "link": {"type": _NULLABLE_STRING, "examples": ["/orders/1001"]},
    "read_at": {"type": _NULLABLE_STRING, "format": "date-time", "examples": [None]},
    "created_at": {"type": _NULLABLE_STRING, "format": "date-time",
                   "examples": ["2026-08-27T10:11:12"]},
}, required=("id",))

# A message the provider accepted: email, SMS, chat, webhook
_SENT_RESULT = _result({
    "message": {"type": "string", "description": "What was done, naming the provider.",
                "examples": ["Email sent via Resend"]},
    "id": {"type": _NULLABLE_STRING, "description": "The provider's message id; null when it gives none.",
           "examples": ["4f2a8c1e-0b7d-4f63-9a51-2d0c7e9b1f34"]},
}, required=("message", "id"))

OPERATIONS = (
    OperationSpec(
        "send_email", "Send an email: give subject and html_body or text_body, or a template_name.", effect=WRITE,
        params=(
            ParamSpec("to", STRING, "Recipient email address.", required=True),
            ParamSpec("subject", STRING, "Subject line; required without a template."),
            ParamSpec("html_body", STRING, "HTML body."),
            ParamSpec("text_body", STRING, "Plain-text body."),
            ParamSpec("from_email", STRING, "Sender address. Default: notifications.email_from_address."),
            ParamSpec("template_name", STRING, "An email template file name, without .py."),
            _TEMPLATE_PARAMS,
            ParamSpec("attachments", BOOLEAN, "Attach the files named in attachment_names."),
            ParamSpec("attachment_names", ARRAY, "File names under notifications.attachment_base_path.",
                      items=STRING),
            _USER_ID, _EVENT_TYPE, _provider("email"),
        ),
        result=_SENT_RESULT,
    ),
    OperationSpec(
        "send_sms", "Send a text message: give message, or a template_name.", effect=WRITE,
        params=(
            ParamSpec("to", STRING, "Phone number in international format.", required=True),
            ParamSpec("message", STRING, "The text; required without a template."),
            ParamSpec("template_name", STRING, "An SMS template file name, without .py."),
            _TEMPLATE_PARAMS, _USER_ID, _EVENT_TYPE, _provider("sms"),
        ),
        result=_SENT_RESULT,
    ),
    OperationSpec(
        "send_push", "Send a push notification to one or more devices. The same result on every provider: "
        "success_count, failure_count, ids, and failures [{token, error (INVALID_TOKEN: delete the token, UNAVAILABLE, "
        "REJECTED), gateway_error, invalid_token}].", effect=WRITE,
        params=(
            ParamSpec("to", ARRAY, "Device tokens; a single token as a string is accepted too.", required=True,
                      items=STRING),
            ParamSpec("title", STRING, "Notification title."),
            ParamSpec("body", STRING, "Notification text."),
            ParamSpec("data", OBJECT, "Extra key-value data delivered to the app."),
            _USER_ID, _EVENT_TYPE, _provider("push"),
        ),
        result=_result({
            "message": {"type": "string", "examples": ["Push notification sent via Firebase"]},
            "success_count": {"type": "integer", "examples": [1]},
            "failure_count": {"type": "integer", "examples": [1]},
            "ids": {"type": "array", "items": {"type": ["string", "null"]},
                    "description": "The provider's message ids of the delivered sends.",
                    "examples": [["projects/my-app/messages/0:1700000000000000%31bd1c9631bd1c96"]]},
            "failures": {"type": "array", "items": _result({
                "token": {"type": "string", "examples": ["dGhpcyBpcyBhIGRldmljZSB0b2tlbg..."]},
                "error": {"type": "string", "description": "INVALID_TOKEN (delete the token), UNAVAILABLE or "
                          "REJECTED.", "examples": ["INVALID_TOKEN"]},
                "gateway_error": {"description": "The provider's own error.", "examples": ["UNREGISTERED"]},
                "invalid_token": {"type": "boolean"},
            }, required=("token", "error", "invalid_token"))},
        }, required=("success_count", "failure_count", "ids", "failures")),
    ),
    OperationSpec(
        "send_im", "Post a message to a chat channel (Slack, Discord, Telegram).", effect=WRITE,
        params=(
            ParamSpec("to", STRING, "Channel or chat id.", required=True),
            ParamSpec("text", STRING, "Message text.", required=True),
            ParamSpec("blocks", ARRAY, "Slack Block Kit blocks.", items=OBJECT, providers=("slack",)),
            _USER_ID, _EVENT_TYPE, _provider("im"),
        ),
        result=_SENT_RESULT,
    ),
    OperationSpec(
        "send_webhook", "POST a signed event to a webhook URL.", effect=WRITE,
        params=(
            ParamSpec("event", STRING, "Event name sent in the webhook payload. Not a preference category: "
                      "that is event_type.", required=True),
            ParamSpec("data", OBJECT, "Event data."),
            ParamSpec("to", STRING, "URL; only when the provider instance sets allow_url_override. Default: "
                      "the instance's url."),
            _USER_ID, _EVENT_TYPE, _provider("webhook"),
        ),
        result=_result({
            **_SENT_RESULT["properties"],
            "status_code": {"type": "integer", "description": "The receiver's HTTP status.", "examples": [200]},
        }, required=("message", "status_code")),
    ),
    OperationSpec(
        "send_inbox", "Store an in-app notification in the user's inbox (the notifications model).",
        effect=WRITE,
        params=(
            ParamSpec("user_id", STRING, "The recipient's user id. The send is refused if the user turned "
                      "in-app notifications (or event_type) off.", required=True),
            ParamSpec("title", STRING, "Notification title.", required=True),
            ParamSpec("message", STRING, "Notification text.", required=True),
            ParamSpec("type", STRING, "Display kind, e.g. info, success, warning. Default: info."),
            ParamSpec("data", OBJECT, "Extra key-value data for the app."),
            ParamSpec("link", STRING, "Where the app opens when the notification is clicked."),
            _EVENT_TYPE,
        ),
        result=INBOX_RECORD,
    ),
)

MODULE = ModuleSpec(
    name="notifications",
    summary="Email, SMS, push, instant messages and outgoing webhooks through named provider instances, "
            "plus an in-app inbox and per-user channel preferences.",
    manifest_section="notifications",
    models_file="notifications/notification_models.json",
    hook_model="notifications",
    operations=OPERATIONS,
    extra_hook_events=(
        *(
            HookEventSpec(
                f"on_send_{channel}_error",
                fires=f"when send_{channel} fails, before the error is raised to the caller",
                receives="{\"params\": the send parameters, \"provider\": the instance name, \"error\": "
                         "{code, message, status_code, details}}",
            )
            for channel in CHANNEL_PROVIDERS
        ),
    ),
    provider_kinds=tuple(
        ProviderKindSpec(
            name=channel,
            registry_kind=f"notifications_{channel}",
            manifest_path=f"notifications.{channel}",
            env_prefix=f"KIRAK_NOTIFICATION_{channel.upper()}",
            providers=providers,
        )
        for channel, providers in CHANNEL_PROVIDERS.items()
    ),
    api_notes=(
        "The `send-*` routes need an admin or system caller; the inbox and preferences routes "
        "act for the signed-in user.",
        "Each channel (email, sms, push, im, webhook) picks a provider instance with "
        "`\"provider\": \"<instance>\"`; without it the channel's default instance is used.",
        "Event types declared in `notifications.event_types` get one user switch per channel: "
        "`GET /notifications/event-types` lists them, `GET /notifications/preferences` gives the user's "
        "values, `PUT /notifications/preferences/event/{event_type}` sets them. A locked type is always sent.",
    ),
)
