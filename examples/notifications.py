"""
5. Notifications - Multi-Channel Communication

This example demonstrates how to use the notifications module for:
- Email notifications (AWS SES, SendGrid, SMTP)
- SMS notifications (AWS SNS)
- Push notifications (Firebase FCM)
- In-app notifications (database-backed inbox)
- User preferences management

Prerequisites:
- Install: pip install "kirak[notifications-ses,notifications-sns]"  # email (AWS SES), SMS (AWS SNS)
- Configure environment variables in .env (see .env.example)

kirak.json (required modules for this example; event types as in examples/kirak.json):
    {
      "modules": ["notifications"],
      "notifications": {
        "event_types": {
          "welcome": {"label": "Welcome messages", "channels": ["email"]},
          "order_invoice": {"label": "Invoices", "channels": ["email"], "locked": true},
          "order_shipped": {"label": "Shipping updates", "channels": ["email", "in_app", "push"]},
          "marketing": {"label": "Offers and news", "channels": ["email", "push"], "default": false}
        }
      }
    }
"""

from kirak import create_kirak_app
from fastapi import HTTPException

app = create_kirak_app(
    models_path="./models/",
)


# ==================== Email Notifications ====================

@app.post("/api/send-welcome-email")
async def send_welcome_email(user_id: str):
    """Send welcome email to a user"""
    kirak = app.get_kirak()

    # Get user
    user = await kirak.fetch("users", {
        "id": user_id,
        "select": "id,email,first_name"
    })

    if not user["data"]:
        raise HTTPException(status_code=404, detail="User not found")

    user_data = user["data"][0]

    # Send email (automatically checks user preferences if user_id provided)
    result = await kirak.notifications.send_email({
        "to": user_data["email"],
        "subject": "Welcome to Our Platform!",
        "html_body": f"<h1>Hi {user_data['first_name']}, thanks for joining us!</h1>",
        "text_body": f"Hi {user_data['first_name']}, thanks for joining us!",
        "user_id": user_id,  # Enables automatic preference checking
        "event_type": "welcome"  # Also checks event-level preferences
    })

    return result


@app.post("/api/send-welcome-email-template")
async def send_welcome_email_template(user_id: str):
    """
    Send welcome email using a Python template file.

    Template mode resolves content from
    assets/notifications/templates/email/<template_name>.py in the project (the
    directory is kirak.json "assets_path", default "assets"). The template file must
    export a get_template(params) function that returns subject, html_body, text_body.

    Example template file:
        assets/notifications/templates/email/user/welcome.py

        from html import escape

        def get_template(params: dict) -> dict:
            name = params.get("name", "there")
            return {
                "subject": f"Welcome, {name}!",
                "html_body": f"<h1>Hi {escape(name)}, thanks for signing up!</h1>",  # escape HTML values
                "text_body": f"Hi {name}, thanks for signing up!",
            }
    """
    kirak = app.get_kirak()

    # Get user
    user = await kirak.fetch("users", {
        "id": user_id,
        "select": "id,email,first_name"
    })

    if not user["data"]:
        raise HTTPException(status_code=404, detail="User not found")

    user_data = user["data"][0]

    # Send email using a template file
    result = await kirak.notifications.send_email({
        "to": user_data["email"],
        "template_name": "user/welcome",             # no .py; under assets/notifications/templates/email/
        "template_params": {
            "name": user_data["first_name"],
            "email": user_data["email"],
        },
        "user_id": user_id,
        "event_type": "welcome"
    })

    return result


@app.post("/api/send-invoice-email")
async def send_invoice_email(user_id: str, order_id: str):
    """
    Send an email with a PDF attachment using template mode.

    Requires in kirak.json:
        "notifications": {"attachment_base_path": "assets/notifications/attachments"}
    """
    kirak = app.get_kirak()

    user = await kirak.fetch("users", {
        "id": user_id,
        "select": "id,email,first_name"
    })

    if not user["data"]:
        raise HTTPException(status_code=404, detail="User not found")

    user_data = user["data"][0]

    result = await kirak.notifications.send_email({
        "to": user_data["email"],
        "template_name": "user/invoice",             # no .py; under assets/notifications/templates/email/
        "template_params": {
            "name": user_data["first_name"],
            "order_id": order_id,
        },
        "attachments": True,
        "attachment_names": [f"invoice_{order_id}.pdf"],  # under notifications.attachment_base_path
        "user_id": user_id,
        "event_type": "order_invoice"
    })

    return result


