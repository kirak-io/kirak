"""
7. Database Agnostic - MySQL, PostgreSQL & SQLite Support

This example demonstrates Kirak's database-agnostic architecture that allows
you to switch between MySQL, PostgreSQL and SQLite with just a configuration change.

Perfect for: Multi-database support, migration projects, team flexibility

What you'll learn:
- Switching databases via database.type in kirak.json
- Using the dialect system for portable queries
- Placeholder syntax differences (%s vs $1, $2 vs ?1, ?2)
- Database-specific features and workarounds
- Writing portable custom SQL queries
- Guarding raw SQL routes: raw SQL skips access rules, so those routes are for admins only

IMPORTANT: Your application code stays the same - only kirak.json changes!
"""

from decimal import Decimal

from fastapi import Depends, HTTPException, Query
from kirak import create_kirak_app
from kirak.auth.caller import requires
from typing import Annotated, Optional
from datetime import datetime, timedelta

app = create_kirak_app(
    models_path="./models/",
)

# Raw SQL skips the access rules of the models, so every route that uses it checks the caller
admin_only = Depends(requires("Admin"))


# =============================================================================
# BASIC USAGE - Same code works with MySQL and PostgreSQL
# =============================================================================

@app.get("/api/users")
async def get_users(limit: int = 10, page: int = 1):
    """
    Standard CRUD operations work identically on both databases.
    No code changes needed when switching databases!
    """
    kirak = app.get_kirak()

    # This works exactly the same on MySQL and PostgreSQL
    return await kirak.fetch("users", limit=limit, page=page, order_by="-created_at")  # Latest first


@app.post("/api/users")
async def create_user(data: dict):
    """Create user - works on both databases"""
    kirak = app.get_kirak()
    return await kirak.create("users", data)


# =============================================================================
# DIALECT SYSTEM - Write Portable Custom SQL
# =============================================================================

@app.get("/api/database/info")
async def get_database_info():
    """
    Get information about the current database configuration.
    Shows how to access dialect properties.
    """
    kirak = app.get_kirak()
    dialect = kirak.dialect

    return {
        "database_type": dialect.name,  # 'mysql', 'postgres' or 'sqlite'
        "default_port": dialect.default_port,  # 3306, 5432 or 0 (SQLite: a file)
        "supports_returning": dialect.supports_returning,  # False (MySQL) or True (PostgreSQL, SQLite)
        "placeholder_example": dialect.placeholder(0),  # '%s', '$1' or '?1'
    }


@app.get("/api/users/search-portable", dependencies=[admin_only])
async def portable_search(
    q: str,
    role: Optional[str] = None,
    is_active: Optional[bool] = None,
):
    """
    Demonstrates portable query building using the dialect system.
    This query works on BOTH MySQL and PostgreSQL!
    """
    kirak = app.get_kirak()
    dialect = kirak.dialect

    # Build query parts dynamically
    conditions = []
    params = []
    param_index = 0

    # Case-insensitive search - uses dialect.ilike_condition()
    # MySQL:      LOWER(first_name) LIKE LOWER(%s)
    # PostgreSQL: first_name ILIKE $1
    conditions.append(f"({dialect.ilike_condition('first_name', dialect.placeholder(param_index))} OR "
                     f"{dialect.ilike_condition('last_name', dialect.placeholder(param_index + 1))} OR "
                     f"{dialect.ilike_condition('email', dialect.placeholder(param_index + 2))})")
    params.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
    param_index += 3

    # Optional filters
    if role:
        conditions.append(f"role = {dialect.placeholder(param_index)}")
        params.append(role)
        param_index += 1

    if is_active is not None:
        conditions.append(f"is_active = {dialect.placeholder(param_index)}")
        params.append(is_active)
        param_index += 1

    # Soft delete check
    conditions.append("deleted_at IS NULL")

    # Build final query
    where_clause = " AND ".join(conditions)
    # Name the columns: SELECT * would return the password hash
    query = (
        "SELECT id, email, first_name, last_name, role, created_at "
        f"FROM users WHERE {where_clause} ORDER BY created_at DESC LIMIT 20"
    )

    results = await kirak.execute_query(query, tuple(params), fetch="all")

    return {
        "database": dialect.name,
        "query_used": query,  # Shows the actual query for debugging
        "results": results
    }


