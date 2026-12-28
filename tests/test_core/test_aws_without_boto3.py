# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Guard: every AWS provider works with boto3 and botocore
unimportable. Each case runs in a fresh interpreter, so no module the test session already loaded
can hide an import. A case listed in STILL_ON_BOTO3 is expected to fail (xfail, strict)."""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BLOCKED = ("boto3", "botocore", "s3transfer")

PRELUDE = textwrap.dedent(f"""
    import asyncio, os, sys

    class _Block:
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in {BLOCKED!r}:
                raise ImportError(f"{{name}} is blocked by the AWS guard test")
            return None

    sys.meta_path.insert(0, _Block())
    for name in [n for n in os.environ if n.startswith("AWS_")]:
        del os.environ[name]
    os.environ.update({{"AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
                        "AWS_EC2_METADATA_DISABLED": "true", "NO_PROXY": "127.0.0.1,localhost"}})
    from tests import aws_fake as f
    fake = f.FakeAws().start()
    KEYS = {{"access_key": f.ACCESS_KEY, "secret_key": f.SECRET_KEY}}
""")

CASES = {
    "storage": """
        from kirak.storage.services.s3 import AwsS3Provider
        from kirak.storage.services.b2 import B2Provider
        os.environ["AWS_ENDPOINT_URL_S3"] = fake.url
        s3 = AwsS3Provider({"name": "main", "aws_bucket": "assets", "aws_region": "eu-west-1", **KEYS})
        fake.reply(200)
        url = asyncio.run(s3.upload(b"hello", "a.txt", "text/plain"))
        assert f.verify_presigned_url(url)["ok"], url
        fake.reply(200, f.s3_list([("a.txt", 5, "2026-12-04T10:00:00.000Z")]))
        assert asyncio.run(s3.list_files(""))[0]["path"] == "a.txt"
        fake.reply(200, f.s3_list([]))
        assert asyncio.run(s3.check()).passed
        b2 = B2Provider({"name": "b", "aws_bucket": "assets", "aws_region": "us-west-004", "endpoint_url": fake.url, **KEYS})
        fake.reply(204)
        assert asyncio.run(b2.delete("a.txt")) is True
        assert all(r.signature_ok for r in fake.received)
    """,
    "ses": """
        from kirak.notifications.services.aws_ses import AwsSesProvider
        os.environ["AWS_ENDPOINT_URL_SES"] = fake.url
        ses = AwsSesProvider({"aws_region": "eu-west-2", **KEYS})
        fake.reply(200, f.ses_send_ok("id-1"))
        assert asyncio.run(ses.send("t@example.com", "f@example.com", "s", "<p>h</p>", "t"))["id"] == "id-1"
        fake.reply(200, f.ses_quota(50000.0))
        assert asyncio.run(ses.check()).passed
        assert all(r.signature_ok for r in fake.received)
    """,
    "sns": """
        from kirak.notifications.services.aws_sns import AwsSnsProvider
        os.environ["AWS_ENDPOINT_URL_SNS"] = fake.url
        sns = AwsSnsProvider({"aws_region": "eu-west-2", **KEYS})
        fake.reply(200, f.sns_publish_ok("id-1"))
        assert asyncio.run(sns.send("+15555550100", "hi"))["id"] == "id-1"
        fake.reply(200, f.sns_sandbox(False))
        assert asyncio.run(sns.check()).passed
        assert all(r.signature_ok for r in fake.received)
    """,
    "s3_vectors": """
        from kirak.vector.providers.s3_vectors import S3VectorsStoreProvider
        os.environ["AWS_ENDPOINT_URL_S3VECTORS"] = fake.url
        store = S3VectorsStoreProvider({"name": "main", "bucket": "kirak-vectors", "region": "us-east-1",
                                        "access_key_id": f.ACCESS_KEY, "secret_access_key": f.SECRET_KEY})
        fake.reply(200, {"distanceMetric": "cosine", "vectors": [{"key": "a", "distance": 0.25}]})
        assert asyncio.run(store.query("docs-idx", [1.0, 2.0]))[0]["score"] == 0.75
        fake.reply(200, {"vectorBucket": {}})
        assert asyncio.run(store.check()).passed
        assert all(r.signature_ok for r in fake.received)
    """,
}


def _run(body: str) -> subprocess.CompletedProcess:
    script = PRELUDE + textwrap.dedent(body) + "\nfake.stop()\nprint('GUARD-OK')\n"
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    return subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=120)


def test_the_blocker_blocks():
    """The guard means something only if boto3 really cannot be imported in it."""
    proc = _run("import boto3\n")
    assert proc.returncode != 0
    assert "boto3 is blocked by the AWS guard test" in proc.stderr


# Cases whose module still needs boto3: none.
STILL_ON_BOTO3: set = set()


@pytest.mark.parametrize("case", [pytest.param(c, marks=pytest.mark.xfail(strict=True, reason="still on boto3"))
                                  if c in STILL_ON_BOTO3 else c for c in sorted(CASES)])
def test_provider_works_without_boto3(case):
    proc = _run(CASES[case])
    assert proc.returncode == 0 and "GUARD-OK" in proc.stdout, proc.stderr[-2000:]