# ==================== SMS Notifications ====================

@app.post("/api/send-verification-sms")
async def send_verification_sms(user_id: str):
    """Send SMS verification code"""
    kirak = app.get_kirak()

    # Get user phone number
    user = await kirak.fetch("users", {
        "id": user_id,
        "select": "id,phone_number"
    })

    if not user["data"] or not user["data"][0]["phone_number"]:
        raise HTTPException(status_code=400, detail="User has no phone number")

    user_data = user["data"][0]

    # Generate OTP (simplified)
    otp_code = "123456"

    # Send SMS
    result = await kirak.notifications.send_sms({
        "to": user_data["phone_number"],
        "message": f"Your verification code is: {otp_code}",
        "user_id": user_id
    })

    return result


# ==================== Push Notifications ====================

@app.post("/api/send-push-notification")
async def send_push_notification(user_id: str):
    """Send push notification to user's device"""
    kirak = app.get_kirak()

    # Get user device token
    user = await kirak.fetch("users", {
        "id": user_id,
        "select": "id,device_token"
    })

    if not user["data"] or not user["data"][0]["device_token"]:
        raise HTTPException(status_code=400, detail="User has no device token")

    user_data = user["data"][0]

    # Send push notification
    result = await kirak.notifications.send_push({
        "to": user_data["device_token"],
        "title": "New Message!",
        "body": "You have a new notification",
        "data": {"type": "message", "message_id": 123},
        "user_id": user_id
    })

    return result


# ==================== Chat and Webhooks ====================

@app.post("/api/notify/chat")
async def notify_chat(channel: str, text: str, provider: str = None):
    """Post to Slack, Discord or Telegram. Configure instances under notifications.im in kirak.json."""
    kirak = app.get_kirak()

    payload = {"to": channel, "text": text}
    if provider:
        payload["provider"] = provider  # an instance name, e.g. "ops_slack"

    return await kirak.notifications.send_im(payload)


@app.post("/api/notify/webhook")
async def notify_webhook(event: str, order_id: str):
    """Deliver a signed event to an external system. Configure instances under notifications.webhook."""
    kirak = app.get_kirak()

    return await kirak.notifications.send_webhook({
        "event": event,
        "data": {"order_id": order_id},
    })


# ==================== In-App Notifications ====================

@app.post("/api/notifications/create")
async def create_in_app_notification(user_id: str, title: str, message: str):
    """Create in-app notification (stored in database)"""
    kirak = app.get_kirak()

    result = await kirak.notifications.send_inbox({
        "user_id": user_id,
        "type": "info",  # info, success, warning, error
        "title": title,
        "message": message,
        "data": {"custom_field": "value"},
        "link": "/dashboard"  # Where clicking notification should navigate
    })

    return result


@app.get("/api/notifications/inbox/{user_id}")
async def get_user_inbox(user_id: str, unread_only: bool = False):
    """Get user's notification inbox"""
    kirak = app.get_kirak()

    if unread_only:
        notifications = await kirak.notifications.inbox.fetch_unread(
            {"user_id": user_id, "limit": 50}
        )
    else:
        notifications = await kirak.notifications.inbox.fetch_all(
            {"user_id": user_id, "limit": 50, "offset": 0}
        )

    # Get unread count
    count_result = await kirak.notifications.inbox.count_unread({"user_id": user_id})

    return {
        "notifications": notifications,
        "unread_count": count_result["data"]["count"],
    }


@app.put("/api/notifications/{notification_id}/read")
async def mark_notification_as_read(notification_id: str, user_id: str):
    """Mark notification as read"""
    kirak = app.get_kirak()

    result = await kirak.notifications.inbox.mark_read(
        {"notification_id": notification_id, "user_id": user_id}
    )

    return result


@app.put("/api/notifications/mark-all-read")
async def mark_all_notifications_read(user_id: str):
    """Mark all notifications as read for a user"""
    kirak = app.get_kirak()

    result = await kirak.notifications.inbox.mark_all_read({"user_id": user_id})

    return result


# ==================== Multi-Channel Notifications ====================

