# MFA & One-Time Codes

Kirak provides two distinct mechanisms:

1. **One-time codes (SMS and email)**: a 6-digit code sent by SMS or email, for passwordless sign-in, adding a phone number, verifying an email address, and confirming a sensitive action in your own code.
2. **MFA (TOTP)**: Two-factor authentication using standard authenticator apps (Google Authenticator, Microsoft Authenticator, 1Password, Authy).

MFA needs no extra install: `pyotp` is a base dependency of Kirak.

---

## 1. One-Time Codes

Every code is 6 digits, lasts 10 minutes and works once. It belongs to where it was sent (a phone number or an email address), what it is for (its purpose) and, when it has one, the account it was sent for: a sign-in code cannot add a phone to an account, and one user's code never works for another.

- **Storage:** Redis when `KIRAK_REDIS_URL` is set, otherwise the `auth_codes` table. Only an HMAC of the code is stored, keyed with the app's secret.
- **One live code:** asking again replaces the previous code; the old one stops working.
- **Wrong guesses:** each guess is counted before it is compared. After 5 wrong guesses the code stops working (`401 INVALID_OTP`); ask for a new one.
- **Sending limit:** at most 5 codes an hour to one phone number or email address (`429 OTP_TOO_MANY_CODES`), on top of the route limits below.
- **Sending:** SMS codes go through the notifications module's SMS provider. Email codes go through the email provider, or the email relay (`auth.email_relay_url`), with the `otp_code` template. Without one, the request answers `503 EMAIL_NOT_CONFIGURED`.

### Signing In With a Code

Which channels a user may sign in by is set in `kirak.json`. SMS is on by default; email is off until you add it:

```json
{
  "auth": {
    "code_sign_in": ["sms", "email"]
  }
}
```

A channel not listed answers `403 CODE_SIGN_IN_DISABLED`.

#### Step 1: Request a Code

**POST** `/auth/request-otp`, with a phone number or an email address (not both):

```json
{"phone_number": "+14155552671"}
```

```json
{"email": "alice@example.com"}
```

- **E.164 Format Required:** Phone numbers must follow international format (e.g., `+14155552671`). Punctuation and spaces are automatically sanitized. Email addresses are matched whatever their case.
- **Same answer for everyone:** the answer is the same whether or not an account has the phone number or address.
- **Rate Limit:** 3 requests per phone number or address per hour.

#### Step 2: Verify the Code & Sign In

**POST** `/auth/verify-otp`

```json
{
  "phone_number": "+14155552671",
  "otp": "482913"
}
```

The answer is the same as login's.

