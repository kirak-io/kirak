# Social Authentication Providers Reference

Kirak features dynamic social authentication currently supporting an initial catalog of over 200 identity providers out of the box via `social-auth-core` and Kirak's specialized backends.

Kirak discovers the backends of the installed `social-auth-core` without importing them, so the catalog follows the installed version, and a provider you do not enable costs nothing at startup.

---

## Authentication Flow Comparison

Kirak supports two distinct social authentication paradigms:

```mermaid
sequenceDiagram
    autonumber
    critical Web Browser Flow (Redirect + State)
        actor User as Browser User
        participant App as Frontend Web App
        participant Kirak as Kirak Auth Engine
        participant IDP as Identity Provider (e.g. Google)

        App->>Kirak: GET /auth/{provider}/login
        Kirak-->>User: 302 Redirect to IDP (with state, and a PKCE challenge when the backend uses PKCE)
        User->>IDP: User consents & authenticates
        IDP-->>Kirak: GET /auth/{provider}/callback?code=...&state=...
        Kirak->>IDP: Server-to-server code exchange for tokens & user profile
        Kirak->>Kirak: Upsert user record in database
        Kirak-->>App: 302 Redirect to redirect_urls with one-time exchange code
        App->>Kirak: POST /auth/token/exchange {code: ...}
        Kirak-->>App: 200 OK (access_token & refresh_token)
    end

    critical Native Mobile SDK Flow (Direct Token Verification)
        actor Mobile as Mobile User
        participant SDK as Native App (iOS / Android)
        participant Kirak2 as Kirak Auth Engine
        participant IDP2 as Identity Provider API

        Mobile->>SDK: Tap "Sign in with Apple / Google"
        SDK->>IDP2: Authenticate natively via OS SDK
        IDP2-->>SDK: Return native ID Token / Access Token
        SDK->>Kirak2: POST /auth/{provider}/mobile {access_token / id_token}
        Kirak2->>IDP2: Cryptographically verify token signature & audience
        Kirak2->>Kirak2: Upsert user record in database
        Kirak2-->>SDK: 200 OK (access_token & refresh_token)
    end
```

---

## Configuration Architecture

Social authentication settings adhere to Kirak's separation between secrets and non-secrets:

1. **Non-Secret Settings (`kirak.json`)**: Configured under `auth.social.<provider>`.
2. **Secret Credentials (`.env`)**: The client secret is read from `SOCIAL_AUTH_<BACKEND>_SECRET`, the backend name upper-cased with `-` as `_` (`google-oauth2` reads `SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET`). The table below names the variable for every provider.
3. **Fail-Fast Startup**: At application startup, Kirak inspects all providers listed in `auth.social_providers`. If a provider is unknown, if required dependencies are missing, or if credentials are empty, Kirak halts startup with actionable setup instructions.

```json
{
  "auth": {
    "social_providers": [
      "google-oauth2",
      "apple-id",
      "github"
    ],
    "social": {
      "google-oauth2": {
        "client_id": "847291048123-xxx.apps.googleusercontent.com",
        "redirect_uri": "https://api.acme.com/auth/google-oauth2/callback",
        "scope": "openid email profile",
        "require_verified_email": true
      },
      "apple-id": {
        "client_id": "com.acme.app.web",
        "team_id": "9ABC123XYZ",
        "key_id": "DEF456GHIJ",
        "redirect_uri": "https://api.acme.com/auth/apple-id/callback",
        "scope": "name email"
      },
      "github": {
        "client_id": "Iv1.8391028301928374",
        "redirect_uri": "https://api.acme.com/auth/github/callback",
        "require_public_email": false
      }
    },
    "redirect_urls": [
      "https://app.acme.com/auth/callback",
      "acmeapp://oauth-callback"
    ]
  }
}
```

---

## Supported Standard Settings

All social providers support the following keys under `auth.social.<provider>` in `kirak.json`:

| Setting | Type | Default | Description |
|---|---|---|---|
| `client_id` | `string` | *Required* | Client application ID issued by the identity provider developer portal. |
| `redirect_uri` | `string` | *Required (Web)* | Authorized callback URL registered in the provider console. Must point to `/auth/<provider>/callback` (under `routes.auth_prefix`). |
| `scope` | `string` | *Provider default* | Space-separated OAuth scopes requested from the user. |
| `allow_no_email` | `boolean` | `false` | When `true`, a first sign-in from a provider that sends no email address creates the account without one. |
| `require_verified_email` | `boolean` | `false` | When `true`, refuses a first sign-in whose email address the provider does not mark as verified. |

---

## Major Provider Specifications

### 1. Google (`google-oauth2`)

- **Protocol**: OAuth 2.0
- **PKCE Support**: No
- **Secrets in `.env`**:
  - `SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET`
- **Specialized Manifest Keys**:
  - `audience` (`string`): Mobile client ID for iOS/Android token verification via `POST /auth/google-oauth2/mobile`.
  - `nonce` (`string`): Anti-replay cryptographic nonce.

---

### 2. Apple (`apple-id`)

- **Protocol**: OAuth 2.0
- **PKCE Support**: No
- **Secrets in `.env`**:
  - `SOCIAL_AUTH_APPLE_ID_SECRET`: the private key (`.p8` contents) that signs Apple's client secret.
- **Specialized Manifest Keys**:
  - `client_id` (`string`): Services ID (Web) or App Bundle ID (iOS).
  - `team_id` (`string`): 10-character Apple Developer Team ID.
  - `key_id` (`string`): 10-character Key ID for the private key.

---

### 3. GitHub (`github`)

- **Protocol**: OAuth 2.0
- **PKCE Support**: No
- **Secrets in `.env`**:
  - `SOCIAL_AUTH_GITHUB_SECRET`
