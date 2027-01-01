"""
1. Quickstart - Minimal Kirak Application

The least code needed to run a Kirak API. Perfect for: learning, prototypes, simple APIs

What you get:
- CRUD endpoints for every model in ./models/: /{model}/fetch, /{model}/create, /{model}/update, ...
- Auth endpoints: /auth/login, /auth/register, /auth/logout, /auth/me, ...
- GraphQL at /graphql
- API docs at /docs

Models directory: ./models/
  orders.json -- customers see and create their own orders; admins manage all of them

Run it: see "Running examples" in README.md
"""

from kirak import create_kirak_app

# ==================== Create app (ONE LINER!) ====================

# Kirak loads every *.json file in the models directory
app = create_kirak_app(models_path="./models/")

# ==================== Optional: Add custom routes ====================

@app.get("/")
async def root():
    """Status endpoint. custom_routes.py shows routes that read data as their caller."""
    return {
        "status": "running",
        "message": "Kirak API is running!",
        "docs": "/docs",
    }


# ==================== Run the application ====================

if __name__ == "__main__":
    import uvicorn

    print("Starting Kirak API...")
    print("API Docs: http://localhost:8000/docs")
    print("")

    uvicorn.run(
        "quickstart:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        log_level="info"
    )