# =============================================================================
# PLACEHOLDER SYNTAX COMPARISON
# =============================================================================

@app.get("/api/examples/placeholders")
async def demonstrate_placeholders():
    """
    Shows the difference in placeholder syntax between databases.

    MySQL uses: %s, %s, %s (positional, all same)
    PostgreSQL uses: $1, $2, $3 (numbered, 1-indexed)
    """
    kirak = app.get_kirak()
    dialect = kirak.dialect

    # Generate placeholder examples
    placeholders = [dialect.placeholder(i) for i in range(5)]

    # Example query pattern
    example_query = (
        f"SELECT * FROM users "
        f"WHERE age > {dialect.placeholder(0)} "
        f"AND status = {dialect.placeholder(1)} "
        f"AND role IN ({dialect.placeholder(2)}, {dialect.placeholder(3)})"
    )

    return {
        "database": dialect.name,
        "placeholders": placeholders,
        "example_query": example_query,
        "mysql_equivalent": "SELECT * FROM users WHERE age > %s AND status = %s AND role IN (%s, %s)",
        "postgres_equivalent": "SELECT * FROM users WHERE age > $1 AND status = $2 AND role IN ($3, $4)"
    }


# =============================================================================
# PORTABLE DATE FUNCTIONS
# =============================================================================

@app.get("/api/users/recent", dependencies=[admin_only])
async def get_recent_users(days: int = 7):
    """
    Demonstrates portable date handling.

    Challenge: MySQL and PostgreSQL have different date function syntax:
    - MySQL: DATE_SUB(NOW(), INTERVAL 7 DAY)
    - PostgreSQL: CURRENT_TIMESTAMP - INTERVAL '7 days'

    Solution: Calculate the date in Python for full portability!
    """
    kirak = app.get_kirak()
    dialect = kirak.dialect

    # Calculate date in Python - works with both databases
    cutoff_date = datetime.now() - timedelta(days=days)

    query = f"""
        SELECT id, email, first_name, last_name, created_at
        FROM users
        WHERE created_at >= {dialect.placeholder(0)}
          AND deleted_at IS NULL
        ORDER BY created_at DESC
    """

    results = await kirak.execute_query(query, (cutoff_date,), fetch="all")

    return {
        "days": days,
        "cutoff_date": cutoff_date.isoformat(),
        "database": dialect.name,
        "users": results
    }


@app.get("/api/analytics/registrations-by-day", dependencies=[admin_only])
async def registrations_by_day(days: int = 30):
    """
    Portable analytics query for user registrations.
    Uses Python date calculation for database portability.
    """
    kirak = app.get_kirak()
    dialect = kirak.dialect

    cutoff_date = datetime.now() - timedelta(days=days)

    # DATE() function works on both MySQL and PostgreSQL
    query = f"""
        SELECT
            DATE(created_at) as registration_date,
            COUNT(*) as count
        FROM users
        WHERE created_at >= {dialect.placeholder(0)}
          AND deleted_at IS NULL
        GROUP BY DATE(created_at)
        ORDER BY registration_date DESC
    """

    results = await kirak.execute_query(query, (cutoff_date,), fetch="all")

    return {
        "period_days": days,
        "database": dialect.name,
        "daily_registrations": results
    }


# =============================================================================
# UPSERT (INSERT OR UPDATE) - Portable Implementation
# =============================================================================

@app.post("/api/users/upsert")
async def upsert_user(email: str, data: dict):
    """
    Demonstrates Kirak's portable upsert operation.

    Behind the scenes, Kirak generates different SQL:
    - MySQL: INSERT ... ON DUPLICATE KEY UPDATE
    - PostgreSQL: INSERT ... ON CONFLICT DO UPDATE

    Your code stays the same!
    """
    kirak = app.get_kirak()

    # Kirak handles the SQL differences automatically
    result = await kirak.upsert("users",
        where={"email": email},  # A unique field: the row to insert or update
        data=data,
    )

    return result


