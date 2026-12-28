# Middleware & Request Context

Kirak configures an ASGI middleware pipeline automatically during application startup.

```mermaid
flowchart TD
    subgraph Inbound ["Inbound Pipeline (Outermost to Innermost)"]
        A["Client Request"] --> B["CORSMiddleware<br/>(When cors.enabled is true)"]
        B --> C["Custom App Middlewares<br/>(Registered via middlewares=[...])"]
        C --> D["SecurityHeadersMiddleware<br/>(nosniff, DENY, XSS, strict-origin)"]
        D --> E["OriginValidationMiddleware<br/>(DNS Rebinding & Origin Protection)"]
        E --> F["RequestContextMiddleware<br/>(Request ID & Principal Correlation)"]
        F --> G["MonitoringMiddleware<br/>(RED Request Timing & Metrics)"]
        G --> H["BodySizeLimitMiddleware<br/>(Enforces max_body_mb)"]
        H --> I["FastAPI Route Handler"]
    end
```

---

## Built-In Middleware Stack

`create_kirak_app()` mounts these middlewares in strict execution order:

1. **`CORSMiddleware` (Outermost):** Evaluates CORS preflight and origin headers when `cors.enabled: true` in `kirak.json`.
2. **Custom Middlewares:** Any middlewares supplied in `create_kirak_app(middlewares=[...])` execute here, surrounding Kirak's core pipeline.
3. **`SecurityHeadersMiddleware`:** Injects standard security headers into every response.
4. **`OriginValidationMiddleware`:** Validates browser `Origin` headers against `base_url` and `cors.origins` to prevent DNS rebinding attacks.
5. **`RequestContextMiddleware`:** Extracts or generates unique `X-Request-ID` correlation identifiers.
6. **`MonitoringMiddleware`:** Captures request duration and status codes when the `monitoring` module is enabled.
7. **`BodySizeLimitMiddleware` (Innermost):** Enforces payload limits (`max_body_mb`, default 10MB) before request bodies are buffered.

---

## `BodySizeLimitMiddleware`

* **File:** `kirak/middleware/body_size.py`
* **Configuration:** Defined by `max_body_mb` in `kirak.json` (default: **10 MB**).
* **Streaming Byte Enforcement:** Enforced directly on streaming bytes. Chunked requests without a `Content-Length` header are terminated as soon as transferred bytes exceed the limit.
* **Error Response:** Exceeding the threshold returns `413 PAYLOAD_TOO_LARGE` with the standard error envelope.
* **Upload Overrides:** Storage upload routes (`/storage/upload/*`) automatically use `image_max_size` or `file_max_size` plus 1MB for multipart form boundaries.

---

## `SecurityHeadersMiddleware`

* **File:** `kirak/middleware/security_headers.py`

Applies standard defensive headers to all responses:

| Header | Value | Description |
|---|---|---|
| `X-Content-Type-Options` | `nosniff` | Disables MIME type sniffing |
| `X-Frame-Options` | `DENY` | Prevents framing and clickjacking |
| `X-XSS-Protection` | `1; mode=block` | Enables browser XSS filters |
| `Referrer-Policy` | `strict-origin-when-cross-origin` | Protects referrer privacy across origins |
| `Strict-Transport-Security` | `max-age=31536000` | Only when kirak.json `hsts` is `true`: browsers use HTTPS only for the host for a year |

---

## `RequestContextMiddleware`

* **File:** `kirak/middleware/request_context.py`

Tracks every incoming request with an async correlation ID:

1. **Header Inspection:** Reads `X-Request-ID` from the request headers only when the connection comes from a `rate_limit.trusted_proxy_ips` address, and the value must match `^[a-zA-Z0-9-]{1,64}$`. Otherwise the request gets a standard UUID4, and any client value not used is logged with it.
2. **Context Propagation:** Stores the request ID in an async `ContextVar` accessible across all hooks, background tasks, and database operations.
3. **Response Header Attachment:** Emits `X-Request-ID` on all responses.
4. **Automatic Cleanup:** Resets context variables after response dispatch to prevent cross-request leakage.

### Context Access API

```python
from kirak.middleware.request_context import (
    get_request_id,
    get_user_id,
    get_current_user,
)

@kirak.on("orders").hook("after_create")
async def audit_order(result):
    req_id = get_request_id()
    user_id = get_user_id()
    kirak.logger.info(f"Order created under request {req_id} by user {user_id}")
    return result
```

---

## Logging Filters

Kirak injects two logging filters into all loggers automatically:

* **`RequestContextFilter` (`kirak/middleware/logging_filter.py`):** Formats log messages with the current request ID and user ID:
  ```
  2026-11-06 12:00:01 - [550e8400-e29b-41d4-a716-446655440000] - crud - INFO - [user:42] - [FETCH] Model: posts
  ```
* **`RedactionFilter` (`kirak/middleware/logging_filter.py`):** Automatically masks sensitive tokens, passwords, and authorization headers (`[REDACTED]`) before records reach log files or monitoring sinks.

---

## Adding Custom Middleware

Register third-party ASGI middlewares via `create_kirak_app()`:

```python
from starlette.middleware.gzip import GZipMiddleware
from kirak.kirak_instance import create_kirak_app

app = create_kirak_app(
    models_path="./models/",
    middlewares=[
        (GZipMiddleware, {"minimum_size": 1000}),
    ],
)
```