@app.post("/api/notifications/order-shipped")
async def notify_order_shipped(user_id: str, order_id: str):
    """Send multi-channel notification when order ships"""
    kirak = app.get_kirak()

    # Get user details
    user = await kirak.fetch("users", {
        "id": user_id,
        "select": "email,phone_number,device_token"
    })

    if not user["data"]:
        raise HTTPException(status_code=404, detail="User not found")

    user_data = user["data"][0]

    # Send to multiple channels at once
    result = await kirak.notifications.send_multi({
        "user_id": user_id,
        "channels": ["email", "in_app", "push"],  # Which channels to use
        "event_type": "order_shipped",  # Event type for preferences

        "data": {
            "email": {
                "to": user_data["email"],
                "subject": f"Order #{order_id} Shipped!",
                "html_body": f"<p>Your order <strong>#{order_id}</strong> has been shipped and is on its way!</p>",
                "text_body": f"Your order #{order_id} has been shipped and is on its way!"
            },
            "in_app": {
                "type": "success",
                "title": "Order Shipped!",
                "message": f"Order #{order_id} is on its way",
                "link": f"/orders/{order_id}"
            },
            "push": {
                "to": user_data["device_token"],
                "title": "Order Shipped!",
                "body": "Your order is on the way"
            }
        }
    })

    # Result shows success/failure per channel
    return result


# ==================== User Preferences ====================

@app.get("/api/users/{user_id}/notification-preferences")
async def get_notification_preferences(user_id: str):
    """Get user's notification preferences"""
    kirak = app.get_kirak()

    result = await kirak.notifications.preferences.get_all_preferences({"user_id": user_id})

    # result["data"]:
    # {
    #     "channels": {"email": True, "sms": True, "push": False, "in_app": True},
    #     "events": {"marketing": False, "order_updates": True}
    # }

    return result


@app.put("/api/users/{user_id}/notification-preferences/channel")
async def update_channel_preference(
    user_id: str,
    channel: str,  # email, sms, push, in_app
    enabled: bool
):
    """Enable/disable a notification channel"""
    kirak = app.get_kirak()

    result = await kirak.notifications.preferences.set_channel_preference(
        {"user_id": user_id, "channel": channel, "enabled": enabled}
    )

    return result


@app.put("/api/users/{user_id}/notification-preferences/event")
async def update_event_preference(
    user_id: str,
    event_type: str,  # one of notifications.event_types, e.g. marketing
    channel: str,     # one of that type's channels, e.g. email
    enabled: bool
):
    """Turn one channel of an event type on or off"""
    kirak = app.get_kirak()

    result = await kirak.notifications.preferences.set_event_preference(
        {"user_id": user_id, "event_type": event_type, "channels": {channel: enabled}}
    )

    return result


# ==================== Broadcast Notifications ====================

@app.post("/api/notifications/broadcast")
async def broadcast_notification(
    title: str,
    message: str,
    user_role: str = None
):
    """Send notification to multiple users"""
    kirak = app.get_kirak()

    # Get users to notify
    filters = {}
    if user_role:
        filters["role"] = user_role

    users = await kirak.fetch("users", {
        **filters,
        "select": "id",
        "limit": 1000  # Batch limit
    })

    if not users["data"]:
        return {"message": "No users found"}

    user_ids = [user["id"] for user in users["data"]]

    # Bulk create in-app notifications
    result = await kirak.notifications.inbox.create_bulk({
        "user_ids": user_ids,
        "notification_data": {
            "type": "info",
            "title": title,
            "message": message,
        },
    })

    return {
        "notified_users": len(user_ids),
        "result": result,
    }


if __name__ == "__main__":
    import uvicorn

    print("Starting Notifications Example...")
    print("Docs: http://localhost:8000/docs")
    print("")
    print("WARNING  Declare notification providers in kirak.json, e.g.:")
    print('   "notifications": {"email": {"default_provider": "ses",')
    print('                     "providers": {"ses": {"type": "aws_ses", "aws_region": "us-east-1"}}}}')
    print("   and set credentials in .env (optional, the AWS default credential chain otherwise):")
    print("   - KIRAK_NOTIFICATION_EMAIL_SES_ACCESS_KEY=...")
    print("   - KIRAK_NOTIFICATION_EMAIL_SES_SECRET_KEY=...")
    print("   Pass \"provider\" in a send_email / send_sms / send_push call to use another instance.")
    print("")

    uvicorn.run("notifications:app", host="0.0.0.0", port=8000, reload=True)