@app.get("/api/examples/upsert-syntax")
async def show_upsert_syntax():
    """
    Shows the UPSERT SQL syntax difference between databases.
    """
    kirak = app.get_kirak()
    dialect = kirak.dialect

    # Get the raw upsert query format
    mysql_syntax = """
    INSERT INTO users (email, name, age)
    VALUES (%s, %s, %s)
    ON DUPLICATE KEY UPDATE
        name = VALUES(name),
        age = VALUES(age)
    """

    postgres_syntax = """
    INSERT INTO users (email, name, age)
    VALUES ($1, $2, $3)
    ON CONFLICT (email) DO UPDATE SET
        name = EXCLUDED.name,
        age = EXCLUDED.age
    """

    return {
        "current_database": dialect.name,
        "mysql_upsert_syntax": mysql_syntax.strip(),
        "postgres_upsert_syntax": postgres_syntax.strip(),
        "note": "Kirak's kirak.upsert() handles this automatically!"
    }


# =============================================================================
# RETURNING CLAUSE - PostgreSQL Feature with MySQL Fallback
# =============================================================================

@app.post("/api/users/create-with-id")
async def create_user_get_id(data: dict):
    """
    Demonstrates how Kirak handles RETURNING clause differences.

    PostgreSQL supports: INSERT ... RETURNING id
    MySQL doesn't: Uses cursor.lastrowid instead

    Kirak handles this automatically in kirak.create()!
    """
    kirak = app.get_kirak()
    dialect = kirak.dialect

    # Standard create - Kirak returns the inserted ID regardless of database
    result = await kirak.create("users", data)

    return {
        "database": dialect.name,
        "supports_returning": dialect.supports_returning,
        "created_user": result,
        "note": "Kirak returns inserted_id on both databases automatically"
    }


@app.get("/api/examples/returning-support")
async def check_returning_support():
    """
    Shows RETURNING clause support by database.
    """
    kirak = app.get_kirak()
    dialect = kirak.dialect

    return {
        "database": dialect.name,
        "supports_returning": dialect.supports_returning,
        "explanation": {
            "mysql": "MySQL doesn't support RETURNING. Use cursor.lastrowid for auto-increment IDs.",
            "postgres": "PostgreSQL supports RETURNING clause to get inserted/updated values."
        },
        "kirak_behavior": "Kirak abstracts this - kirak.create() always returns inserted_id"
    }


# =============================================================================
# TRANSACTIONS - Same API, Different Drivers
# =============================================================================

@app.post("/api/orders/move-amount", dependencies=[admin_only])
async def move_amount(from_order_id: str, to_order_id: str, amount: Annotated[Decimal, Query(gt=0)]):
    """
    Demonstrates portable transaction handling: move an amount from one order to another.
    Works identically on MySQL (asyncmy), PostgreSQL (asyncpg) and SQLite.

    For plain model writes use @kirak.transaction() with kirak.create() and kirak.update().
    """
    if from_order_id == to_order_id:
        raise HTTPException(status_code=400, detail="Choose two different orders")

    kirak = app.get_kirak()
    dialect = kirak.dialect

    async with kirak.get_db_connection() as conn:
        async with conn.transaction():
            # All operations in this block are atomic
            # If any fails, everything is rolled back

            # Take it only if the order still has that much, checked in the same statement
            taken = await conn.execute(
                f"UPDATE orders SET amount = amount - {dialect.placeholder(0)} "
                f"WHERE id = {dialect.placeholder(1)} AND amount >= {dialect.placeholder(2)} AND deleted_at IS NULL",
                (amount, from_order_id, amount)
            )
            if taken.rowcount != 1:
                raise HTTPException(status_code=409, detail="No such order, or its amount is too small")

            added = await conn.execute(
                f"UPDATE orders SET amount = amount + {dialect.placeholder(0)} "
                f"WHERE id = {dialect.placeholder(1)} AND deleted_at IS NULL",
                (amount, to_order_id)
            )
            if added.rowcount != 1:
                # Raising rolls back the first update
                raise HTTPException(status_code=404, detail="The order to add to does not exist")

    return {
        "success": True,
        "database": dialect.name,
        "from_order_id": from_order_id,
        "to_order_id": to_order_id,
        "amount": amount
    }


# =============================================================================
# BULK OPERATIONS - Portable Implementation
# =============================================================================

@app.post("/api/orders/bulk-create")
async def bulk_create_orders(orders: list[dict]):
    """
    Demonstrates portable bulk insert: pass a list to kirak.create().

    Kirak writes the multi-row INSERT for the current database, and fills in the ids and
    timestamps that raw SQL would have to supply. The model's validation, access rules and
    hooks apply too, so this route needs no check of its own.
    """
    kirak = app.get_kirak()
    return await kirak.create("orders", orders)