- **Specialized Manifest Keys**:
  - `require_public_email` (`boolean`, default: `false`): If `true`, a first sign-in whose GitHub email address is private is refused (`SOCIAL_EMAIL_PRIVATE`) and the user is asked to make it public.

---

### 4. Microsoft Entra ID / Azure AD (`azuread-oauth2` & `azuread-v2-tenant-oauth2`)

- **Protocol**: OAuth 2.0
- **PKCE Support**: No
- **Secrets in `.env`**:
  - `SOCIAL_AUTH_AZUREAD_OAUTH2_SECRET` (`SOCIAL_AUTH_AZUREAD_V2_TENANT_OAUTH2_SECRET` for the tenant backend). A federated credential can stand in for the secret: `SOCIAL_AUTH_<BACKEND>_CLIENT_ASSERTION`, or `federated_token_file`.
- **Specialized Manifest Keys**:
  - `resource` (`string`): Target API resource URI.
  - `jwks_uri` (`string`): Key set used to check the ID token.

---

### 5. Discord (`discord`)

- **Protocol**: OAuth 2.0
- **PKCE Support**: No
- **Secrets in `.env`**:
  - `SOCIAL_AUTH_DISCORD_SECRET`

---

### 6. Auth0 (`auth0` & `auth0_openidconnect`)

- **Protocol**: OAuth 2.0 (`auth0`) or OpenID Connect (`auth0_openidconnect`)
- **PKCE Support**: `auth0_openidconnect` only
- **Secrets in `.env`**:
  - `SOCIAL_AUTH_AUTH0_SECRET` (`SOCIAL_AUTH_AUTH0_OPENIDCONNECT_SECRET`)
- **Specialized Manifest Keys**:
  - `domain` (`string`, *required*): Your Auth0 tenant domain (e.g. `acme.us.auth0.com`).

---

## Comprehensive Provider Table

Every backend Kirak can enable, generated from the catalog: its name, protocol, PKCE, `kirak.json` block, secret variable and other settings.

<!-- TABLE START: social-providers (generated by scripts/gen_reference.py; do not edit) -->

Every social login backend of the installed `social-auth-core` plus Kirak's own. Put the
`Name` in `kirak.json` under `auth.social_providers`, its non-secret settings in the
`kirak.json` block shown, and its secret in the environment variable shown (`none`: an
OpenID 2, SAML or other backend that takes no client secret). The same data,
with more detail per provider, is in `kirak catalog --json` (`social_providers`).

Some companies appear more than once, for different API or protocol variants (for
example `auth0` and `auth0_openidconnect`): pick the one matching the credentials you
were issued.

`Other settings` lists the settings the backend reads without a default, as keys of
its `kirak.json` block (for example `domain` for `auth0`). Some are required, some are
optional flags; see the backend's social-core documentation. The ones marked `(env)`
are secrets: set them as `SOCIAL_AUTH_<BACKEND>_<SETTING>`, for example
`SOCIAL_AUTH_AZUREAD_B2C_OAUTH2_CLIENT_ASSERTION`. Settings with a default can be set
the same way; `kirak catalog --json` lists them all (`extra_settings`).

