# Kirak Examples

Runnable Python scripts. Each is self-contained and can be run independently.

---

## Examples

| File | What it covers |
|------|---------------|
| [`quickstart.py`](quickstart.py) | Minimal app, all CRUD auto-generated |
| [`with_hooks.py`](with_hooks.py) | Hooks integration |
| [`production_setup.py`](production_setup.py) | Production middleware, health checks |
| [`custom_routes.py`](custom_routes.py) | Custom routes that run as their caller, with GraphQL aggregates instead of raw SQL |
| [`notifications.py`](notifications.py) | Email, SMS, push, chat, webhook and in-app notifications |
| [`payments.py`](payments.py) | Payments with any configured provider (Stripe, Razorpay, Square, PayPal, Paddle, Paystack, Flutterwave, Mercado Pago, Xendit, Airwallex, Omise, Telr) |
| [`database_agnostic.py`](database_agnostic.py) | MySQL, PostgreSQL and SQLite dialect portability |
| [`storage.py`](storage.py) | File and image upload |
| [`scheduler.py`](scheduler.py) | Background jobs |
| [`custom_module.py`](custom_module.py) | Build and register a custom Kirak module |
| [`ai.py`](ai.py) | AI generation, chat, agents |
| [`custom_payment_provider.py`](custom_payment_provider.py) | Add a custom payment gateway |
| [`monitoring.py`](monitoring.py) | RED metrics, request tracing, OpenMetrics |
| [`custom_storage_provider.py`](custom_storage_provider.py) | Add a custom storage provider (several instances, chosen per call) |
| [`custom_email_provider.py`](custom_email_provider.py) | Add a custom email provider (a development outbox) |
| [`custom_scheduler_backend.py`](custom_scheduler_backend.py) | Add a custom queue backend that runs beside the database |
| [`custom_im_provider.py`](custom_im_provider.py) | Add a custom chat provider (Mattermost) |
| [`vector_rag.py`](vector_rag.py) | Store documents in a vector index and give an agent a search tool over them (RAG) |
| [`custom_vector_provider.py`](custom_vector_provider.py) | Add a custom vector store (in memory) |
| [`document_ingestion_recipe.py`](document_ingestion_recipe.py) | Extract text from PDFs and other files, chunk it, and store it for search |
| [`tenant_scoping/`](tenant_scoping/main.py) | A multi-tenant app: companies as tenants, projects and tasks scoped to them, member management, owner-only writes (SQLite, its own `kirak.json` and `models/`) |

### Running examples

```bash
cp .env.example .env   # fill in database credentials
kirak db makemigrations  # writes the first migration into migrations/
kirak db migrate         # creates the tables
python quickstart.py
```

Except `tenant_scoping/`, the apps share the models in `models/`: `orders`, and `profiles`, `product_images`
and `documents` for `storage.py`. An example that needs a module
shows the `kirak.json` settings for it at the top of its file: add them, then run the two `kirak db` commands
again, because a module can bring tables of its own.

`tenant_scoping/` is a project of its own. Set the auth keys below in `tenant_scoping/.env`, then:

```bash
cd tenant_scoping
kirak validate
kirak db makemigrations  # writes the first migration into migrations/
kirak db migrate         # creates the SQLite database and its tables
python main.py
```

---

## Environment Variables

All examples need the same core secrets in `.env`. The database type, host, port,
user and name are in the `database` block of `kirak.json`.

```env
DB_PASSWORD=mypassword

KIRAK_AUTH_JWT_SECRET_KEY=replace-with-a-32-byte-or-longer-secret
KIRAK_AUTH_JWT_REFRESH_SECRET_KEY=another-32-byte-or-longer-secret
KIRAK_AUTH_VERIFICATION_KEY=your-fernet-key
```

Generate a Fernet key:
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Optional module extras (install only what you use):

```bash
pip install 'kirak[notifications-ses,notifications-sns]'       # notifications.py
pip install 'kirak[all-payments]'                              # payments.py
pip install 'kirak[storage]'                                   # storage.py
pip install 'kirak[scheduler-redis,notifications-ses]'         # scheduler.py
pip install 'kirak[all-ai]'                                    # ai.py
pip install 'kirak[monitoring]'                                # monitoring.py
```

---

## Troubleshooting

### Database connection fails

Check your `.env` file and verify the database is reachable:
```bash
python -c "import asyncpg; print('asyncpg installed')"   # PostgreSQL
python -c "import asyncmy;  print('asyncmy installed')"   # MySQL
```

### Module not found (notifications/payments/etc.)

Install the required extra:
```bash
pip install "kirak[all-notifications,all-payments]"  # or the one provider extra you use
```

### JWT secret key error

Set the auth keys in `.env`:
```env
KIRAK_AUTH_JWT_SECRET_KEY=generate-a-secure-32-byte-or-longer-key
KIRAK_AUTH_JWT_REFRESH_SECRET_KEY=another-secure-32-byte-key
```

---

## Documentation

- Main docs: https://kirak.io/docs/
- GitHub: https://github.com/kirak-io/kirak
- Issues: https://github.com/kirak-io/kirak/issues