# =============================================================================
# DATABASE SWITCHING GUIDE
# =============================================================================

@app.get("/api/database/switching-guide")
async def database_switching_guide():
    """
    Shows how to switch between MySQL and PostgreSQL.
    It's just a kirak.json change - your code stays the same!
    """
    return {
        "current_database": app.get_kirak().dialect.name,
        "switching_guide": {
            "step_1": "Install the database driver",
            "mysql_install": "pip install 'kirak[mysql]'",
            "postgres_install": "pip install 'kirak[postgres]'",
            "step_2": "Update the database block of kirak.json (the password stays in DB_PASSWORD)",
            "mysql_config": {
                "database": {"type": "mysql", "port": 3306}
            },
            "postgres_config": {
                "database": {"type": "postgres", "port": 5432}
            },
            "step_3": "Restart your application",
            "note": "No code changes required! Kirak handles all SQL differences."
        },
        "syntax_differences": {
            "placeholders": {
                "mysql": "%s (all same)",
                "postgres": "$1, $2, $3 (numbered)"
            },
            "case_insensitive_search": {
                "mysql": "LOWER(column) LIKE LOWER(%s)",
                "postgres": "column ILIKE $1"
            },
            "upsert": {
                "mysql": "ON DUPLICATE KEY UPDATE",
                "postgres": "ON CONFLICT DO UPDATE"
            },
            "returning": {
                "mysql": "Not supported (use lastrowid)",
                "postgres": "Supported (INSERT ... RETURNING id)"
            },
            "date_interval": {
                "mysql": "DATE_SUB(NOW(), INTERVAL 7 DAY)",
                "postgres": "CURRENT_TIMESTAMP - INTERVAL '7 days'",
                "portable": "Use Python datetime for calculations!"
            }
        }
    }


# =============================================================================
# BEST PRACTICES FOR PORTABLE CODE
# =============================================================================

@app.get("/api/examples/best-practices")
async def best_practices():
    """
    Best practices for writing database-portable code with Kirak.
    """
    return {
        "best_practices": [
            {
                "title": "Use Kirak CRUD methods when possible",
                "description": "kirak.fetch(), kirak.create(), kirak.update() handle all differences automatically",
                "example": "await kirak.fetch('users', {'age__gte': 18})"
            },
            {
                "title": "Use dialect.placeholder() for custom queries",
                "description": "Let Kirak generate the correct placeholder syntax",
                "example": "f\"SELECT * FROM users WHERE id = {dialect.placeholder(0)}\""
            },
            {
                "title": "Use dialect.ilike_condition() for case-insensitive search",
                "description": "Generates LOWER/LIKE for MySQL, ILIKE for PostgreSQL",
                "example": "dialect.ilike_condition('name', dialect.placeholder(0))"
            },
            {
                "title": "Calculate dates in Python",
                "description": "Avoid database-specific date functions",
                "example": "cutoff = datetime.now() - timedelta(days=7)"
            },
            {
                "title": "Use kirak.upsert() for insert-or-update",
                "description": "Kirak handles ON DUPLICATE KEY vs ON CONFLICT",
                "example": "await kirak.upsert('users', where={'email': ...}, data={...})"
            },
            {
                "title": "Avoid database-specific SQL when possible",
                "description": "Standard SQL (SELECT, JOIN, GROUP BY) works on both",
                "example": "Standard ANSI SQL is portable"
            }
        ]
    }


if __name__ == "__main__":
    import uvicorn

    kirak = None

    print("=" * 60)
    print("Database Agnostic Example")
    print("=" * 60)
    print("")
    print("This example demonstrates Kirak's database-agnostic architecture.")
    print("")
    print("To switch databases, just change the database block of kirak.json:")
    print('  MySQL:      "database": {"type": "mysql", "port": 3306}')
    print('  PostgreSQL: "database": {"type": "postgres", "port": 5432}')
    print("")
    print("Docs: http://localhost:8000/docs")
    print("Database Info: http://localhost:8000/api/database/info")
    print("Switching Guide: http://localhost:8000/api/database/switching-guide")
    print("=" * 60)

    uvicorn.run("database_agnostic:app", host="0.0.0.0", port=8000, reload=True)
