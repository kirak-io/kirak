"""
2. With Hooks - Business Logic Integration

This example demonstrates how to use hooks to add custom business logic
to your CRUD operations using the on_kirak_ready callback.

Hooks allow you to:
- Send notifications when users register
- Validate data before saving
- Audit changes
- Transform data
- Integrate with external services
"""

from kirak import create_kirak_app
from datetime import datetime, timezone
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ==================== Define Hooks ====================

def register_hooks(kirak):
    """
    Register all hooks.

    This function is called via on_kirak_ready, which runs after Kirak is
    initialized but BEFORE routers are mounted.

    Hook syntax:
        @kirak.on("model").hook("event")    # CRUD model hooks (multi-model)
        @kirak.auth.hook("event")           # Single-purpose module hooks
    """

    # Hook 1: Send welcome email after user registration
    @kirak.on("users").hook("after_create")
    async def send_welcome_email(result):
        """Send welcome email to new users"""
        user = result.get("data", {})
        email = user.get("email")
        name = user.get("first_name", "User")

        logger.info(f"Sending welcome email to {email}")

        # Uncomment if you have notifications module enabled
        # await kirak.notifications.send_email({
        #     "to": email,
        #     "subject": "Welcome to Our Platform!",
        #     "html_body": f"<h1>Hi {name}, thanks for joining us!</h1>",
        #     "text_body": f"Hi {name}, thanks for joining us!",
        # })

        return result  # IMPORTANT: Always return the result

    # Hook 2: Audit log before any update
    # The before_update payload has the shape {"where": {...}, "data": {...}}
    @kirak.on("users").hook("before_update")
    async def audit_user_update(payload):
        """Log all user updates for compliance"""
        user_id = payload.get("where", {}).get("id")
        changes = payload.get("data", {})

        logger.info(f"User {user_id} being updated: {list(changes.keys())}")

        # You could store this in an audit_logs table
        # await kirak.create("audit_logs", {
        #     "data": {
        #         "model": "users",
        #         "record_id": user_id,
        #         "action": "update",
        #         "changes": changes
        #     }
        # })

        return payload  # IMPORTANT: Always return the payload

    # Hook 3: Prevent deletion of active subscriptions
    @kirak.on("subscriptions").hook("before_delete")
    async def prevent_active_subscription_deletion(payload):
        """Don't allow deleting active subscriptions"""
        # Delete params are flat -- extract the id filter directly
        subscription_id = payload.get("id")

        if subscription_id is None:
            return payload

        # Fetch uses flat filter params (no "where" nesting)
        subscription = await kirak.fetch("subscriptions", {
            "id": subscription_id,
            "select_fields": "status"
        })

        if subscription.get("data") and subscription["data"][0].get("status") == "active":
            logger.warning(f"Cannot delete active subscription {subscription_id}")
            raise ValueError("Cannot delete active subscription. Please cancel it first.")

        return payload

    # Hook 4: Update user's last_login_at after successful login
    @kirak.auth.hook("after_login")
    async def update_last_login(result):
        """Update last login timestamp"""
        user_data = result.get("data", {})
        user_id = user_data.get("id")

        if user_id:
            logger.info(f"Updating last login for user {user_id}")

            # Update uses {"where": {...}, "data": {...}} format
            await kirak.update("users", {
                "where": {"id": user_id},
                "data": {"last_login_at": datetime.now(timezone.utc)}
            })

        return result

    logger.info("All hooks registered successfully!")


# ==================== Create App ====================

app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=register_hooks  # Register hooks before routers are mounted
)


# ==================== Custom Routes ====================

@app.get("/")
async def root():
    return {
        "message": "Kirak API with Hooks",
        "hooks_syntax": {
            "crud_hooks": "@kirak.on('model').hook('event')",
            "auth_hooks": "@kirak.auth.hook('event')"
        },
        "hooks_enabled": [
            "users.after_create -> send_welcome_email",
            "users.before_update -> audit_user_update",
            "subscriptions.before_delete -> prevent_active_subscription_deletion",
            "auth.after_login -> update_last_login"
        ]
    }


if __name__ == "__main__":
    import uvicorn

    print("Starting Kirak API with Hooks...")
    print("Docs: http://localhost:8000/docs")
    print("")

    uvicorn.run("with_hooks:app", host="0.0.0.0", port=8000, reload=True)
