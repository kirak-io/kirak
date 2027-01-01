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
from kirak.core.exceptions import ValidationError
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
        #     "model": "users",
        #     "record_id": user_id,
        #     "action": "update",
        #     "changes": changes
        # })

        return payload  # IMPORTANT: Always return the payload

    # Hook 3: Prevent deletion of completed orders
    @kirak.on("orders").hook("before_delete")
    async def prevent_completed_order_deletion(payload):
        """Don't allow deleting completed orders"""
        # The before_delete payload has the shape {"where": {...}}
        order_id = payload.get("where", {}).get("id")

        if order_id is None:
            return payload

        order = await kirak.fetch("orders", {"id": order_id}, select="id,status")

        if order.get("data") and order["data"][0].get("status") == "completed":
            logger.warning(f"Cannot delete completed order {order_id}")
            raise ValidationError("Cannot delete a completed order.")

        return payload

    # Hook 4: Record each successful login
    @kirak.auth.hook("after_login")
    async def log_login(result):
        """Log who signed in. Kirak keeps users.last_login_at up to date itself."""
        user = result.get("data", {}).get("user", {})
        logger.info(f"User {user.get('user_id')} logged in")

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
            "orders.before_delete -> prevent_completed_order_deletion",
            "auth.after_login -> log_login"
        ]
    }


if __name__ == "__main__":
    import uvicorn

    print("Starting Kirak API with Hooks...")
    print("Docs: http://localhost:8000/docs")
    print("")

    uvicorn.run("with_hooks:app", host="0.0.0.0", port=8000, reload=True)
