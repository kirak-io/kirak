# Integrations

The **Integrations Module** allows signed-in users to connect their third-party accounts or allows the application to utilize app-level API keys. Kirak securely manages, encrypts (AES-GCM), and automatically refreshes tokens, providing a pre-configured `httpx.AsyncClient` for application API calls.

Kirak bundles **15 foundational integration profiles** directly out of the box, with **100+ additional community-contributed profiles** available in the dedicated public repository [`kirak-io/kirak-integration-profiles`](https://github.com/kirak-io/kirak-integration-profiles), where new SaaS integrations and third-party APIs are rapidly added by the team and open-source contributors. Custom OAuth2 and API key integrations can also be defined without modifying Kirak core.

---

## Installation & Setup

Install the integrations extra:

```bash
pip install "kirak[integrations]"
```

**Keyring Requirement:**
The module requires a dedicated encryption keyring set via `KIRAK_AUTH_ENCRYPTION_KEYS`. Stored OAuth tokens and API keys are encrypted at rest with AES-GCM. There is no fallback to the JWT secret, ensuring stored credentials remain decoupled from session secrets.

Generate a keyring key:

```bash
export KIRAK_AUTH_ENCRYPTION_KEYS="$(python -c 'import os,base64;print(base64.b64encode(os.urandom(32)).decode())')"
```

**Enable the module** in `kirak.json`:

```json
{
  "modules": ["integrations"]
}
```

`kirak db makemigrations` writes the migration that creates the two internal tables when the module is enabled:
- `integration_connections`: Encrypted access tokens, refresh tokens, scopes, and account metadata.
- `integration_webhook_events`: Incoming webhook deliveries, processing status, and retries.

---

## Architectural Lifecycle & Connect Handshake

Connecting a user's third-party account uses a secure 3-step handshake with time-limited single-use tickets and PKCE validation:

```mermaid
sequenceDiagram
    autonumber
    actor User as User Browser / Mobile App
    participant App as Frontend Application
    participant Kirak as Kirak API Server
    participant Provider as Third-Party OAuth Provider (GitHub / Google)

    Note over User,Provider: Step 1: Start Connect Handshake
    App->>Kirak: POST /integrations/{name}/connect<br/>{return_to: "https://app.example/settings", connect: {...}}
    Kirak->>Kirak: Validate return_to against auth.redirect_urls<br/>Generate 60s single-use signed ticket
    Kirak-->>App: Return {connect_url: "https://api.example/integrations/github/connect?ticket=..."}

    Note over User,Provider: Step 2: Open Connect in Browser
    App->>User: Redirect or open connect_url in system browser
    User->>Kirak: GET /integrations/github/connect?ticket=...
    Kirak->>Kirak: Consume ticket (replay prevention)<br/>Derive PKCE verifier & set secure state cookie
    Kirak-->>User: 302 Redirect to Provider authorize URL
    User->>Provider: User authenticates and grants requested scopes

    Note over User,Provider: Step 3: Callback & Token Encryption
    Provider-->>User: 302 Redirect to /integrations/github/callback?code=...&state=...
    User->>Kirak: GET /integrations/github/callback?code=...&state=...
    Kirak->>Kirak: Verify state, expiry, and state cookie
    Kirak->>Provider: POST token exchange (code + PKCE verifier)
    Provider-->>Kirak: Return access_token, refresh_token, expires_in
    Kirak->>Provider: GET user account label (login/email)
    Kirak->>Kirak: Encrypt credentials with AES-GCM (KIRAK_AUTH_ENCRYPTION_KEYS)<br/>Save to integration_connections table
    Kirak-->>User: 302 Redirect to return_to?integration=github&status=connected
    User->>App: User returns to application settings with connection active
```

The callback also accepts a form POST, for a provider that sends the code and state that way
(`response_mode=form_post`, such as Sign in with Apple): the profile asks for it with
`auth.authorize_params` `{"response_mode": "form_post"}`, the fields are read from the
`application/x-www-form-urlencoded` body instead of the query, and the answer is a 303 to `return_to`.
Such a POST comes from the provider's site, and a browser sends no `SameSite=Lax` cookie on a
cross-site POST, so with an `https` `base_url` the state cookie is `SameSite=None; Secure; HttpOnly`,
sent only to the callback's own path. On plain `http` (local development) it stays `SameSite=Lax`,
since browsers refuse `SameSite=None` without `Secure`; a form-post provider needs an `https`
redirect URL anyway.

A few services differ from this flow, and their profiles say how:

- **A registered name instead of the callback URL** (eBay's RuName): `auth.redirect_uri` names a
  setting whose value is sent as `redirect_uri`. Register Kirak's callback URL with the service as
  that name's accept URL.
- **The code in another callback field** (Amazon SP-API's `spapi_oauth_code`): `auth.code_param`.
- **A log-in hop** (Amazon SP-API): after consent the service sends the browser to the app's log-in
  URL and waits to be sent back. With `auth.login_hop`, Kirak serves that URL at
  `/integrations/{name}/callback/login`: register it with the service. It checks that the browser is
  the one that started the connect (a second `HttpOnly` cookie holds the state, under the callback's
  path), and sends it to the service's return URL, which must be `https` on a host the profile lists,
  with the state and `redirect_uri`.

---

## Declaring Instances in `kirak.json`

Named entries under `integrations.providers` represent configured third-party services. An integration uses either `oauth2` (user-connected accounts) or `api_key` (single shared key or per-user key).

```json
{
  "modules": ["integrations"],
  "integrations": {
    "providers": {
      "github": {
        "profile": "github",
        "client_id": "Iv1.abc123xyz"
      },
      "slack": {
        "profile": "slack",
        "client_id": "123.456"
      },
      "weather": {
        "type": "api_key",
        "base_url": "https://api.openweathermap.org/data/3.0",
        "key_owner": "app"
      }
    }
  }
}
```

Secrets are read from environment variables matching `KIRAK_INTEGRATION_<INSTANCE>_<SECRET>`, never from `kirak.json`. Kirak has four secret names, each tied to what Kirak does with it:

| Secret | Environment Variable | Read when |
|---|---|---|
| `client_secret` | `KIRAK_INTEGRATION_<NAME>_CLIENT_SECRET` | An `oauth2` instance sends it: `token_auth` `basic` (the default) or `body`, `call_with: client_secret`, or a revoke or webhook check that uses it (*Required*) |
| `private_key` | `KIRAK_INTEGRATION_<NAME>_PRIVATE_KEY` | `token_auth: private_key_jwt`: the PEM key that signs the client's JWT (*Required*) |
| `webhook_secret` | `KIRAK_INTEGRATION_<NAME>_WEBHOOK_SECRET` | The profile's webhooks are checked with it; needed only when the app takes webhooks |
| `api_key` | `KIRAK_INTEGRATION_<NAME>_API_KEY` | An `api_key` instance with `key_owner: app` (*Required*). With `key_owner: user`, each user saves their own key |

A public OAuth client (`token_auth: none`) has no client secret: Kirak sends only the client id on the token request, and the instance must use PKCE.

Each profile declares the secrets it uses in its `secrets` section, with the service's own name for each one and where to get it (for Stripe, `api_key` is the **Secret key** under Dashboard > Developers > API keys). `kirak env`, `kirak validate` and `kirak integrations list` show that text next to a secret that is not set.

<details>
<summary><strong>All Integrations Settings, Instance Settings & Environment Variables</strong></summary>

<!-- TABLE START: integrations-settings (generated by scripts/gen_reference.py; do not edit) -->

| `integrations` key | Type | Description |
|---|---|---|
| `providers` | object | Integration instances (types oauth2, api_key), by name. type may be left out when the instance names a profile. |

<!-- TABLE END: integrations-settings -->

<!-- TABLE START: integrations-providers (generated by scripts/gen_reference.py; do not edit) -->

`<INSTANCE>` is the provider instance's name in kirak.json, upper-cased: an instance
named `main` reads `..._MAIN_...`.

**`oauth2`** (no extra install) -- An OAuth 2 provider. Each user connects their own account.

Credential check (`check()`): the token endpoint with the client credentials, once a profile or token_url is known.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `base_url` | kirak.json |  | API base URL, https. Required unless the profile gives one. Relative paths in client() resolve against it. |
| `settings` | kirak.json |  | Values the profile asks for, such as a tenant (Microsoft) or a shop (Shopify). |
| `client_id` | kirak.json | required | The app's OAuth client id. |
| `profile` | kirak.json |  | A profile name (bundled or in integrations/) that fills the URLs, default scopes, PKCE and the account lookup. |
| `authorize_url` | kirak.json |  | Authorize endpoint, https. Needed without a profile. |
| `token_url` | kirak.json |  | Token endpoint, https. Needed without a profile. |
| `refresh_url` | kirak.json |  | Refresh endpoint, https. Defaults to token_url. |
| `revoke_url` | kirak.json |  | Revoke endpoint, https. Used on disconnect when it is set. |
| `scope` | kirak.json |  | Scopes to ask for. Replaces the profile's default scopes; its offline scope is still added. A list, or a space or comma separated string. |
| `authorize_params` | kirak.json |  | Extra query parameters on the authorize URL. |
| `pkce` | kirak.json |  | S256 PKCE. Default from the profile, else true. |
| `grant` | kirak.json |  | authorization_code (default): each user connects their account. client_credentials: one app-level token for the instance, no user; the profile must list it in auth.grants. |
| `token_auth` | kirak.json |  | How the client proves itself at the token endpoint: basic (default) or body send the id and secret; private_key_jwt sends a signed JWT; none is a public client that sends only its id, with PKCE, and has no secret. Default from the profile. |
| `allowed_hosts` | kirak.json |  | Extra hosts the client may call. The base_url host is always allowed. |
| `multiple_accounts` | kirak.json |  | Allow more than one connection per user. Default false. |
| `timeout` | kirak.json |  | Request timeout in seconds. Default 30. |
| `audit_requests` | kirak.json |  | Record each outgoing call (method, host, path, status, duration, size) in integration_calls, when monitoring is on. Default false. |
| `audit_sample_rate` | kirak.json |  | The share of calls recorded when audit_requests is on, from 0 to 1. Default 1. |
| `KIRAK_INTEGRATION_<INSTANCE>_CLIENT_SECRET` | environment | required | The OAuth client secret. |
| `KIRAK_INTEGRATION_<INSTANCE>_WEBHOOK_SECRET` | environment |  | Checks webhook signatures, when the profile signs them with it. |
| `KIRAK_INTEGRATION_<INSTANCE>_PRIVATE_KEY` | environment |  | The PEM private key that signs the client's JWT, for a profile with token_auth private_key_jwt. |

**`api_key`** (no extra install) -- An API key. The app's own key from the environment, or one key each user saves.

Credential check (`check()`): the profile's verify request with the key, once a profile or verify is set.

| Name | Where | Required / default | Description |
|---|---|---|---|
| `base_url` | kirak.json |  | API base URL, https. Required unless the profile gives one. Relative paths in client() resolve against it. |
| `settings` | kirak.json |  | Values the profile asks for, such as a tenant or a shop. |
| `key_owner` | kirak.json | required | app: one key from the environment. user: each user saves their own. Required. |
| `auth` | kirak.json |  | Where the key goes: in (header, query or basic), name (header or query), an optional prefix (header), and a fixed password (basic: the key is the user name). |
| `profile` | kirak.json |  | A profile name (bundled or in integrations/) that fills the verify request and the auth placement. |
| `verify` | kirak.json |  | One request that proves the key works: method and path. |
| `allowed_hosts` | kirak.json |  | Extra hosts the client may call. The base_url host is always allowed. |
| `multiple_accounts` | kirak.json |  | Allow more than one saved key per user (key_owner user). Default false. |
| `timeout` | kirak.json |  | Request timeout in seconds. Default 30. |
| `audit_requests` | kirak.json |  | Record each outgoing call (method, host, path, status, duration, size) in integration_calls, when monitoring is on. Default false. |
| `audit_sample_rate` | kirak.json |  | The share of calls recorded when audit_requests is on, from 0 to 1. Default 1. |
| `KIRAK_INTEGRATION_<INSTANCE>_API_KEY` | environment |  | The app's key, when key_owner is app. Users save their own keys in the app. |
| `KIRAK_INTEGRATION_<INSTANCE>_WEBHOOK_SECRET` | environment |  | Checks webhook signatures, when the profile signs them with it. |

<!-- TABLE END: integrations-providers -->

</details>

---

## Integration Profiles

An **integration profile** is a declarative JSON specification defining all endpoints, PKCE rules, grant parameters, default scopes, account identity paths, rate limit handling, and webhook signature verification schemes for a specific third-party SaaS service.

### 1. Built-in Profiles (15 Bundled)

Kirak core bundles **15 foundational, pre-validated profiles** directly inside the runtime. When configuring any of these services, simply reference `"profile": "<name>"` in `kirak.json`:

| Bundled Profile Name | Service | Authentication Type | Supported Capabilities |
|---|---|---|---|
| `github` | GitHub | OAuth 2.0 (PKCE) | Repos, Issues, Webhooks, Token Revocation |
| `google` | Google Workspace | OAuth 2.0 | Drive, Calendar, Gmail, Sheets, Offline Access |
| `slack` | Slack | OAuth 2.0 | Chat, Channels, Bot Tokens, Incoming Webhooks |
| `hubspot` | HubSpot CRM | OAuth 2.0 | Contacts, Deals, Timeline Events |
| `shopify` | Shopify | OAuth 2.0 | Dynamic shop domain, Storefront / Admin API |
| `jira` | Atlassian Jira | OAuth 2.0 | Multi-site organization routing, Issues |
| `confluence` | Atlassian Confluence | OAuth 2.0 | Multi-site pages, Spaces |
| `dropbox` | Dropbox | OAuth 2.0 (PKCE) | Files, Folders, Query Handshake Webhooks |
| `stripe` | Stripe Connect | OAuth 2.0 | Express / Custom merchant accounts |
| `zoom` | Zoom | OAuth 2.0 | Meetings, URL validation handshakes |
| `salesforce` | Salesforce | OAuth 2.0 | Enterprise REST API, CRM Objects |
| `zendesk` | Zendesk | OAuth 2.0 | Dynamic subdomains, Support tickets |
| `intercom` | Intercom | OAuth 2.0 | Conversations, Users |
| `mailchimp` | Mailchimp | OAuth 2.0 | Audiences, Campaigns, Dynamic Data Centers |
| `xero` | Xero | OAuth 2.0 | Accounting, Multi-tenant tenant ID selection |

---

### 2. The Community Profile Repository (`kirak-integration-profiles`)

Beyond the 15 bundled profiles, Kirak maintains a dedicated, open-source profile repository:

👉 **[github.com/kirak-io/kirak-integration-profiles](https://github.com/kirak-io/kirak-integration-profiles)**

This repository hosts **100+ community-maintained profiles** (and rapidly growing!), allowing you to connect popular developer tools, productivity platforms, and enterprise software without writing custom OAuth integration code:

- **Productivity & Collaboration:** Notion, Linear, Airtable, Asana, Coda, Monday.com, ClickUp, Basecamp, Trello.
- **Developer Tools & Infrastructure:** GitLab, Bitbucket, Sentry, Datadog, PagerDuty, CircleCI, Vercel, Supabase.
- **Design & Creative:** Figma, Canva, Adobe Creative Cloud, Loom, Vimeo.
- **Social & Communications:** Twitter / X, LinkedIn, Discord, Reddit, TikTok Business, Meta Graph.
- **Finance, Billing & ERP:** QuickBooks Online, Plaid, Wave, FreshBooks, NetSuite.

---

### 3. Step-by-Step: Downloading & Adding a Profile to Your Project

Adding a community or custom profile to your Kirak application requires no Python code—just place the JSON profile in your project and reference it in `kirak.json`:

```mermaid
flowchart LR
    REPO["1. Browse Catalog<br/>kirak-io/kirak-integration-profiles"] --> DOWNLOAD["2. Download JSON<br/>Save to integrations/&lt;name&gt;.json"]
    DOWNLOAD --> MANIFEST["3. Declare in kirak.json<br/>providers: { '&lt;name&gt;': { 'profile': '&lt;name&gt;' } }"]
    MANIFEST --> SECRETS["4. Set Secrets in .env<br/>KIRAK_INTEGRATION_&lt;NAME&gt;_CLIENT_SECRET"]
    SECRETS --> VALIDATE["5. Verify via CLI<br/>kirak validate --json"]
```

#### Step 1: Download the Profile JSON File
Locate the desired provider profile in the [`kirak-integration-profiles`](https://github.com/kirak-io/kirak-integration-profiles) repository. Download the JSON file directly into your local project. For example, to add **Linear**:

```bash
# Create the integrations directory if it does not already exist
mkdir -p integrations

# Download the linear.json profile
curl -o integrations/linear.json https://raw.githubusercontent.com/kirak-io/kirak-integration-profiles/main/profiles/linear.json
```

#### Step 2: Store in the Project's `integrations/` Directory
Place the file inside the flat `integrations/` folder at your project root:

```
my-api/
+-- main.py
+-- kirak.json
+-- integrations/
|   +-- linear.json      # Downloaded community profile
|   +-- notion.json      # Another community profile
+-- models/
+-- src/
```

> [!IMPORTANT]
> **Filename Matching Requirement:**
> The filename stem must strictly match the `"name"` property defined within the JSON profile (`integrations/<name>.json`). If `linear.json` contains `"name": "linear"`, the file must be named `linear.json`.

> [!NOTE]
> **Overriding a bundled profile:** a file with a bundled profile's name (for example `integrations/github.json`) replaces the bundled profile completely. `kirak validate` warns with `integration_profile_overrides_bundled`, and later fixes to the bundled profile no longer apply while the file exists. For small changes, set the field on the instance in `kirak.json` instead. See [Building a provider profile](../guides/building-a-provider-profile.md#overriding-a-bundled-profile).

#### Step 3: Declare the Instance in `kirak.json`
Declare the new provider instance under `integrations.providers` in `kirak.json`:

```json
{
  "modules": ["integrations"],
  "integrations": {
    "providers": {
      "linear": {
        "profile": "linear",
        "client_id": "YOUR_LINEAR_CLIENT_ID",
        "scope": ["read", "write", "issues:create"]
      }
    }
  }
}
```

`scope` is optional: it replaces the profile's default scopes, and the profile's offline scope is still added so token refresh keeps working.

*(Note: You do not need to specify `"type": "oauth2"`—Kirak automatically detects the authentication type from the profile).*

#### Step 4: Add Secrets to `.env`
Set the secrets the profile declares in its `secrets` section in your `.env` file. `kirak env` lists them, with where to find each one in the service's console:

```ini
KIRAK_INTEGRATION_LINEAR_CLIENT_SECRET=lin_oauth_client_secret_...
KIRAK_INTEGRATION_LINEAR_WEBHOOK_SECRET=lin_wh_secret_...
```

#### Step 5: Validate Your Configuration
Run the Kirak CLI to verify that your new profile parses correctly, complies with JSON schemas, and satisfies all host allow-list rules:

```bash
# Validate schemas, routes, and profile rules
kirak validate

# Check that all required environment variables are set
kirak env
```

---

### 4. Contributing New Profiles to the Community

If you create an integration profile for a service that is not yet in the catalog, consider contributing it back to the community:
1. Inspect the JSON Schema for profiles: `kirak schema --print integration_profile`.
2. Validate your profile locally using `kirak validate`.
3. Submit a Pull Request to [github.com/kirak-io/kirak-integration-profiles](https://github.com/kirak-io/kirak-integration-profiles).

---

## Transparent Token Refresh & Calling the Provider

When your code makes an outgoing API call, Kirak automatically checks token expiration. If an access token is expired or approaching expiration, Kirak uses the refresh token to obtain a fresh access token transparently before sending the request:

```mermaid
sequenceDiagram
    autonumber
    participant Code as Backend Application Route
    participant Module as Kirak Integrations Module
    participant DB as App Database
    participant Provider as External Provider API (e.g. GitHub)

    Code->>Module: async with kirak.integrations.client("github") as gh:
    Module->>DB: Fetch connection row for current user
    DB-->>Module: Return encrypted credentials & expires_at

    alt Token Expired or Within Refresh Buffer
        Module->>Module: Acquire atomic refresh lease lock
        Module->>Provider: POST refresh_token request
        Provider-->>Module: Return fresh access_token & new expiry
        Module->>DB: Encrypt new token (AES-GCM) & UPDATE integration_connections
    end

    Module-->>Code: Yield configured httpx.AsyncClient (Base URL + Auth Headers)
    Code->>Provider: gh.get("/user/repos")
    Provider-->>Code: 200 OK (Repositories JSON)
```

### Keeping Unused Connections Alive

Kirak refreshes a connection when it is used, so a connection your app calls regularly does not lapse. A
refresh token that is never used does: some providers end it after a set time (QuickBooks, Xero and Box after
days or months unused). When that happens the connection's status becomes `needs_reauth` and the user
connects again, which is usually the right outcome for someone who stopped using your app.

If your app acts for users while they are away (a monthly sync, a quarterly report), you can keep their
connections alive with a [scheduler](scheduler.md) cron. Each connection's `refresh_expires_at` says when its
refresh token lapses, when the provider reports it or the profile knows it (`refresh_token_lifetime_days`);
connections without one are left out. The cron makes one cheap call on each connection that lapses soon:
the call refreshes the expired access token first, and a provider with a rolling refresh token issues a new
one with it.

```python
from datetime import datetime, timedelta, timezone

from kirak.core.exceptions import KirakException

# One cheap GET per integration to keep alive, relative to the integration's base URL.
KEEP_ALIVE_CALLS = {"xero": "/Organisation", "box": "/users/me"}
DAYS_BEFORE_EXPIRY = 7


def on_kirak_ready(kirak):

    @kirak.scheduler.cron("0 3 * * *", run_as="system")
    async def keep_integrations_alive(payload: dict) -> None:
        # Naive UTC: the form the connections table stores.
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=DAYS_BEFORE_EXPIRY)
        rows = await kirak.fetch("integration_connections", {
            "status": "active",
            "integration__in": list(KEEP_ALIVE_CALLS),
            "refresh_expires_at__lt": cutoff,
        }, limit=100)
        for row in rows["data"]:
            try:
                await kirak.integrations.get(row["integration"], KEEP_ALIVE_CALLS[row["integration"]],
                                             connection_id=row["id"])
            except KirakException:
                # A refused refresh has already marked the connection needs_reauth; the user reconnects.
                continue
```

The cron runs as `system`, which the connections table allows; `limit` keeps one run small, and the next day's
run picks up the rest. A provider whose refresh token has a fixed lifetime does not move
`refresh_expires_at` when it refreshes, so such a connection is called every day until it lapses; leave those
integrations out of `KEEP_ALIVE_CALLS`.

---

## Making API Calls in Code

### 1. Context Manager (`kirak.integrations.client`)

Provides an authenticated `httpx.AsyncClient` pre-scoped to the third-party base URL:

```python
# Calls for the current signed-in user:
async with kirak.integrations.client("github") as gh:
    response = await gh.get("/user/repos", params={"per_page": 100})
    response.raise_for_status()
    repos = response.json()

# In a background task or system worker (specify user_id explicitly):
async with kirak.integrations.client("github", user_id=target_user_id) as gh:
    await gh.post("/repos/acme/project/issues", json={"title": "Automated alert"})

# Specifying a connection ID when a user has multiple connected accounts:
async with kirak.integrations.client("github", connection_id=conn_id) as gh:
    ...
```

### 2. Convenience Methods

Execute one-off requests without managing a client context:

```python
# Direct one-line calls:
user = await kirak.integrations.get("github", "/user")
issue = await kirak.integrations.post("github", "/repos/acme/repo/issues", json={"title": "Bug"})
await kirak.integrations.delete("github", f"/repos/acme/repo/issues/{id}/lock")
```

### 3. FastAPI Route Dependency

Injects the signed-in user's client directly into endpoint handlers:

```python
from fastapi import APIRouter, Depends

router = APIRouter()

@router.get("/my-repos")
async def list_user_repos(gh=Depends(kirak.integrations.dependency("github"))):
    response = await gh.get("/user/repos")
    return response.json()
```

### 4. Automatic Pagination (`paginate`)

Iterate over all pages of a paginated API seamlessly:

```python
# Automatically follows 'Link: <...>; rel="next"' or JSON next links:
async for repo in kirak.integrations.paginate("github", "/user/repos"):
    print(repo["name"])
```

---

## Calling Third-Party APIs from Frontend (`/integrations/{name}/proxy`)

The proxy endpoint (`ALL /integrations/{name}/proxy`) allows authenticated web or mobile clients to invoke third-party APIs directly through Kirak without exposing OAuth client secrets, access tokens, or refresh tokens to client-side code.

### How the Proxy Route Works

```mermaid
sequenceDiagram
    autonumber
    actor User as Authenticated User
    participant Frontend as Frontend / Mobile App
    participant Proxy as Kirak /integrations/{name}/proxy
    participant Vault as Encrypted Token Store
    participant Upstream as External Provider API (e.g. GitHub)

    Frontend->>Proxy: GET /integrations/github/proxy?path=/user/repos<br/>Authorization: Bearer <kirak_jwt>
    Proxy->>Proxy: Validate Kirak user session (current_user)
    Proxy->>Vault: Retrieve & decrypt user's OAuth access token (AES-GCM)

    alt Token Expired
        Proxy->>Upstream: Transparent OAuth refresh_token exchange
        Upstream-->>Proxy: New access_token & refresh_token
        Proxy->>Vault: Re-encrypt & store fresh tokens
    end

    Proxy->>Proxy: Validate path (check_path: no '//', '..', or '://')
    Proxy->>Upstream: GET https://api.github.com/user/repos<br/>Authorization: Bearer <github_oauth_token>
    Upstream-->>Proxy: 200 OK (Provider JSON response)
    Proxy->>Proxy: Check response payload <= 64 KB
    Proxy-->>Frontend: 200 OK (Kirak envelope with upstream body & status)
```

1. **Authentication**: The client sends its standard Kirak session token (`Authorization: Bearer <kirak_token>` or auth cookie).
2. **Identity Resolution**: Kirak identifies the user, fetches their encrypted OAuth tokens, and transparently refreshes them if expired.
3. **Path Validation**: The `path` query parameter specifies the relative route and query parameters on the provider's API.
4. **Header & Secret Injection**: Kirak injects the provider's OAuth Bearer token or personal API key into the outgoing request.
5. **Enveloped Response**: Kirak returns the provider's status and response body wrapped in the canonical response envelope.

---

### Request Syntax & Supported Methods

The proxy route supports **`GET`**, **`POST`**, **`PUT`**, **`PATCH`**, and **`DELETE`**:

| Method | Upstream Effect | Body Handling |
|---|---|---|
| `GET` | Read resources | Body ignored; query string passed in `path` parameter |
| `POST` | Create resources | Request JSON parsed and forwarded to provider API |
| `PUT` | Replace resources | Request JSON parsed and forwarded to provider API |
| `PATCH` | Partially update resources | Request JSON parsed and forwarded to provider API |
| `DELETE` | Delete or unlink resources | Body ignored; query string passed in `path` parameter |

#### Path Formatting Rules (`path`)

The target endpoint on the third-party provider is supplied via the `path` query parameter:

- **Must start with `/`**: Represents the relative path against the provider's base URL (e.g. `path=/user` for `https://api.github.com/user`).
- **Supports embedded query strings**: Query parameters for the provider API go inside `path`. Write each `&` between them as `%26` (e.g. `path=/user/repos?sort=updated%26per_page=10`), or URL-encode the whole value. A plain `&` ends `path`, and the parameters after it never reach the provider.
- **Security restrictions**: Cannot start with `//`, contain backslashes `\`, contain protocol schemes (`://`), or contain directory traversal segments (`..`). Violations return `400 INTEGRATION_PATH_INVALID`.

---

### Practical Examples

#### 1. GET Request: Fetching GitHub Repositories

Retrieves the authenticated user's private and public repositories sorted by recent updates:

```bash
curl -X GET "http://localhost:8000/integrations/github/proxy?path=/user/repos?sort=updated%26per_page=5" \
  -H "Authorization: Bearer YOUR_KIRAK_ACCESS_TOKEN" \
  -H "Accept: application/json"
```

**Response:**

```json
{
  "statusCode": 200,
  "status": "success",
  "data": {
    "status": 200,
    "body": [
      {
        "id": 987654321,
        "name": "dashboard-ui",
        "full_name": "octocat/dashboard-ui",
        "private": true,
        "html_url": "https://github.com/octocat/dashboard-ui"
      }
    ],
    "provider_error": null,
    "elapsed_ms": 142
  }
}
```

> [!NOTE]
> `statusCode` is Kirak's HTTP status (`200`). `data.status` is the exact status code returned by the upstream provider (`200`, `201`, `404`, etc.).

---

#### 2. POST Request: Creating a GitHub Issue

Creates an issue in a repository using a `POST` request with a JSON payload:

```bash
curl -X POST "http://localhost:8000/integrations/github/proxy?path=/repos/octocat/dashboard-ui/issues" \
  -H "Authorization: Bearer YOUR_KIRAK_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "Fix alignment on mobile checkout",
    "body": "Found a visual regression on Safari mobile.",
    "labels": ["bug", "frontend"]
  }'
```

**Response:**

```json
{
  "statusCode": 200,
  "status": "success",
  "data": {
    "status": 201,
    "body": {
      "id": 11223344,
      "number": 42,
      "title": "Fix alignment on mobile checkout",
      "state": "open",
      "html_url": "https://github.com/octocat/dashboard-ui/issues/42"
    },
    "provider_error": null,
    "elapsed_ms": 195
  }
}
```

---

#### 3. POST Request: Sending a Slack Message

Posts a message into a Slack channel connected via user OAuth (`slack` integration):

```bash
curl -X POST "http://localhost:8000/integrations/slack/proxy?path=/chat.postMessage" \
  -H "Authorization: Bearer YOUR_KIRAK_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "channel": "C0123456789",
    "text": "Deployment completed successfully :white_check_mark:"
  }'
```

---

#### 4. PATCH / PUT Request: Closing a GitHub Issue

Modifies an existing resource using a `PATCH` request:

```bash
curl -X PATCH "http://localhost:8000/integrations/github/proxy?path=/repos/octocat/dashboard-ui/issues/42" \
  -H "Authorization: Bearer YOUR_KIRAK_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "state": "closed",
    "state_reason": "completed"
  }'
```

---

#### 5. DELETE Request: Unstarring a Repository

Removes a star from a repository using a `DELETE` request:

```bash
curl -X DELETE "http://localhost:8000/integrations/github/proxy?path=/user/starred/octocat/dashboard-ui" \
  -H "Authorization: Bearer YOUR_KIRAK_ACCESS_TOKEN"
```

**Response:**

```json
{
  "statusCode": 200,
  "status": "success",
  "data": {
    "status": 204,
    "body": null,
    "provider_error": null,
    "elapsed_ms": 88
  }
}
```

---

### Frontend Client Implementation (TypeScript / React)

Below is a reusable helper function demonstrating how to call the proxy endpoint in frontend applications:

```typescript
interface ProxyResponse<T = any> {
  statusCode: number;
  status: "success" | "error";
  data: {
    status: number;          // Upstream HTTP status (e.g. 200, 404, 422)
    body: T;                 // Upstream response payload
    provider_error: string | null;
    elapsed_ms: number;
  };
}

async function callIntegrationProxy<T = any>(
  integrationName: string,
  targetPath: string,
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE" = "GET",
  bodyData?: Record<string, any>
): Promise<T> {
  const token = localStorage.getItem("kirak_token");
  const encodedPath = encodeURIComponent(targetPath);

  const response = await fetch(`/integrations/${integrationName}/proxy?path=${encodedPath}`, {
    method,
    headers: {
      "Authorization": `Bearer ${token}`,
      "Content-Type": "application/json",
      "Accept": "application/json",
    },
    body: bodyData && ["POST", "PUT", "PATCH"].includes(method)
      ? JSON.stringify(bodyData)
      : undefined,
  });

  const result: ProxyResponse<T> = await response.json();

  if (!response.ok) {
    throw new Error(`Kirak Proxy Error (${response.status}): ${JSON.stringify(result)}`);
  }

  // Check whether the upstream provider reported a failure (e.g. 404 or 422)
  if (result.data.status >= 400) {
    throw new Error(
      `Upstream Provider Error (${result.data.status}): ${JSON.stringify(result.data.body)}`
    );
  }

  return result.data.body;
}

// Example: Fetching user issues in a component
async function loadIssues() {
  try {
    const issues = await callIntegrationProxy(
      "github",
      "/user/issues?state=open&filter=assigned"
    );
    console.log("Assigned issues:", issues);
  } catch (error) {
    console.error("Failed to load issues:", error);
  }
}
```

---

### Constraints & Error Scenarios

| Error Code | Status | Cause | Resolution |
|---|---|---|---|
| `INTEGRATION_PROXY_NOT_ALLOWED` | `403` | Attempted to call proxy on an instance configured with `key_owner: app` or client-credentials grant. | Call the integration from backend Python code via `kirak.integrations.client("<name>")` in a custom endpoint. |
| `INTEGRATION_PATH_INVALID` | `400` | The `path` parameter does not start with `/`, contains `//`, `\`, `://`, or `..`. | Format `path` as a clean relative path (e.g. `/user/repos`). |
| `AUTHENTICATION_ERROR` | `401` | Missing or invalid Kirak Bearer token or session cookie. | Authenticate user via `/auth/login` before calling the proxy. |
| `INTEGRATION_NOT_CONNECTED` | `404` | Current user has no active connection row for this integration. | Direct user to `/integrations/{name}/connect` to initiate OAuth authorization. |
| `INTEGRATION_RESPONSE_TOO_LARGE`| `413` | Upstream provider response exceeded 64 KB (`65,536` bytes). | Restrict query parameters (e.g. `per_page=20`) or stream response through a custom backend endpoint with `kirak.integrations.client()`. |
| `INTEGRATION_NEEDS_REAUTH` | `409` | The provider no longer accepts the connection: the user revoked access, or the refresh token expired. | Ask the user to connect the account again. |

---

## Handling Webhooks

Integrations automatically verify signatures and process incoming webhooks from external services:

```python
# Register an event handler in on_kirak_ready:
def on_kirak_ready(kirak):

    @kirak.integrations.on_webhook("github", "issues.opened")
    async def on_issue_opened(event: dict, connection: dict) -> None:
        issue = event["data"]["issue"]
        print(f"New issue opened in {issue['repository_url']}: {issue['title']}")

    # Handle all events from a provider:
    @kirak.integrations.on_webhook("slack", "*")
    async def on_all_slack_events(event: dict, connection: dict) -> None:
        ...
```

Incoming deliveries are validated against `KIRAK_INTEGRATION_<NAME>_WEBHOOK_SECRET` and recorded in `integration_webhook_events`. When a service checks the webhook URL first, the profile's `webhooks.handshake` answers it: a query parameter or a request header echoed back as text (Microsoft Graph's `validationToken`, Front's `x-front-challenge`), a JSON body field echoed back (Slack's `challenge`), or, after the signature check, an HMAC answer (Zoom) or a fixed answer (Discord). Background retries and cleanup are handled automatically via:
- `await kirak.integrations.retry_webhook_events(limit=100)`
- `await kirak.integrations.prune_webhook_events(days=7)`

---

## HTTP REST Endpoints

All endpoints are mounted under `/integrations` and require a signed-in user credential:

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/integrations` | User | List configured integrations and user's connection status |
| `GET` | `/integrations/connections` | User | List user's active connections (metadata only; never credentials) |
| `POST` | `/integrations/{name}/connect` | User | Initiate connection; returns 60-second `connect_url` |
| `GET` | `/integrations/{name}/connect` | Ticket | Browser entrypoint; sets state cookie and redirects to provider |
| `GET` | `/integrations/{name}/callback` | State | OAuth callback; exchanges token, encrypts, and redirects to `return_to` |
| `POST` | `/integrations/{name}/callback` | State | The same callback for `response_mode=form_post`: the code and state in a form body |
| `GET` | `/integrations/{name}/callback/login` | State cookie | The log-in hop of a profile with `auth.login_hop` (Amazon SP-API): back to the service with the state |
| `DELETE`| `/integrations/{name}/connections/{id}` | User | Revokes connection at provider and deletes local record |
| `PUT` | `/integrations/{name}/connections/{id}/site` | User | Sets active site for multi-tenant integrations (e.g. Jira / Confluence) |
| `POST` | `/integrations/{name}/connections/{id}/check`| User | Verifies connection health and reports missing scopes |
| `PUT` | `/integrations/{name}/key` | User | Saves user's personal API key for `key_owner: user` instances |
| `ALL` | `/integrations/{name}/proxy` | User | Proxy route for frontend callers (*Disallowed for app-owned keys*) |
| `POST` | `/integrations/{name}/webhooks` | Signature | Incoming signed webhook delivery endpoint |

> **Proxy Route Security Boundary:** The proxy route (`/integrations/{name}/proxy?path=...`) allows authenticated frontend users to call third-party APIs through Kirak using their personal OAuth connections. To protect developers, **app-owned API keys (`key_owner: app`) are strictly forbidden from proxy routes** (`403 INTEGRATION_PROXY_NOT_ALLOWED`). Backend code must call app-owned keys using `kirak.integrations.client()` in dedicated routes.
