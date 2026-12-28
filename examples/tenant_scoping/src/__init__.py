# The project's Python. main.py passes register() to create_kirak_app(on_kirak_ready=...).
from src import hooks


def register(kirak):
    """Runs once Kirak is ready and before the routers are mounted."""
    hooks.register(kirak)
