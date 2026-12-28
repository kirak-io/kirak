# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Parity of kirak.core.aws_credentials with botocore 1.44.18: each case
sets up an environment, ~/.aws files and a local server standing in for STS, SSO, the container
endpoint and IMDS, then asks botocore's resolver and ours for keys. Same keys from the same source,
the same requests to the server, or the same error.

botocore's side is frozen in tests/aws_fixtures/credentials.json.gz (tests/aws_frozen.py says how
to record it again); replaying it needs no botocore. Run-specific text (the temporary home, the
local server's port, the Python path) is replaced by placeholders on both sides.
"""
import asyncio
import hashlib
import json
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from kirak.core import aws_credentials as creds
from tests.aws_frozen import RECORD, Frozen

BOTOCORE = Frozen("credentials")

REGION = "eu-west-2"
LATER = (datetime.now(timezone.utc) + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
EARLIER = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
STS_NS = 'xmlns="https://sts.amazonaws.com/doc/2011-06-15/"'


def _sts_answer(action: str, n: int) -> bytes:
    return (f"<{action}Response {STS_NS}><{action}Result><Credentials><AccessKeyId>ASIASTS{n}</AccessKeyId>"
            f"<SecretAccessKey>sts-secret-{n}</SecretAccessKey><SessionToken>sts-token-{n}</SessionToken>"
            f"<Expiration>{LATER}</Expiration></Credentials><AssumedRoleUser><Arn>arn:aws:sts::123456789012:"
            f"assumed-role/r/s</Arn><AssumedRoleId>AROA:s</AssumedRoleId></AssumedRoleUser></{action}Result>"
            f"</{action}Response>").encode()


class Server:
    """STS, SSO, a container endpoint and IMDS on one local port."""

    def __init__(self):
        self.seen = []
        self.container_status = 200
        self.imds_token_status = 200
        self.sts_count = 0
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _reply(self, status, body=b"", ctype="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_PUT(self):  # noqa: N802
                server.seen.append(("PUT", self.path, None))
                if server.imds_token_status == 200:
                    self._reply(200, b"imds-token", "text/plain")
                else:
                    self._reply(server.imds_token_status)

            def do_GET(self):  # noqa: N802
                path = urlsplit(self.path).path
                token = self.headers.get("x-aws-ec2-metadata-token") or self.headers.get("Authorization") \
                    or self.headers.get("x-amz-sso_bearer_token")
                server.seen.append(("GET", self.path, token))
                if path == "/latest/meta-data/iam/security-credentials/":
                    self._reply(200, b"my-role", "text/plain")
                elif path == "/latest/meta-data/iam/security-credentials/my-role":
                    self._reply(200, json.dumps({"Code": "Success", "AccessKeyId": "ASIAIMDS", "SecretAccessKey":
                                                 "imds-secret", "Token": "imds-token", "Expiration": LATER}).encode())
                elif path == "/container":
                    if server.container_status != 200:
                        self._reply(server.container_status, b"broken")
                    else:
                        self._reply(200, json.dumps({"AccessKeyId": "ASIACONT", "SecretAccessKey": "cont-secret",
                                                     "Token": "cont-token", "Expiration": LATER}).encode())
                elif path == "/federation/credentials":
                    expires = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp() * 1000)
                    self._reply(200, json.dumps({"roleCredentials": {
                        "accessKeyId": "ASIASSO", "secretAccessKey": "sso-secret", "sessionToken": "sso-token",
                        "expiration": expires}}).encode())
                else:
                    self._reply(404)

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
                form = {k: v[0] for k, v in parse_qs(body).items()}
                action = form.get("Action", "?")
                signed = "Authorization" in self.headers
                server.seen.append(("POST", action, form.get("RoleArn"), signed))
                server.sts_count += 1
                self._reply(200, _sts_answer(action, server.sts_count), "text/xml")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def setup(aws_env, tmp_path, monkeypatch):
    server = Server()
    sso_cache = tmp_path / ".aws" / "sso" / "cache"
    if RECORD:
        import botocore.credentials
        import botocore.tokens

        monkeypatch.setattr(botocore.credentials.SSOProvider, "_SSO_TOKEN_CACHE_DIR", str(sso_cache))
        monkeypatch.setattr(botocore.tokens.SSOTokenProvider, "_SSO_TOKEN_CACHE_DIR", str(sso_cache))
    monkeypatch.setattr("time.sleep", lambda _: None)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(creds, "_sleep", no_sleep)
    monkeypatch.setenv("AWS_ENDPOINT_URL_STS", server.url)
    monkeypatch.setenv("AWS_ENDPOINT_URL_SSO", server.url)

    class Ctx:
        env = monkeypatch
        home = tmp_path
        url = server.url
        srv = server

        @staticmethod
        def config(text):
            path = tmp_path / "config"
            path.write_text(text)
            monkeypatch.setenv("AWS_CONFIG_FILE", str(path))

        @staticmethod
        def credentials(text):
            path = tmp_path / "credentials"
            path.write_text(text)
            monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(path))

        @staticmethod
        def file(name, text):
            path = tmp_path / name
            path.write_text(text)
            return str(path)

        @staticmethod
        def sso_token(name, expires, **extra):
            sso_cache.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha1(name.encode()).hexdigest()  # noqa: S324
            (sso_cache / f"{key}.json").write_text(json.dumps({"accessToken": "sso-access", "expiresAt": expires,
                                                               **extra}))

        @staticmethod
        def process(payload, code=0):
            script = tmp_path / "proc.py"
            script.write_text(f"import sys\nsys.stdout.write({payload!r})\nsys.stderr.write('bad things')\n"
                              f"sys.exit({code})\n")
            return f"{sys.executable} {script}"

    yield Ctx
    server.close()


def _botocore():
    import boto3

    try:
        client = boto3.client("s3", region_name=REGION)
        found = client._request_signer._credentials
        if found is None:
            return None
        frozen = found.get_frozen_credentials()
        return found.method, frozen.access_key, frozen.secret_key, frozen.token
    except Exception as e:  # noqa: BLE001 - compared by class name and text
        return type(e).__name__, str(e)


def _ours():
    async def run():
        creds.client_settings("s3", REGION)
        keys = await creds.default_credentials(REGION)
        if keys is None:
            return None
        frozen = await keys()
        return keys.method, frozen.access_key, frozen.secret_key, frozen.token

    try:
        return asyncio.run(run())
    except Exception as e:  # noqa: BLE001 - compared by class name and text
        return type(e).__name__, str(e)


def _placeholders(value, ctx):
    """value with the run's temporary home, server URL and Python path as placeholders."""
    if isinstance(value, str):
        for real, mark in ((ctx.url, "<SERVER>"), (str(ctx.home), "<HOME>"), (sys.executable, "<PYTHON>")):
            value = value.replace(real, mark)
        # The frozen botocore side was recorded on POSIX; a path under the home uses \ on Windows.
        return re.sub(r"<HOME>[^\s'\"]*", lambda m: m.group(0).replace("\\", "/"), value)
    if isinstance(value, (list, tuple)):
        return type(value)(_placeholders(v, ctx) for v in value)
    return value


def compare(ctx):
    def theirs_run():
        found = _botocore()
        return _placeholders(found, ctx), _placeholders(list(ctx.srv.seen), ctx)

    theirs, seen_theirs = BOTOCORE.value(theirs_run)
    ctx.srv.seen.clear()
    ctx.srv.sts_count = 0
    creds.reset()
    ours = _placeholders(_ours(), ctx)
    assert ours == theirs
    assert _placeholders(ctx.srv.seen, ctx) == seen_theirs
    return theirs


# --------------------------------------------------------------------------------------------
# Cases
# --------------------------------------------------------------------------------------------

def case_nothing(ctx):
    pass


def case_env(ctx):
    ctx.env.setenv("AWS_ACCESS_KEY_ID", "AKENV")
    ctx.env.setenv("AWS_SECRET_ACCESS_KEY", "env-secret")


def case_env_token_expiring(ctx):
    case_env(ctx)
    ctx.env.setenv("AWS_SESSION_TOKEN", "env-token")
    ctx.env.setenv("AWS_CREDENTIAL_EXPIRATION", LATER)


def case_env_security_token_wins(ctx):
    case_env(ctx)
    ctx.env.setenv("AWS_SESSION_TOKEN", "session")
    ctx.env.setenv("AWS_SECURITY_TOKEN", "security")


def case_env_partial(ctx):
    ctx.env.setenv("AWS_ACCESS_KEY_ID", "AKENV")


def case_env_over_files(ctx):
    case_env(ctx)
    ctx.credentials("[default]\naws_access_key_id = AKFILE\naws_secret_access_key = file\n")


def case_default_profile(ctx):
    ctx.credentials("[default]\naws_access_key_id = AKFILE\naws_secret_access_key = file\naws_session_token = t\n")


def case_credentials_over_config(ctx):
    ctx.credentials("[default]\naws_access_key_id = AKCRED\naws_secret_access_key = cred\n")
    ctx.config("[default]\naws_access_key_id = AKCONF\naws_secret_access_key = conf\n")


def case_config_only(ctx):
    ctx.config("[profile dev]\naws_access_key_id = AKCONF\naws_secret_access_key = conf\n")
    ctx.env.setenv("AWS_PROFILE", "dev")


def case_profile_in_credentials(ctx):
    ctx.credentials("[dev]\naws_access_key_id = AKDEV\naws_secret_access_key = dev\n")
    ctx.env.setenv("AWS_PROFILE", "dev")


def case_default_profile_variable_wins(ctx):
    ctx.credentials("[a]\naws_access_key_id = AKA\naws_secret_access_key = a\n"
                    "[b]\naws_access_key_id = AKB\naws_secret_access_key = b\n")
    ctx.env.setenv("AWS_PROFILE", "a")
    ctx.env.setenv("AWS_DEFAULT_PROFILE", "b")


def case_profile_not_found(ctx):
    ctx.env.setenv("AWS_PROFILE", "missing")


def case_partial_file(ctx):
    ctx.credentials("[default]\naws_access_key_id = AKFILE\n")


def case_config_parse_error(ctx):
    ctx.config("not an ini file\n")


def case_process(ctx):
    cmd = ctx.process(json.dumps({"Version": 1, "AccessKeyId": "AKPROC", "SecretAccessKey": "proc"}))
    ctx.config(f"[default]\ncredential_process = {cmd}\n")


def case_process_expiring(ctx):
    cmd = ctx.process(json.dumps({"Version": 1, "AccessKeyId": "AKPROC", "SecretAccessKey": "proc",
                                  "SessionToken": "t", "Expiration": LATER}))
    ctx.config(f"[default]\ncredential_process = {cmd}\n")


def case_process_bad_json(ctx):
    ctx.config(f"[default]\ncredential_process = {ctx.process('not json')}\n")


def case_process_exit(ctx):
    ctx.config(f"[default]\ncredential_process = {ctx.process('', 3)}\n")


def case_process_version(ctx):
    cmd = ctx.process(json.dumps({"Version": 2, "AccessKeyId": "A", "SecretAccessKey": "B"}))
    ctx.config(f"[default]\ncredential_process = {cmd}\n")


def case_process_missing_key(ctx):
    ctx.config(f"[default]\ncredential_process = {ctx.process(json.dumps({'Version': 1, 'AccessKeyId': 'A'}))}\n")


def case_assume_role(ctx):
    ctx.config("[profile base]\naws_access_key_id = AKBASE\naws_secret_access_key = base\n"
               "[profile role]\nrole_arn = arn:aws:iam::123456789012:role/r\nsource_profile = base\n"
               "role_session_name = kirak\n")
    ctx.env.setenv("AWS_PROFILE", "role")


def case_assume_role_two_hops(ctx):
    ctx.config("[profile base]\naws_access_key_id = AKBASE\naws_secret_access_key = base\n"
               "[profile mid]\nrole_arn = arn:aws:iam::123456789012:role/mid\nsource_profile = base\n"
               "role_session_name = one\n"
               "[profile role]\nrole_arn = arn:aws:iam::123456789012:role/r\nsource_profile = mid\n"
               "role_session_name = two\n")
    ctx.env.setenv("AWS_PROFILE", "role")


def case_assume_role_from_environment(ctx):
    case_env(ctx)
    ctx.config("[default]\nrole_arn = arn:aws:iam::123456789012:role/r\ncredential_source = Environment\n"
               "role_session_name = kirak\n")


def case_assume_role_both_sources(ctx):
    ctx.config("[default]\nrole_arn = arn:aws:iam::1:role/r\ncredential_source = Environment\n"
               "source_profile = x\n")


def case_assume_role_no_source(ctx):
    ctx.config("[default]\nrole_arn = arn:aws:iam::1:role/r\n")


def case_assume_role_missing_source(ctx):
    ctx.config("[default]\nrole_arn = arn:aws:iam::1:role/r\nsource_profile = nope\n")


def case_assume_role_loop(ctx):
    ctx.config("[profile a]\nrole_arn = arn:aws:iam::1:role/a\nsource_profile = b\n"
               "[profile b]\nrole_arn = arn:aws:iam::1:role/b\nsource_profile = a\n")
    ctx.env.setenv("AWS_PROFILE", "a")


def case_assume_role_bad_credential_source(ctx):
    ctx.config("[default]\nrole_arn = arn:aws:iam::1:role/r\ncredential_source = Nowhere\n")


def case_web_identity_env(ctx):
    ctx.env.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", ctx.file("token", "jwt-token"))
    ctx.env.setenv("AWS_ROLE_ARN", "arn:aws:iam::123456789012:role/web")
    ctx.env.setenv("AWS_ROLE_SESSION_NAME", "pod")


def case_web_identity_profile(ctx):
    ctx.config(f"[default]\nweb_identity_token_file = {ctx.file('token', 'jwt')}\n"
               "role_arn = arn:aws:iam::123456789012:role/web\nrole_session_name = s\n")


def case_web_identity_short_token(ctx):
    ctx.env.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", ctx.file("token", "jwt"))
    ctx.env.setenv("AWS_ROLE_ARN", "arn:aws:iam::123456789012:role/web")
    ctx.env.setenv("AWS_ROLE_SESSION_NAME", "p")


def case_assume_role_short_external_id(ctx):
    case_assume_role(ctx)
    ctx.config("[profile base]\naws_access_key_id = AKBASE\naws_secret_access_key = base\n"
               "[profile role]\nrole_arn = arn:aws:iam::123456789012:role/r\nsource_profile = base\n"
               "role_session_name = kirak\nexternal_id = x\nduration_seconds = 60\n")


def case_web_identity_no_role(ctx):
    ctx.env.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", ctx.file("token", "jwt-token"))


def case_sso_legacy(ctx):
    ctx.config("[default]\nsso_start_url = https://start.example/\nsso_region = us-east-1\n"
               "sso_account_id = 123456789012\nsso_role_name = Admin\n")
    ctx.sso_token("https://start.example/", LATER)


def case_sso_legacy_expired(ctx):
    case_sso_legacy(ctx)
    ctx.sso_token("https://start.example/", EARLIER)


def case_sso_session(ctx):
    ctx.config("[default]\nsso_session = corp\nsso_account_id = 123456789012\nsso_role_name = Admin\n"
               "[sso-session corp]\nsso_start_url = https://start.example/\nsso_region = us-east-1\n")
    ctx.sso_token("corp", LATER)


def case_sso_no_token(ctx):
    ctx.config("[default]\nsso_start_url = https://start.example/\nsso_region = us-east-1\n"
               "sso_account_id = 123456789012\nsso_role_name = Admin\n")


def case_sso_missing_config(ctx):
    ctx.config("[default]\nsso_account_id = 123456789012\nsso_role_name = Admin\n")


def case_sso_missing_session(ctx):
    ctx.config("[default]\nsso_session = nope\nsso_account_id = 1\nsso_role_name = Admin\n")


def case_login_session(ctx):
    ctx.config("[default]\nlogin_session = arn:aws:iam::1:user/me\n")


def case_ec2_credentials_file(ctx):
    ctx.env.setenv("AWS_CREDENTIAL_FILE", ctx.file("ec2creds", "AWSAccessKeyId=AKEC2\nAWSSecretKey=ec2\n"))


def case_ec2_credentials_file_missing(ctx):
    ctx.env.setenv("AWS_CREDENTIAL_FILE", str(ctx.home / "nope"))


def case_boto_config(ctx):
    ctx.env.setenv("BOTO_CONFIG", ctx.file("boto.cfg", "[Credentials]\naws_access_key_id = AKBOTO\n"
                                                       "aws_secret_access_key = boto\n"))


def case_container_full_uri(ctx):
    ctx.env.setenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", ctx.url + "/container")
    ctx.env.setenv("AWS_CONTAINER_AUTHORIZATION_TOKEN", "pod-token")


def case_container_token_file(ctx):
    ctx.env.setenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", ctx.url + "/container")
    ctx.env.setenv("AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE", ctx.file("eks-token", "file-token"))


def case_container_bad_host(ctx):
    ctx.env.setenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", "http://example.com/creds")


def case_container_failing(ctx):
    case_container_full_uri(ctx)
    ctx.srv.container_status = 500


def case_imds_v2(ctx):
    ctx.env.delenv("AWS_EC2_METADATA_DISABLED")
    ctx.env.setenv("AWS_EC2_METADATA_SERVICE_ENDPOINT", ctx.url)


def case_imds_v1_fallback(ctx):
    case_imds_v2(ctx)
    ctx.srv.imds_token_status = 404


def case_imds_v1_disabled(ctx):
    case_imds_v1_fallback(ctx)
    ctx.env.setenv("AWS_EC2_METADATA_V1_DISABLED", "true")


def case_imds_bad_request(ctx):
    case_imds_v2(ctx)
    ctx.srv.imds_token_status = 400


def case_imds_bad_mode(ctx):
    ctx.env.setenv("AWS_EC2_METADATA_SERVICE_ENDPOINT_MODE", "ipv5")


def case_container_before_imds(ctx):
    case_imds_v2(ctx)
    case_container_full_uri(ctx)


CASES = {name[5:]: fn for name, fn in sorted(globals().items()) if name.startswith("case_")}


@pytest.mark.parametrize("name", sorted(CASES))
def test_chain(name, setup):
    CASES[name](setup)
    compare(setup)


@pytest.mark.parametrize("command", [
    'C:\\tools\\aws-creds.exe --profile dev', '"C:\\Program Files\\x\\get.exe" a "b c"', 'a\\\\"b c" d',
    'a\\"b c', 'x "" y', 'one\ttwo', 'trailing\\', '"unclosed', ''])
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_credential_process_split(command, platform):
    def outcome(fn):
        try:
            return fn(command, platform)
        except ValueError as e:
            return ("ValueError", str(e))

    def theirs():
        from botocore.compat import compat_shell_split

        return outcome(compat_shell_split)

    assert outcome(creds.shell_split) == BOTOCORE.value(theirs)


def test_refresh_windows(monkeypatch):
    """Advisory (15 min): a failed refresh keeps the old keys. Mandatory (10 min): it raises."""
    now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(creds, "_now", lambda: now)
    calls = []

    async def failing():
        calls.append(1)
        raise RuntimeError("sts down")

    def keys(minutes_left):
        expiry = (now + timedelta(minutes=minutes_left)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return creds.Keys("x", {"access_key": "A", "secret_key": "S", "token": "T", "expiry_time": expiry}, failing)

    assert asyncio.run(keys(60)()).access_key == "A" and not calls
    assert asyncio.run(keys(12)()).access_key == "A" and len(calls) == 1
    with pytest.raises(RuntimeError, match="sts down"):
        asyncio.run(keys(5)())


def test_no_keys_found_is_not_kept(setup, monkeypatch):
    """botocore's session keeps only keys it found (session.get_credentials), so a client made after
    keys appear finds them; a client keeps what it had at first."""
    case_nothing(setup)
    first = creds.credential_source(REGION)
    assert asyncio.run(first()) is None
    case_env(setup)
    assert asyncio.run(creds.credential_source(REGION)()).access_key is not None
    assert asyncio.run(first()) is None


def test_workers_use_only_the_environment(setup, monkeypatch):
    """On Workers the chain runs its environment source only."""
    case_default_profile(setup)
    monkeypatch.setattr(creds.kirak_http, "ON_WORKERS", True)
    assert [type(s).__name__ for s in creds.Resolver(creds.config(), REGION).sources()] == ["EnvSource"]
    assert asyncio.run(creds.default_credentials(REGION)) is None
    case_env(setup)
    creds.reset()
    assert asyncio.run(creds.default_credentials(REGION)).method == "env"
