"""
Example 9: Background Jobs & Cron Scheduling

Demonstrates the Kirak scheduler module:

  - Registering background task functions with @kirak.scheduler.task()
  - Registering cron jobs with @kirak.scheduler.cron()
  - Enqueuing jobs from hooks (atomic with DB backend)
  - Deferred / delayed job execution
  - Named queues and priority
  - Failure hooks and alerting
  - Running several backends at once and choosing one per call

The database provider uses your existing MySQL/PostgreSQL database.
No Redis or extra infrastructure required for development or simple deployments.

Prerequisites:
    pip install "kirak[notifications-ses]"  # or another notifications provider

kirak.json (required modules for this example):
    {
      "modules": ["notifications", "scheduler"],
      "scheduler": {
        "default_provider": "db",
        "providers": {
          "db": {"type": "database"}
        },
        "poll_interval": 5,
        "concurrency": 4
      }
    }

To run Redis alongside the database, add an instance and pass "provider" to enqueue
(or provider= to @kirak.scheduler.cron) when a job should go there:
        "providers": {
          "db":    {"type": "database"},
          "redis": {"type": "redis"}
        }
    await kirak.scheduler.enqueue({"task": "sync", "payload": {}, "provider": "redis"})

Environment variables (add to .env):
    # Redis provider (optional -- the database provider needs no extra config)
    # KIRAK_SCHEDULER_REDIS_URL=redis://localhost:6379      # instance named "redis"

    # RabbitMQ provider (optional)
    # KIRAK_SCHEDULER_RABBITMQ_URL=amqp://guest:guest@localhost/   # instance named "rabbitmq"
"""

import time
from datetime import datetime, timezone

from kirak import create_kirak_app


# -- Task and cron registration ---------------------------------------------