- **Automatic User Creation:** If no user has this phone number or address, Kirak creates an account with role `"user"`. It is a sign-up: with `auth.registration` `"closed"` it answers `403 REGISTRATION_CLOSED`, and the `before_register` / `after_register` hooks run with `method` `"phone"` or `"email_code"` (see [Who Can Sign Up](core-auth.md#who-can-sign-up)).
- **Email Verified:** an emailed code proves the address, so the account's email is marked verified.
- **MFA:** a code proves the phone or address, not a second factor. A user with MFA on is still asked for their MFA code.
- **Rate Limit:** 5 verification attempts per phone number or address per hour.

### Attaching a Phone Number to an Existing User
To attach a verified phone number to an account that signed up with email/password:

1. **Request Phone Code:**
   ```bash
   POST /auth/phone/request
   Authorization: Bearer <user_token>
   {"phone_number": "+14155552671"}
   ```
2. **Verify and Link Phone:**
   ```bash
   POST /auth/phone/verify
   Authorization: Bearer <user_token>
   {"phone_number": "+14155552671", "otp": "482913"}
   ```

> **Security Note:** Users cannot directly update `phone_number` via standard CRUD operations (`PUT /users/update`). Phone numbers can only be stored through the SMS verification handshake, ensuring users cannot claim unverified numbers.

### Verifying an Email Address With a Code

Beside the verification link, a signed-in user can verify their address with an emailed code. This suits a mobile app, where a link opens a browser instead of the app.

1. **Request the Code:**
   ```bash
   POST /auth/verify-email/request-code
   Authorization: Bearer <user_token>
   ```
2. **Verify:**
   ```bash
   POST /auth/verify-email/code
   Authorization: Bearer <user_token>
   {"code": "482913"}
   ```

An address that is already verified answers `409 EMAIL_ALREADY_VERIFIED`. The code is tied to the address it was sent to: if the address changes, it stops working. The `before_` / `after_` hooks of `request_email_verification_code` and `verify_email_code` run around each step.

### Codes in Your Own Code

Use codes to confirm a sensitive action, such as deleting a project, with `kirak.auth.issue_code` and `kirak.auth.consume_code`:

```python
LABELS = {"app:delete_project": "delete a project"}

await kirak.auth.issue_code("email", user["email"], "app:delete_project",
                            user_id=user["id"], label=LABELS["app:delete_project"])

# later, in the route that deletes the project
if not await kirak.auth.consume_code("email", user["email"], code, "app:delete_project",
                                     user_id=user["id"]):
    raise KirakException("That code is not right.", code="INVALID_OTP", status_code=401)
```

- **channel:** `"sms"` or `"email"`.
- **purpose:** `"step_up"`, or your own name starting with `app:` (at most 64 characters). A code works only for the purpose it was issued for.
- **label:** what the message says the code approves ("Your code to delete a project is ..."). Take it from a fixed table in your code, never from the request: someone with a stolen session must not be able to word the message.
- `issue_code` raises when the code cannot be sent (`OTP_TOO_MANY_CODES`, `EMAIL_NOT_CONFIGURED`, the provider's error); `consume_code` returns `True` once for the right code.

---

## 2. MFA (TOTP Authenticator Apps)

MFA provides second-factor security on top of email/password, social, or OTP logins. Once enabled, every sign-in requires a valid 6-digit TOTP code.

### The 2-Step Login with MFA

When a user with MFA logs in, Kirak responds with `403 MFA_REQUIRED` instead of JWT tokens. The client must prompt the user for their 6-digit authenticator code and complete the challenge:

```mermaid
sequenceDiagram
    autonumber
    participant Client as Client Application
    participant User as End User
    participant Auth as Kirak Auth Server
    participant AuthApp as Authenticator App (TOTP)

    Client->>Auth: POST /auth/login {email, password}
    Auth->>Auth: Verify credentials (Valid!)
    Auth->>Auth: Check MFA status (MFA is Enabled)
    Auth-->>Client: 403 Forbidden {error: "MFA_REQUIRED", details: {mfa_token: "..."}}
    Client->>User: Prompt for 6-digit TOTP code
    User->>AuthApp: Open App (Google Authenticator / 1Password)
    AuthApp-->>User: Reads current 6-digit code
    User->>Client: Enters code (e.g. 482913)
    Client->>Auth: POST /auth/mfa/challenge {mfa_token, code}
    Auth->>Auth: Verify mfa_token & TOTP code (Valid & not reused)
    Auth-->>Client: 200 OK {accessToken, refreshToken, user}
    Note over Client,Auth: User successfully authenticated
```

#### Step 1: Initial Login Trigger
```bash
POST /auth/login
{"email": "alice@example.com", "password": "Secret!Pass123"}
```

Response:
```json
{
  "statusCode": 403,
  "status": "error",
  "error": "MFA_REQUIRED",
  "message": "MFA verification required to complete login",
  "data": null,
  "details": {
    "mfa_token": "eyJ1Ijo0Miwi...Ii0.3f9a..."
  }
}
```

#### Step 2: Submit Challenge Code
The `mfa_token` is valid for 5 minutes. Submit it with the code:

```bash
POST /auth/mfa/challenge
Content-Type: application/json

{
  "mfa_token": "eyJ1Ijo0Miwi...Ii0.3f9a...",
  "code": "482913"
}
```

Response returns full session credentials (`accessToken`, `refreshToken`, `user`).

> **Shortcut for API Clients:** Clients that already know the TOTP code can pass `mfa_code` directly in the initial `/auth/login` request body to complete authentication in a single HTTP round-trip.

---

## 3. Setting Up MFA

Users can register up to **5 authenticators** (e.g., primary phone, backup tablet).

### Step 1: Initiate Setup
**POST** `/auth/setup-mfa` *(Requires Bearer token)*

```http
POST /auth/setup-mfa
Authorization: Bearer <access token>
Content-Type: application/json

{"name": "Personal iPhone"}
```

Response:
```json
{
  "statusCode": 200,
  "status": "success",
  "message": "Scan the QR code with your authenticator app, then verify its first code to activate it.",
  "data": {
    "method_id": 3,
    "provisioning_uri": "otpauth://totp/My%20API:alice%40example.com?secret=JBSWY3DPEHPK3PXP&issuer=My%20API",
    "backup_codes": ["A1B2C3D4E5", "F6G7H8J9K0", "..."]
  }
}
```

- **QR Code Generation:** Render a QR code on the frontend using `provisioning_uri`.
- **Backup Codes:** 10 single-use emergency backup codes are provided **only once**. Instruct the user to save them securely.

### Step 2: Activate Authenticator
The newly added authenticator does not take effect until confirmed with a valid code:

**POST** `/auth/verify-mfa` *(Requires Bearer token)*

```json
{
  "method_id": 3,
  "code": "482913",
  "action": "activate"
}
```

---

## 4. Managing Authenticators & Backup Codes

### List Authenticators
```bash
GET /auth/mfa/methods
Authorization: Bearer <user_token>
```
Returns all registered devices and the count of remaining backup codes.

### Remove an Authenticator
```bash
DELETE /auth/mfa/methods/{method_id}
Authorization: Bearer <user_token>
Content-Type: application/json

{"code": "482913"}
```
Removing the last authenticator automatically disables MFA for the account.

### Regenerate Backup Codes
```bash
POST /auth/mfa/backup-codes
Authorization: Bearer <user_token>
Content-Type: application/json

{"code": "482913"}
```
Generates 10 new backup codes and invalidates all previous ones.

### Disable MFA Completely
```bash
POST /auth/disable-mfa
Authorization: Bearer <user_token>
Content-Type: application/json

{"code": "482913"}
```

---

## 5. Security & Storage

- **Encrypted at Rest:** TOTP secrets in `auth_mfa` are encrypted using **AES-256-GCM** with the keys defined in `KIRAK_AUTH_ENCRYPTION_KEYS`.
- **Replay Protection:** Kirak stores the timestamp step of the last accepted code to prevent replay attacks within the 30-second window.
- **Lockout Protection:** Every code is counted per user, whatever the IP, before it is checked. After 5 codes without a correct one in 15 minutes, MFA is locked for that user: the next code answers `401 MFA_LOCKED` without being checked, and a correct code sent while locked is not used up. A correct code clears the count. If the counter (the database, or Redis when `KIRAK_REDIS_URL` is set) cannot be used, the code is refused with `503 AUTH_UNAVAILABLE`.
