"""
3. Production Setup - Enterprise-Ready Configuration

This example shows how to set up Kirak for production with:
- External services (Redis, S3)
- Custom middleware
- Proper error handling
- Security headers
- Logging configuration
- Graceful shutdown

Perfect for: Production deployments, enterprise applications

kirak.json (the app's title, version, CORS and URL prefixes are settings there):
    {
      "title": "Production Kirak API",
      "description": "Enterprise-ready API built with Kirak Runtime",
      "version": "1.0.0",
      "modules": ["notifications"],
      "cors": {"enabled": true, "origins": ["https://yourdomain.com"]},
      "routes": {"crud_prefix": "/api"}
    }

With "routes.crud_prefix": "/api", CRUD is at /api/users/fetch; auth stays at /auth/login.
"""

from kirak import create_kirak_app
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse
import logging

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


# ==================== External Services (Mock) ====================

class RedisClient:
    """Mock Redis client - replace with actual aioredis"""
    async def initialize(self):
        logger.info("Redis connected")

    async def close(self):
        logger.info("Redis disconnected")

    async def get(self, key):
        return None

    async def set(self, key, value, ex=None):
        pass


class S3Client:
    """Mock S3 client - replace with a real one, or use the storage module"""
    async def initialize(self):
        logger.info("S3 client initialized")

    async def close(self):
        logger.info("S3 client closed")


# Global service instances
redis_client = None
s3_client = None


# ==================== Lifecycle Callbacks ====================

async def startup_handler(app):
    """Initialize external services BEFORE Kirak starts"""
    global redis_client, s3_client

    logger.info("Initializing external services...")

    # Initialize Redis
    redis_client = RedisClient()
    await redis_client.initialize()
    app.state.redis = redis_client

    # Initialize S3
    s3_client = S3Client()
    await s3_client.initialize()
    app.state.s3 = s3_client

    logger.info("External services initialized")


async def shutdown_handler(app):
    """Cleanup external services AFTER Kirak shuts down"""
    logger.info("Shutting down external services...")

    if s3_client:
        await s3_client.close()

    if redis_client:
        await redis_client.close()

    logger.info("Cleanup complete")


# ==================== Create Production App ====================

app = create_kirak_app(
    models_path="./models/",

    # Custom middlewares
    middlewares=[
        (GZipMiddleware, {"minimum_size": 1000}),
        (TrustedHostMiddleware, {
            "allowed_hosts": ["yourdomain.com", "*.yourdomain.com"]
        }),
    ],

    # Lifecycle callbacks
    on_startup=startup_handler,
    on_shutdown=shutdown_handler,
)


# ==================== Production Routes with Caching ====================

@app.get("/api/users/cached")
async def get_users_cached():
    """Example: Custom route with Redis caching"""
    kirak = app.get_kirak()
    redis = app.state.redis

    # Try to get from cache
    cached_users = await redis.get("users:all")
    if cached_users:
        logger.info("Returning cached users")
        return cached_users

    # Fetch from database
    users = await kirak.fetch("users", {
        "limit": 100,
        "select": "id,email,first_name,last_name,role"
    })

    # Cache for 5 minutes
    await redis.set("users:all", users, ex=300)
    logger.info("Cached users for 5 minutes")

    return users


@app.post("/api/upload")
async def upload_file():
    """Example: File upload to S3"""
    s3 = app.state.s3

    # Mock file upload
    logger.info("Uploading file to S3...")

    return {
        "success": True,
        "message": "File uploaded successfully",
        "url": "https://s3.amazonaws.com/bucket/file.pdf"
    }


@app.get("/health")
async def health_check():
    """Production health check endpoint"""
    kirak = app.get_kirak()

    # Check database connection
    try:
        await kirak.execute_query("SELECT 1", fetch="one")
        db_status = "healthy"
    except Exception as e:
        logger.error(f"Database health check failed: {e}")
        db_status = "unhealthy"

    return {
        "status": "running",
        "database": db_status,
        "redis": "connected" if redis_client else "disconnected",
        "s3": "connected" if s3_client else "disconnected",
        "version": "1.0.0"
    }


# ==================== Error Handlers ====================

@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    """Global error handler for production"""
    logger.error(f"Unhandled exception: {exc}", exc_info=True)

    return JSONResponse(
        status_code=500,
        content={"statusCode": 500, "status": "error", "message": "Internal server error", "data": None},
    )


if __name__ == "__main__":
    import uvicorn

    logger.info("Starting Production Kirak API...")
    logger.info("API Docs: http://localhost:8000/docs")
    logger.info("Health:   http://localhost:8000/health")
    logger.info("")

    uvicorn.run(
        "production_setup:app",
        host="0.0.0.0",
        port=8000,
        reload=False,  # Disable reload in production
        log_level="info",
        access_log=True
    )