Total: 210 (207 from social-core, 3 Kirak's own).

| Name | Provider | Protocol | PKCE | kirak.json block | Secret | Other settings | Notes |
|---|---|---|---|---|---|---|---|
| `amazon` | Login with Amazon | oauth2 |  | `auth.social.amazon` | `SOCIAL_AUTH_AMAZON_SECRET` |  |  |
| `angel` | Angel | oauth2 |  | `auth.social.angel` | `SOCIAL_AUTH_ANGEL_SECRET` |  |  |
| `apple-id` | Apple | oauth2 |  | `auth.social.apple-id` | `SOCIAL_AUTH_APPLE_ID_SECRET` | `email_as_username` |  |
| `arcgis` | Arcgis | oauth2 |  | `auth.social.arcgis` | `SOCIAL_AUTH_ARCGIS_SECRET` |  |  |
| `asana` | Asana | oauth2 |  | `auth.social.asana` | `SOCIAL_AUTH_ASANA_SECRET` | `estimate_expires_on` |  |
| `atlassian` | Atlassian | oauth2 |  | `auth.social.atlassian` | `SOCIAL_AUTH_ATLASSIAN_SECRET` |  |  |
| `auth0` | Auth0 | oauth2 |  | `auth.social.auth0` | `SOCIAL_AUTH_AUTH0_SECRET` | `domain` (required) |  |
| `auth0_openidconnect` | Auth0 (OpenID Connect) | openid_connect | yes | `auth.social.auth0_openidconnect` | `SOCIAL_AUTH_AUTH0_OPENIDCONNECT_SECRET` | `domain` (required) |  |
| `azuread-b2c-oauth2` | Azure AD B2C | oauth2 | yes | `auth.social.azuread-b2c-oauth2` | `SOCIAL_AUTH_AZUREAD_B2C_OAUTH2_SECRET` | `authority_url`, `client_assertion` (env), `federated_token_file`, `jwks_uri`, `policy` (required), `resource`, `tenant_name` |  |
| `azuread-oauth2` | Microsoft Entra ID | oauth2 | yes | `auth.social.azuread-oauth2` | `SOCIAL_AUTH_AZUREAD_OAUTH2_SECRET` | `authority_url`, `client_assertion` (env), `federated_token_file`, `jwks_uri`, `resource` |  |
| `azuread-oauth2-v2` | Microsoft Entra ID (v2 endpoint) | oauth2 | yes | `auth.social.azuread-oauth2-v2` | `SOCIAL_AUTH_AZUREAD_OAUTH2_V2_SECRET` | `authority_url`, `client_assertion` (env), `federated_token_file`, `jwks_uri`, `resource` |  |
| `azuread-tenant-oauth2` | Microsoft Entra ID (single tenant) | oauth2 | yes | `auth.social.azuread-tenant-oauth2` | `SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_SECRET` | `authority_url`, `client_assertion` (env), `federated_token_file`, `jwks_uri`, `resource` |  |
| `azuread-v2-tenant-oauth2` | Microsoft Entra ID (single tenant, v2 endpoint) | oauth2 | yes | `auth.social.azuread-v2-tenant-oauth2` | `SOCIAL_AUTH_AZUREAD_V2_TENANT_OAUTH2_SECRET` | `authority_url`, `client_assertion` (env), `federated_token_file`, `jwks_uri`, `resource` |  |
| `battlenet-oauth2` | Battlenet | oauth2 |  | `auth.social.battlenet-oauth2` | `SOCIAL_AUTH_BATTLENET_OAUTH2_SECRET` | `api_locale` |  |
| `belgiumeid` | Belgiumeid | openid |  | `auth.social.belgiumeid` | none |  |  |
| `bitbucket-datacenter-oauth2` | Bitbucket Datacenter | oauth2 | yes | `auth.social.bitbucket-datacenter-oauth2` | `SOCIAL_AUTH_BITBUCKET_DATACENTER_OAUTH2_SECRET` | `url` |  |
| `bitbucket-oauth2` | Bitbucket | oauth2 |  | `auth.social.bitbucket-oauth2` | `SOCIAL_AUTH_BITBUCKET_OAUTH2_SECRET` | `id_key` | Kirak backend |
| `box` | Box | oauth2 |  | `auth.social.box` | `SOCIAL_AUTH_BOX_SECRET` |  |  |
| `bungie` | Bungie | oauth2 |  | `auth.social.bungie` | `SOCIAL_AUTH_BUNGIE_SECRET` | `api_key` (env), `origin` |  |
| `cas` | Cas | openid_connect | yes | `auth.social.cas` | `SOCIAL_AUTH_CAS_SECRET` | `oidc_endpoint` (required) |  |
| `cat` | Cat | openid_connect | yes | `auth.social.cat` | `SOCIAL_AUTH_CAT_SECRET` |  |  |
| `cesid` | Cesid | openid_connect | yes | `auth.social.cesid` | `SOCIAL_AUTH_CESID_SECRET` |  |  |
| `chatwork` | Chatwork | oauth2 |  | `auth.social.chatwork` | `SOCIAL_AUTH_CHATWORK_SECRET` | `api_url` |  |
| `chem` | Chem | openid_connect | yes | `auth.social.chem` | `SOCIAL_AUTH_CHEM_SECRET` |  |  |
| `cilogon-oauth2` | Cilogon | oauth2 |  | `auth.social.cilogon-oauth2` | `SOCIAL_AUTH_CILOGON_OAUTH2_SECRET` |  |  |
| `classlink` | Classlink | oauth2 |  | `auth.social.classlink` | `SOCIAL_AUTH_CLASSLINK_SECRET` |  |  |
| `clever` | Clever | oauth2 |  | `auth.social.clever` | `SOCIAL_AUTH_CLEVER_SECRET` |  |  |
| `coding` | Coding | oauth2 |  | `auth.social.coding` | `SOCIAL_AUTH_CODING_SECRET` |  |  |
| `cognito` | Amazon Cognito | oauth2 |  | `auth.social.cognito` | `SOCIAL_AUTH_COGNITO_SECRET` | `pool_domain` |  |
| `coinbase` | Coinbase | oauth2 |  | `auth.social.coinbase` | `SOCIAL_AUTH_COINBASE_SECRET` |  |  |
| `coursera` | Coursera | oauth2 |  | `auth.social.coursera` | `SOCIAL_AUTH_COURSERA_SECRET` |  |  |
| `culture` | Culture | openid_connect | yes | `auth.social.culture` | `SOCIAL_AUTH_CULTURE_SECRET` |  |  |
| `dailymotion` | Dailymotion | oauth2 |  | `auth.social.dailymotion` | `SOCIAL_AUTH_DAILYMOTION_SECRET` |  |  |
| `daphne` | Daphne | openid_connect | yes | `auth.social.daphne` | `SOCIAL_AUTH_DAPHNE_SECRET` |  |  |
| `datagouv` | Datagouv | oauth2 |  | `auth.social.datagouv` | `SOCIAL_AUTH_DATAGOUV_SECRET` |  |  |
| `datascience` | Datascience | openid_connect | yes | `auth.social.datascience` | `SOCIAL_AUTH_DATASCIENCE_SECRET` |  |  |
| `deezer` | Deezer | oauth2 |  | `auth.social.deezer` | `SOCIAL_AUTH_DEEZER_SECRET` |  |  |
| `digitalocean` | DigitalOcean | oauth2 |  | `auth.social.digitalocean` | `SOCIAL_AUTH_DIGITALOCEAN_SECRET` |  |  |
| `discogs` | Discogs | oauth1 |  | `auth.social.discogs` | `SOCIAL_AUTH_DISCOGS_SECRET` |  |  |
| `discord` | Discord | oauth2 |  | `auth.social.discord` | `SOCIAL_AUTH_DISCORD_SECRET` |  |  |
| `discourse` | Discourse | other |  | `auth.social.discourse` | none | `server_url` |  |
| `disqus` | Disqus | oauth2 |  | `auth.social.disqus` | `SOCIAL_AUTH_DISQUS_SECRET` |  |  |
| `douban-oauth2` | Douban | oauth2 |  | `auth.social.douban-oauth2` | `SOCIAL_AUTH_DOUBAN_OAUTH2_SECRET` |  |  |
| `dribbble` | Dribbble | oauth2 |  | `auth.social.dribbble` | `SOCIAL_AUTH_DRIBBBLE_SECRET` |  |  |
| `drip` | Drip | oauth2 |  | `auth.social.drip` | `SOCIAL_AUTH_DRIP_SECRET` |  |  |
| `dropbox-oauth2` | Dropbox | oauth2 |  | `auth.social.dropbox-oauth2` | `SOCIAL_AUTH_DROPBOX_OAUTH2_SECRET` |  |  |
| `e-infra_cz` | E Infra Cz | openid_connect | yes | `auth.social.e-infra_cz` | `SOCIAL_AUTH_E_INFRA_CZ_SECRET` |  |  |
| `eduid` | Eduid | openid_connect | yes | `auth.social.eduid` | `SOCIAL_AUTH_EDUID_SECRET` |  |  |
| `eduid-staging` | Eduid Staging | openid_connect | yes | `auth.social.eduid-staging` | `SOCIAL_AUTH_EDUID_STAGING_SECRET` | `oidc_endpoint` (required) |  |
| `egi-checkin` | Egi Checkin | openid_connect | yes | `auth.social.egi-checkin` | `SOCIAL_AUTH_EGI_CHECKIN_SECRET` |  |  |
| `elixir` | Elixir | openid_connect | yes | `auth.social.elixir` | `SOCIAL_AUTH_ELIXIR_SECRET` |  |  |
| `email` | Email | other |  | `auth.social.email` | none |  |  |
| `energy` | Energy | openid_connect | yes | `auth.social.energy` | `SOCIAL_AUTH_ENERGY_SECRET` |  |  |
| `etsy` | Etsy | oauth2 | yes | `auth.social.etsy` | `SOCIAL_AUTH_ETSY_SECRET` |  |  |
| `eventbrite` | Eventbrite | oauth2 |  | `auth.social.eventbrite` | `SOCIAL_AUTH_EVENTBRITE_SECRET` |  |  |
| `eveonline` | Eveonline | oauth2 |  | `auth.social.eveonline` | `SOCIAL_AUTH_EVEONLINE_SECRET` |  |  |
| `evernote` | Evernote | oauth1 |  | `auth.social.evernote` | `SOCIAL_AUTH_EVERNOTE_SECRET` |  |  |
| `facebook` | Facebook | oauth2 |  | `auth.social.facebook` | `SOCIAL_AUTH_FACEBOOK_SECRET` |  |  |
| `facebook-app` | Facebook (canvas app) | oauth2 |  | `auth.social.facebook-app` | `SOCIAL_AUTH_FACEBOOK_APP_SECRET` |  |  |
| `facebook-limited-login` | Facebook Limited Login | openid_connect | yes | `auth.social.facebook-limited-login` | `SOCIAL_AUTH_FACEBOOK_LIMITED_LOGIN_SECRET` |  |  |
| `fairmat` | Fairmat | openid_connect | yes | `auth.social.fairmat` | `SOCIAL_AUTH_FAIRMAT_SECRET` |  |  |
| `fedora` | Fedora | openid |  | `auth.social.fedora` | none |  |  |
| `fedora-oidc` | Fedora | openid_connect | yes | `auth.social.fedora-oidc` | `SOCIAL_AUTH_FEDORA_OIDC_SECRET` |  |  |
| `fence` | Fence | openid_connect | yes | `auth.social.fence` | `SOCIAL_AUTH_FENCE_SECRET` |  |  |
| `fitbit` | Fitbit | oauth2 |  | `auth.social.fitbit` | `SOCIAL_AUTH_FITBIT_SECRET` |  |  |
| `flat` | Flat | oauth2 |  | `auth.social.flat` | `SOCIAL_AUTH_FLAT_SECRET` |  |  |
| `flickr` | Flickr | oauth1 |  | `auth.social.flickr` | `SOCIAL_AUTH_FLICKR_SECRET` |  |  |
| `foursquare` | Foursquare | oauth2 |  | `auth.social.foursquare` | `SOCIAL_AUTH_FOURSQUARE_SECRET` |  |  |
| `gitea` | Gitea | oauth2 |  | `auth.social.gitea` | `SOCIAL_AUTH_GITEA_SECRET` | `api_url` |  |
| `github` | GitHub | oauth2 |  | `auth.social.github` | `SOCIAL_AUTH_GITHUB_SECRET` |  |  |
| `github-app` | GitHub App | oauth2 |  | `auth.social.github-app` | `SOCIAL_AUTH_GITHUB_APP_SECRET` |  |  |
| `github-enterprise` | GitHub Enterprise | oauth2 |  | `auth.social.github-enterprise` | `SOCIAL_AUTH_GITHUB_ENTERPRISE_SECRET` | `url` (required) |  |
| `github-enterprise-org` | Github Enterprise Org | oauth2 |  | `auth.social.github-enterprise-org` | `SOCIAL_AUTH_GITHUB_ENTERPRISE_ORG_SECRET` | `name`, `url` (required) |  |
| `github-enterprise-team` | Github Enterprise Team | oauth2 |  | `auth.social.github-enterprise-team` | `SOCIAL_AUTH_GITHUB_ENTERPRISE_TEAM_SECRET` | `id`, `url` (required) |  |
| `github-org` | GitHub (organization members) | oauth2 |  | `auth.social.github-org` | `SOCIAL_AUTH_GITHUB_ORG_SECRET` | `name` |  |
| `github-team` | GitHub (team members) | oauth2 |  | `auth.social.github-team` | `SOCIAL_AUTH_GITHUB_TEAM_SECRET` | `id` |  |
| `gitlab` | GitLab | oauth2 |  | `auth.social.gitlab` | `SOCIAL_AUTH_GITLAB_SECRET` | `api_url` |  |
| `globus` | Globus | openid_connect | yes | `auth.social.globus` | `SOCIAL_AUTH_GLOBUS_SECRET` |  |  |
| `goclio` | Goclio | oauth2 |  | `auth.social.goclio` | `SOCIAL_AUTH_GOCLIO_SECRET` |  |  |
| `goclioeu` | Goclioeu | oauth2 |  | `auth.social.goclioeu` | `SOCIAL_AUTH_GOCLIOEU_SECRET` |  |  |
| `google-oauth` | Google (legacy OAuth 1) | oauth1 |  | `auth.social.google-oauth` | `SOCIAL_AUTH_GOOGLE_OAUTH_SECRET` | `id_key` |  |
| `google-oauth2` | Google | oauth2 |  | `auth.social.google-oauth2` | `SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET` | `id_key` |  |
| `google-onetap` | Google One Tap | other |  | `auth.social.google-onetap` | none | `id_key` | needs `pip install "social-auth-core[google-onetap]"` |
| `google-openidconnect` | Google (OpenID Connect) | openid_connect | yes | `auth.social.google-openidconnect` | `SOCIAL_AUTH_GOOGLE_OPENIDCONNECT_SECRET` | `id_key` |  |
| `grafana` | Grafana | oauth2 |  | `auth.social.grafana` | `SOCIAL_AUTH_GRAFANA_SECRET` |  |  |
| `helmholtz` | Helmholtz | openid_connect | yes | `auth.social.helmholtz` | `SOCIAL_AUTH_HELMHOLTZ_SECRET` |  |  |
| `hubspot` | HubSpot | oauth2 |  | `auth.social.hubspot` | `SOCIAL_AUTH_HUBSPOT_SECRET` |  |  |
| `immuno` | Immuno | openid_connect | yes | `auth.social.immuno` | `SOCIAL_AUTH_IMMUNO_SECRET` |  |  |
| `infraproxy` | Infraproxy | openid_connect | yes | `auth.social.infraproxy` | `SOCIAL_AUTH_INFRAPROXY_SECRET` |  |  |
| `infraproxy-staging` | Infraproxy Staging | openid_connect | yes | `auth.social.infraproxy-staging` | `SOCIAL_AUTH_INFRAPROXY_STAGING_SECRET` |  |  |
| `ing` | Ing | openid_connect | yes | `auth.social.ing` | `SOCIAL_AUTH_ING_SECRET` |  |  |
| `instagram` | Instagram | oauth2 |  | `auth.social.instagram` | `SOCIAL_AUTH_INSTAGRAM_SECRET` |  | Kirak backend |
| `justgiving` | Justgiving | oauth2 |  | `auth.social.justgiving` | `SOCIAL_AUTH_JUSTGIVING_SECRET` |  |  |
| `kakao` | Kakao | oauth2 |  | `auth.social.kakao` | `SOCIAL_AUTH_KAKAO_SECRET` |  |  |
| `keycloak` | Keycloak | oauth2 |  | `auth.social.keycloak` | `SOCIAL_AUTH_KEYCLOAK_SECRET` | `public_key` |  |
| `kick` | Kick | oauth2 | yes | `auth.social.kick` | `SOCIAL_AUTH_KICK_SECRET` |  |  |
| `lastfm` | Lastfm | other |  | `auth.social.lastfm` | none |  |  |
| `launchpad` | Launchpad | openid |  | `auth.social.launchpad` | none |  |  |
| `life_science` | Life Science | openid_connect | yes | `auth.social.life_science` | `SOCIAL_AUTH_LIFE_SCIENCE_SECRET` |  |  |
| `life_science_eosc` | Life Science Eosc | openid_connect | yes | `auth.social.life_science_eosc` | `SOCIAL_AUTH_LIFE_SCIENCE_EOSC_SECRET` |  |  |
| `line` | LINE | oauth2 |  | `auth.social.line` | `SOCIAL_AUTH_LINE_SECRET` |  |  |
| `linkedin-mobile-oauth2` | Linkedin Mobile | oauth2 |  | `auth.social.linkedin-mobile-oauth2` | `SOCIAL_AUTH_LINKEDIN_MOBILE_OAUTH2_SECRET` | `force_profile_language` |  |
| `linkedin-oauth2` | LinkedIn | oauth2 |  | `auth.social.linkedin-oauth2` | `SOCIAL_AUTH_LINKEDIN_OAUTH2_SECRET` | `force_profile_language` |  |
| `linkedin-openidconnect` | LinkedIn (OpenID Connect) | openid_connect | yes | `auth.social.linkedin-openidconnect` | `SOCIAL_AUTH_LINKEDIN_OPENIDCONNECT_SECRET` |  |  |
| `livejournal` | Livejournal | openid |  | `auth.social.livejournal` | none |  |  |
| `loginradius` | Loginradius | oauth2 |  | `auth.social.loginradius` | `SOCIAL_AUTH_LOGINRADIUS_SECRET` |  |  |
| `lyft` | Lyft | oauth2 |  | `auth.social.lyft` | `SOCIAL_AUTH_LYFT_SECRET` |  |  |
| `mailchimp` | Mailchimp | oauth2 |  | `auth.social.mailchimp` | `SOCIAL_AUTH_MAILCHIMP_SECRET` | `id_key` |  |
| `mailru` | Mailru | oauth2 |  | `auth.social.mailru` | `SOCIAL_AUTH_MAILRU_SECRET` |  |  |
| `mailru-oauth2` | Mailru | oauth2 |  | `auth.social.mailru-oauth2` | `SOCIAL_AUTH_MAILRU_OAUTH2_SECRET` |  |  |
| `mapmyfitness` | Mapmyfitness | oauth2 |  | `auth.social.mapmyfitness` | `SOCIAL_AUTH_MAPMYFITNESS_SECRET` |  |  |
| `mardi` | Mardi | openid_connect | yes | `auth.social.mardi` | `SOCIAL_AUTH_MARDI_SECRET` |  |  |
| `matWerk` | MatWerk | openid_connect | yes | `auth.social.matWerk` | `SOCIAL_AUTH_MATWERK_SECRET` |  |  |
| `mediawiki` | Mediawiki | oauth1 |  | `auth.social.mediawiki` | `SOCIAL_AUTH_MEDIAWIKI_SECRET` | `callback`, `mediawiki_url` (required) |  |
| `meetup` | Meetup | oauth2 |  | `auth.social.meetup` | `SOCIAL_AUTH_MEETUP_SECRET` |  |  |
| `mendeley-oauth2` | Mendeley | oauth2 |  | `auth.social.mendeley-oauth2` | `SOCIAL_AUTH_MENDELEY_OAUTH2_SECRET` |  |  |
| `microsoft-graph` | Microsoft account | oauth2 |  | `auth.social.microsoft-graph` | `SOCIAL_AUTH_MICROSOFT_GRAPH_SECRET` |  |  |
| `mineid` | Mineid | oauth2 |  | `auth.social.mineid` | `SOCIAL_AUTH_MINEID_SECRET` |  |  |
| `mixcloud` | Mixcloud | oauth2 |  | `auth.social.mixcloud` | `SOCIAL_AUTH_MIXCLOUD_SECRET` |  |  |
| `monzo` | Monzo | oauth2 |  | `auth.social.monzo` | `SOCIAL_AUTH_MONZO_SECRET` |  |  |
| `musicbrainz` | Musicbrainz | oauth2 |  | `auth.social.musicbrainz` | `SOCIAL_AUTH_MUSICBRAINZ_SECRET` |  |  |
| `nationbuilder` | Nationbuilder | oauth2 |  | `auth.social.nationbuilder` | `SOCIAL_AUTH_NATIONBUILDER_SECRET` | `slug` |  |
| `naver` | Naver | oauth2 |  | `auth.social.naver` | `SOCIAL_AUTH_NAVER_SECRET` |  |  |
| `objects` | Objects | openid_connect | yes | `auth.social.objects` | `SOCIAL_AUTH_OBJECTS_SECRET` |  |  |
| `odnoklassniki-app` | Odnoklassniki App | other |  | `auth.social.odnoklassniki-app` | none | `public_name` | no redirect sign-in: cannot be enabled |
| `odnoklassniki-oauth2` | Odnoklassniki | oauth2 |  | `auth.social.odnoklassniki-oauth2` | `SOCIAL_AUTH_ODNOKLASSNIKI_OAUTH2_SECRET` | `public_name` |  |
| `oidc` | oidc | openid_connect | yes | `auth.social.oidc` | `SOCIAL_AUTH_OIDC_SECRET` | `oidc_endpoint` (required) |  |
| `okta-oauth2` | Okta | oauth2 |  | `auth.social.okta-oauth2` | `SOCIAL_AUTH_OKTA_OAUTH2_SECRET` | `api_url` |  |
| `okta-openidconnect` | Okta (OpenID Connect) | openid_connect | yes | `auth.social.okta-openidconnect` | `SOCIAL_AUTH_OKTA_OPENIDCONNECT_SECRET` | `api_url` |  |
| `openid` | openid | openid |  | `auth.social.openid` | none |  |  |
| `openinfra` | Openinfra | openid |  | `auth.social.openinfra` | none |  |  |
| `openshift` | Openshift | oauth2 |  | `auth.social.openshift` | `SOCIAL_AUTH_OPENSHIFT_SECRET` | `url` |  |
| `openstack` | Openstack | openid |  | `auth.social.openstack` | none |  |  |
| `openstreetmap-oauth2` | Openstreetmap | oauth2 | yes | `auth.social.openstreetmap-oauth2` | `SOCIAL_AUTH_OPENSTREETMAP_OAUTH2_SECRET` |  |  |
| `opensuse` | Opensuse | openid |  | `auth.social.opensuse` | none |  |  |
| `orbi` | Orbi | oauth2 |  | `auth.social.orbi` | `SOCIAL_AUTH_ORBI_SECRET` |  |  |
| `orcid` | Orcid | oauth2 |  | `auth.social.orcid` | `SOCIAL_AUTH_ORCID_SECRET` |  |  |
| `orcid-sandbox` | Orcid Sandbox | oauth2 |  | `auth.social.orcid-sandbox` | `SOCIAL_AUTH_ORCID_SANDBOX_SECRET` |  |  |
| `osso` | Osso | oauth2 |  | `auth.social.osso` | `SOCIAL_AUTH_OSSO_SECRET` |  |  |
| `patreon` | Patreon | oauth2 |  | `auth.social.patreon` | `SOCIAL_AUTH_PATREON_SECRET` |  |  |
| `paypal-oauth2` | Paypal | oauth2 |  | `auth.social.paypal-oauth2` | `SOCIAL_AUTH_PAYPAL_OAUTH2_SECRET` |  |  |
| `paypal-oauth2-sandbox` | Paypal Sandbox | oauth2 |  | `auth.social.paypal-oauth2-sandbox` | `SOCIAL_AUTH_PAYPAL_OAUTH2_SANDBOX_SECRET` |  |  |
| `phabricator` | Phabricator | oauth2 |  | `auth.social.phabricator` | `SOCIAL_AUTH_PHABRICATOR_SECRET` | `api_url` |  |
| `ping` | Ping | openid_connect | yes | `auth.social.ping` | `SOCIAL_AUTH_PING_SECRET` | `oidc_endpoint` (required) |  |
| `pinterest` | Pinterest | oauth2 |  | `auth.social.pinterest` | `SOCIAL_AUTH_PINTEREST_SECRET` |  |  |
| `podio` | Podio | oauth2 |  | `auth.social.podio` | `SOCIAL_AUTH_PODIO_SECRET` |  |  |
| `punch` | Punch | openid_connect | yes | `auth.social.punch` | `SOCIAL_AUTH_PUNCH_SECRET` |  |  |
| `pushbullet` | Pushbullet | oauth2 |  | `auth.social.pushbullet` | `SOCIAL_AUTH_PUSHBULLET_SECRET` |  |  |
| `qiita` | Qiita | oauth2 |  | `auth.social.qiita` | `SOCIAL_AUTH_QIITA_SECRET` | `identified_by_permanent_id`, `id_key` |  |
| `qq` | Qq | oauth2 |  | `auth.social.qq` | `SOCIAL_AUTH_QQ_SECRET` |  |  |
| `quizlet` | Quizlet | oauth2 |  | `auth.social.quizlet` | `SOCIAL_AUTH_QUIZLET_SECRET` |  |  |
| `reddit` | Reddit | oauth2 |  | `auth.social.reddit` | `SOCIAL_AUTH_REDDIT_SECRET` |  |  |
| `salesforce-oauth2` | Salesforce | oauth2 |  | `auth.social.salesforce-oauth2` | `SOCIAL_AUTH_SALESFORCE_OAUTH2_SECRET` |  |  |
| `salesforce-oauth2-sandbox` | Salesforce Sandbox | oauth2 |  | `auth.social.salesforce-oauth2-sandbox` | `SOCIAL_AUTH_SALESFORCE_OAUTH2_SANDBOX_SECRET` |  |  |
| `saml` | SAML single sign-on | saml |  | `auth.social.saml` | none | `enabled_idps`, `org_info`, `sp_entity_id`, `sp_private_key` (env), `sp_public_cert`, `support_contact`, `technical_contact` | needs `pip install "social-auth-core[saml]"` |
| `scistarter` | Scistarter | oauth2 |  | `auth.social.scistarter` | `SOCIAL_AUTH_SCISTARTER_SECRET` |  |  |
| `seznam-oauth2` | Seznam | oauth2 |  | `auth.social.seznam-oauth2` | `SOCIAL_AUTH_SEZNAM_OAUTH2_SECRET` | `api_url` |  |
| `shopify` | Shopify | oauth2 |  | `auth.social.shopify` | `SOCIAL_AUTH_SHOPIFY_SECRET` |  | needs `pip install "social-auth-core[shopify]"` |
| `simplelogin` | Simplelogin | oauth2 |  | `auth.social.simplelogin` | `SOCIAL_AUTH_SIMPLELOGIN_SECRET` |  |  |
| `sketchfab` | Sketchfab | oauth2 |  | `auth.social.sketchfab` | `SOCIAL_AUTH_SKETCHFAB_SECRET` |  |  |
| `slack` | Slack | oauth2 |  | `auth.social.slack` | `SOCIAL_AUTH_SLACK_SECRET` | `team` |  |
| `soundcloud` | Soundcloud | oauth2 |  | `auth.social.soundcloud` | `SOCIAL_AUTH_SOUNDCLOUD_SECRET` |  |  |
| `spotify` | Spotify | oauth2 |  | `auth.social.spotify` | `SOCIAL_AUTH_SPOTIFY_SECRET` |  |  |
| `stackoverflow` | Stack Overflow | oauth2 |  | `auth.social.stackoverflow` | `SOCIAL_AUTH_STACKOVERFLOW_SECRET` | `api_key` (env) |  |
| `steam` | Steam | openid |  | `auth.social.steam` | none | `api_key` (env) |  |
| `stocktwits` | Stocktwits | oauth2 |  | `auth.social.stocktwits` | `SOCIAL_AUTH_STOCKTWITS_SECRET` |  |  |
| `strava` | Strava | oauth2 |  | `auth.social.strava` | `SOCIAL_AUTH_STRAVA_SECRET` |  |  |
| `stripe` | Stripe | oauth2 |  | `auth.social.stripe` | `SOCIAL_AUTH_STRIPE_SECRET` |  |  |
| `surveymonkey` | Surveymonkey | oauth2 |  | `auth.social.surveymonkey` | `SOCIAL_AUTH_SURVEYMONKEY_SECRET` |  |  |
| `taobao` | Taobao | oauth2 |  | `auth.social.taobao` | `SOCIAL_AUTH_TAOBAO_SECRET` |  |  |
| `telegram` | Telegram | other |  | `auth.social.telegram` | none | `bot_token` (env) | no redirect sign-in: cannot be enabled |
| `textplus` | Textplus | openid_connect | yes | `auth.social.textplus` | `SOCIAL_AUTH_TEXTPLUS_SECRET` |  |  |
| `tiktok` | TikTok | oauth2 |  | `auth.social.tiktok` | `SOCIAL_AUTH_TIKTOK_SECRET` |  | Kirak backend |
| `trello` | Trello | oauth1 |  | `auth.social.trello` | `SOCIAL_AUTH_TRELLO_SECRET` |  |  |
| `tripit` | Tripit | oauth1 |  | `auth.social.tripit` | `SOCIAL_AUTH_TRIPIT_SECRET` |  |  |
| `tumblr` | Tumblr | oauth1 |  | `auth.social.tumblr` | `SOCIAL_AUTH_TUMBLR_SECRET` |  |  |
| `twilio` | Twilio | other |  | `auth.social.twilio` | none |  | no redirect sign-in: cannot be enabled |
| `twitch` | Twitch | openid_connect | yes | `auth.social.twitch` | `SOCIAL_AUTH_TWITCH_SECRET` |  |  |
| `twitter` | X (Twitter, OAuth 1) | oauth1 |  | `auth.social.twitter` | `SOCIAL_AUTH_TWITTER_SECRET` |  |  |
| `twitter-oauth2` | X (Twitter) | oauth2 | yes | `auth.social.twitter-oauth2` | `SOCIAL_AUTH_TWITTER_OAUTH2_SECRET` |  |  |
| `uber` | Uber | oauth2 |  | `auth.social.uber` | `SOCIAL_AUTH_UBER_SECRET` |  |  |
| `ubuntu` | Ubuntu | openid |  | `auth.social.ubuntu` | none |  |  |
| `uffd` | Uffd | oauth2 |  | `auth.social.uffd` | `SOCIAL_AUTH_UFFD_SECRET` | `base_url` |  |
| `universe` | Universe | oauth2 |  | `auth.social.universe` | `SOCIAL_AUTH_UNIVERSE_SECRET` |  |  |
| `untappd` | Untappd | oauth2 |  | `auth.social.untappd` | `SOCIAL_AUTH_UNTAPPD_SECRET` |  |  |
| `upwork` | Upwork | oauth1 |  | `auth.social.upwork` | `SOCIAL_AUTH_UPWORK_SECRET` |  |  |
| `username` | Username | other |  | `auth.social.username` | none |  |  |
| `vault` | Vault | openid_connect | yes | `auth.social.vault` | `SOCIAL_AUTH_VAULT_SECRET` | `oidc_endpoint` (required) |  |
| `vend` | Vend | oauth2 |  | `auth.social.vend` | `SOCIAL_AUTH_VEND_SECRET` |  |  |
| `vimeo` | Vimeo | oauth1 |  | `auth.social.vimeo` | `SOCIAL_AUTH_VIMEO_SECRET` |  |  |
| `vimeo-oauth2` | Vimeo | oauth2 |  | `auth.social.vimeo-oauth2` | `SOCIAL_AUTH_VIMEO_OAUTH2_SECRET` |  |  |
| `vk-app` | Vk App | oauth2 |  | `auth.social.vk-app` | `SOCIAL_AUTH_VK_APP_SECRET` | `usermode` |  |
| `vk-id` | Vk Id | oauth2 | yes | `auth.social.vk-id` | `SOCIAL_AUTH_VK_ID_SECRET` |  |  |
| `vk-oauth2` | VK | oauth2 |  | `auth.social.vk-oauth2` | `SOCIAL_AUTH_VK_OAUTH2_SECRET` |  |  |
| `vk-openapi` | Vk Openapi | other |  | `auth.social.vk-openapi` | none | `app_id` | no redirect sign-in: cannot be enabled |
| `weblate` | Weblate | openid_connect | yes | `auth.social.weblate` | `SOCIAL_AUTH_WEBLATE_SECRET` |  |  |
| `weibo` | Weibo | oauth2 |  | `auth.social.weibo` | `SOCIAL_AUTH_WEIBO_SECRET` | `domain_as_username` |  |
| `weixin` | WeChat | oauth2 |  | `auth.social.weixin` | `SOCIAL_AUTH_WEIXIN_SECRET` | `domain_as_username` |  |
| `weixinapp` | Weixinapp | oauth2 |  | `auth.social.weixinapp` | `SOCIAL_AUTH_WEIXINAPP_SECRET` | `domain_as_username` |  |
| `wlcg` | Wlcg | oauth2 |  | `auth.social.wlcg` | `SOCIAL_AUTH_WLCG_SECRET` |  |  |
| `xcs` | Xcs | openid_connect | yes | `auth.social.xcs` | `SOCIAL_AUTH_XCS_SECRET` |  |  |
| `xing` | Xing | oauth1 |  | `auth.social.xing` | `SOCIAL_AUTH_XING_SECRET` |  |  |
| `yahoo-oauth2` | Yahoo | oauth2 |  | `auth.social.yahoo-oauth2` | `SOCIAL_AUTH_YAHOO_OAUTH2_SECRET` |  |  |
| `yammer` | Yammer | oauth2 |  | `auth.social.yammer` | `SOCIAL_AUTH_YAMMER_SECRET` |  |  |
| `yammer-staging` | Yammer Staging | oauth2 |  | `auth.social.yammer-staging` | `SOCIAL_AUTH_YAMMER_STAGING_SECRET` |  |  |
| `yandex-oauth2` | Yandex | oauth2 |  | `auth.social.yandex-oauth2` | `SOCIAL_AUTH_YANDEX_OAUTH2_SECRET` |  |  |
| `yandex-openid` | Yandex | openid |  | `auth.social.yandex-openid` | none |  |  |
| `yaru` | Yaru | oauth2 |  | `auth.social.yaru` | `SOCIAL_AUTH_YARU_SECRET` |  |  |
| `zoom-oauth2` | Zoom | oauth2 |  | `auth.social.zoom-oauth2` | `SOCIAL_AUTH_ZOOM_OAUTH2_SECRET` |  |  |
| `zotero` | Zotero | oauth1 |  | `auth.social.zotero` | `SOCIAL_AUTH_ZOTERO_SECRET` |  |  |

<!-- TABLE END: social-providers -->

---

## Verifying Social Provider Setup

Use the Kirak CLI to ensure your credentials and dependencies are properly configured before starting the server:

```bash
# Verify all providers and credentials
kirak env

# Inspect the social provider catalog
kirak catalog --json | jq .data.social_providers
```