def register_tasks(kirak):
    """
    Register all background tasks and cron jobs.
    Called by on_kirak_ready BEFORE the worker starts, so all tasks are
    available when the first job is claimed from the queue.

    A task runs as guest by default. Tasks that read or delete protected rows use
    run_as="system".
    """

    # -- Background tasks ------------------------------------------------

    @kirak.scheduler.task("send_welcome_email")
    async def send_welcome_email(payload: dict) -> None:
        """Sends a welcome email after user registration."""
        user_id = payload.get("user_id")
        email = payload.get("email")
        name = payload.get("name", "there")

        await kirak.notifications.send_email({
            "to": email,
            "subject": "Welcome to our platform!",
            "html_body": f"<p>Hi {name}, your account is ready. User ID: {user_id}</p>",
            "text_body": f"Hi {name}, your account is ready. User ID: {user_id}",
        })

    @kirak.scheduler.task("generate_invoice", run_as="system")
    async def generate_invoice(payload: dict) -> None:
        """Generates and emails an invoice for an order."""
        order_id = payload.get("order_id")
        user_id = payload.get("user_id")

        # Fetch order details -- fetch uses flat filter params
        orders = await kirak.fetch("orders", {"id": order_id})
        if not orders.get("data"):
            raise ValueError(f"Order {order_id} not found")

        # Fetch user
        users = await kirak.fetch("users", {"id": user_id})
        if not users.get("data"):
            return

        user = users["data"][0]
        # ... generate PDF invoice and email it
        print(f"Invoice generated for order {order_id} -> {user['email']}")

    @kirak.scheduler.task("cleanup_expired_tokens", run_as="system")
    async def cleanup_expired_tokens(payload: dict) -> None:
        """Hard-deletes expired auth tokens to keep the table lean."""
        await kirak.destroy("auth_tokens", {"expires_at__lt": datetime.now(timezone.utc)})
        print("Expired auth tokens cleaned up")

    @kirak.scheduler.task("sync_analytics")
    async def sync_analytics(payload: dict) -> None:
        """Syncs user activity to an external analytics service."""
        user_id = payload.get("user_id")
        event = payload.get("event")
        # ... call analytics API
        print(f"Analytics synced: user={user_id} event={event}")

    # -- Cron jobs (standard 5-field cron syntax) ------------------------

    @kirak.scheduler.cron("0 9 * * 1-5", name="morning_digest", run_as="system")
    async def morning_digest(payload: dict) -> None:
        """Sends a daily digest to all active users at 09:00 UTC, Mon-Fri."""
        users = await kirak.fetch("users", {"is_active": True, "is_verified": True}, limit=100)  # one page
        for user in users.get("data", []):
            await kirak.notifications.send_email({
                "to": user["email"],
                "subject": "Your daily digest",
                "html_body": f"<p>Good morning {user['first_name']}!</p>",
                "text_body": f"Good morning {user['first_name']}!",
            })
        print(f"Morning digest sent to {len(users.get('data', []))} users")

    @kirak.scheduler.cron("0 0 1 * *", name="monthly_report")
    async def monthly_report(payload: dict) -> None:
        """Runs on the 1st of each month at midnight UTC."""
        print("Generating monthly report...")
        # ... aggregate stats, generate report, email to admins

    @kirak.scheduler.cron("*/30 * * * *", name="cleanup_tokens", run_as="system")
    async def scheduled_token_cleanup(payload: dict) -> None:
        """Cleans up expired tokens every 30 minutes.

        Runs the cleanup directly rather than enqueuing another job so that the
        cron distributed lock (held by whichever instance fires first) prevents
        duplicate executions under horizontal scaling.
        """
        await kirak.destroy("auth_tokens", {"expires_at__lt": datetime.now(timezone.utc)})
        print("Expired auth tokens cleaned up")

    # -- Hooks ------------------------------------------------------------

    @kirak.scheduler.hook("on_job_failure")
    async def on_job_failure(payload: dict) -> dict:
        """Alert the ops team when a job permanently fails."""
        job = payload.get("job", {})
        error = payload.get("error", "Unknown error")

        if job.get("attempts", 0) >= job.get("max_attempts", 3):
            # Only alert on permanent failure (not retryable errors)
            await kirak.notifications.send_email({
                "to": "ops@example.com",
                "subject": f"[ALERT] Job permanently failed: {job.get('task')}",
                "html_body": f"<p>Job ID: {job.get('id')}<br>Task: {job.get('task')}</p><pre>{error}</pre>",
                "text_body": f"Job ID: {job.get('id')}\nTask: {job.get('task')}\n\n{error}",
            })
        return payload

    # -- Enqueue from CRUD hooks ------------------------------------------

    @kirak.on("users").hook("after_create")
    async def on_user_created(result):
        """
        Enqueue a welcome email after every new user registration.

        With the database backend this is ATOMIC -- if the user INSERT
        rolls back, no phantom job row is left behind. Redis cannot do this.
        """
        user = result.get("data", {}) if isinstance(result.get("data"), dict) else {}
        if user:
            await kirak.scheduler.enqueue({
                "task": "send_welcome_email",
                "payload": {
                    "user_id": user.get("id"),
                    "email": user.get("email"),
                    "name": user.get("first_name", ""),
                },
            })
        return result

    @kirak.on("orders").hook("after_create")
    async def on_order_created(result):
        """Generate an invoice after an order is placed."""
        order = result.get("data", {}) if isinstance(result.get("data"), dict) else {}
        if order:
            # Run 30 seconds later: a delayed job
            await kirak.scheduler.enqueue({
                "task": "generate_invoice",
                "payload": {"order_id": order.get("id"), "user_id": order.get("user_id")},
                "run_at": int(time.time()) + 30,
            })
        return result


# -- Application setup --------------------------------------------------------

app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=register_tasks,
)


# -- Custom route showing manual enqueue -------------------------------------

@app.post("/trigger-report")
async def trigger_report():
    """Manually trigger a report generation (admin action)."""
    kirak = app.get_kirak()
    result = await kirak.scheduler.enqueue({
        "task": "generate_invoice",
        "payload": {"order_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"},
        "queue": "default",
        "priority": 5,                          # higher priority than normal
        "run_at": int(time.time()) + 60,        # start in 60 seconds
    })
    job_id = result["data"]["job_id"]
    return {"job_id": job_id, "message": "Report queued"}


@app.post("/critical-alert")
async def send_critical_alert(body: dict):
    """Enqueue a high-priority SMS alert on the 'critical' queue."""
    kirak = app.get_kirak()
    result = await kirak.scheduler.enqueue({
        "task": "sync_analytics",
        "payload": {"user_id": body.get("user_id"), "event": "critical_action"},
        "queue": "critical",
        "priority": 10,
    })
    return {"job_id": result["data"]["job_id"]}


if __name__ == "__main__":
    import uvicorn

    print("Starting Kirak API with the scheduler...")
    print("Docs: http://localhost:8000/docs")
    print("")

    uvicorn.run("scheduler:app", host="0.0.0.0", port=8000, reload=True)
