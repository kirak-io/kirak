"""
Kirak Runtime - Quickstart Example

This is the SIMPLEST way to get started with Kirak.
Just 3 lines of code to create a full-featured API!

Features demonstrated:
- One-line app creation
- Automatic database connection
- Auto-mounted routes (CRUD + Auth)
- Ready to run!

Prerequisites:
1. Copy .env.example to .env and configure your database
2. Add your model files to models/ directory (see models/*.json for examples)
3. Run: python quickstart.py
"""

from kirak import create_kirak_app

# ==================== Create app (ONE LINER!) ====================

app = create_kirak_app(
    models_path="./models/",
    # CORS is configured in kirak.json -> cors section
)

# That's it! Your API is ready with:
# [x] Database connected automatically
# [x] All CRUD routes mounted at /{model}/fetch, /{model}/create, etc.
# [x] Auth routes at /auth/login, /auth/register, etc.

# ==================== Optional: Add custom routes ====================

@app.get("/")
async def root():
    """Health check endpoint"""
    return {
        "status": "running",
        "message": "Kirak API is running!",
        "docs": "/docs",
    }


@app.get("/users")
async def get_users():
    """Example: Custom route using Kirak"""
    kirak = app.get_kirak()  # Access Kirak instance

    # Fetch users using Kirak CRUD engine
    users = await kirak.fetch("users", {
        "limit": 10,
        "select": "id,email,first_name,last_name,role"
    })

    return users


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
