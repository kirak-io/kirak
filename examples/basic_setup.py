"""
1. Basic Setup - Minimal Kirak Application

This example shows the absolute minimum code needed to get a Kirak API running.
Perfect for: Quick prototypes, learning, simple APIs

What you get:
- Full CRUD API for all models defined in ./models/
- JWT authentication (always built-in -- no modules config needed)
- Auto-generated API documentation at /docs
- All in just a few lines!

Models directory: ./models/
  transactions.json  -- payment transactions
  subscriptions.json -- subscriptions
"""

from kirak import create_kirak_app

# Point at the models directory -- Kirak loads all *.json files automatically
app = create_kirak_app(
    models_path="./models/"
)

# That's it! You now have:
# - CRUD endpoints: /{model}/fetch, /{model}/create, /{model}/update, /{model}/delete
# - Auth endpoints: /auth/login, /auth/register, /auth/logout, /auth/me, etc.
# - GraphQL endpoint: /graphql
# - API docs: /docs


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("basic_setup:app", host="0.0.0.0", port=8000, reload=True)
