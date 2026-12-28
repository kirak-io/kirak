# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The storage provider's requests, byte for byte against the boto3 calls it used to make:
upload, delete, a two-page listing, the check's calls and a presigned
URL, with frozen time and fixed keys. Only User-Agent and the random invocation id may differ.

botocore's side is frozen in tests/aws_fixtures/storage.json.gz (tests/aws_frozen.py says how to
record it again); replaying it needs no botocore.
"""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from kirak.core import aws
from kirak.storage.services.s3 import AwsS3Provider
from tests.aws_fake import mock_client, s3_listing
from tests.aws_frozen import Frozen

BOTOCORE = Frozen("storage")

FROZEN = datetime(2026, 12, 4, 10, 0, 0)
ACCESS, SECRET = "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
BUCKET = "kirak-bucket"
IGNORED = {"user-agent", "amz-sdk-invocation-id"}
# Added by the HTTP library below the signer, never signed: httpx's, and http.client's
# "Accept-Encoding: identity" under botocore (the client sends identity too, checked below).
TRANSPORT = {"accept", "accept-encoding", "connection", "content-length", "host",
             # Content-Length instead of chunked transfer, no 100-continue; neither is signed.
             "expect", "transfer-encoding"}
PAGES = [s3_listing([("a/1 x.jpg", 1)], truncated=True, token="tok/1+"), s3_listing([("a/2.jpg", 2)])]
CASES = {
    "aws": {"aws_region": "eu-west-2"},
    "aws-us-east-1": {"aws_region": "us-east-1"},
    "http-endpoint": {"aws_region": "us-east-1", "endpoint_url": "http://minio.local:9000"},
    "https-endpoint": {"aws_region": "auto", "endpoint_url": "https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com"},
    "acl": {"aws_region": "eu-west-2", "acl": "public-read"},
}


class _Raw:
    def __init__(self, body):
        self.body = body

    def stream(self, **_):
        yield self.body


def _request(method, url, headers, body):
    headers = {k.lower(): (v.decode() if isinstance(v, bytes) else v) for k, v in headers.items()}
    return method, url, {k: v for k, v in headers.items() if k not in IGNORED}, body


def _botocore(config, steps):
    """botocore's side, as recorded (tests/aws_frozen.py)."""
    return BOTOCORE.value(lambda: _botocore_live(config, steps))


def _botocore_live(config, steps):
    import boto3
    from botocore.awsrequest import AWSResponse
    from botocore.config import Config
    sent = []
    answers = []

    def before_send(request, **_):
        body = request.body or b""
        if hasattr(body, "read"):
            body = body.read()
        sent.append(_request(request.method, request.url, dict(request.headers), bytes(body)))
        status, headers, text = answers.pop(0) if answers else (200, {}, "")
        return AWSResponse(request.url, status, headers, _Raw(text.encode()))

    with patch("botocore.auth.get_current_datetime", lambda *a, **k: FROZEN), \
            patch("botocore.signers.get_current_datetime", lambda *a, **k: FROZEN):
        client = boto3.client("s3", region_name=config["aws_region"], endpoint_url=config.get("endpoint_url"),
                              aws_access_key_id=ACCESS, aws_secret_access_key=SECRET,
                              config=Config(signature_version="s3v4"))
        client.meta.events.register("before-send", before_send)
        acl = {"ACL": config["acl"]} if config.get("acl") else {}
        client.put_object(Bucket=BUCKET, Key="dir/a b+c.png", Body=b"hello world", ContentType="image/png", **acl)
        client.delete_object(Bucket=BUCKET, Key="dir/a b+c.png")
        answers.extend((200, {}, page) for page in PAGES)
        for _ in client.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix="a/"):
            pass
        answers.append((200, {}, s3_listing([])))
        client.list_objects_v2(Bucket=BUCKET, MaxKeys=1)
        client.put_object(Bucket=BUCKET, Key=".kirak-check-x", Body=b"kirak check")
        client.delete_object(Bucket=BUCKET, Key=".kirak-check-x")
        presigned = client.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": "dir/a b+c.png"},
                                                  ExpiresIn=900)
    return sent, presigned


async def _ours(config):
    provider = AwsS3Provider({"name": "main", "aws_bucket": BUCKET, "access_key": ACCESS, "secret_key": SECRET,
                              "visibility": "public", "public_url": "https://cdn.example", **config})
    mock = mock_client(provider._client)
    with patch.object(aws, "_now", lambda: FROZEN.replace(tzinfo=timezone.utc)):
        await provider.upload(b"hello world", "dir/a b+c.png", "image/png")
        await provider.delete("dir/a b+c.png")
        mock.answers.extend((200, {}, page) for page in PAGES)
        await provider.list_files("a/")
        mock.answers.append((200, {}, s3_listing([])))
        await provider._list_page([("max-keys", 1)])
        await provider._put(".kirak-check-x", b"kirak check")
        await provider._delete(".kirak-check-x")
        presigned = await provider._presigned_get("dir/a b+c.png", 900)
    sent = [_request(r.method, str(r.url), dict(r.headers), r.content) for r in mock.requests]
    return sent, presigned


@pytest.mark.parametrize("name", sorted(CASES))
async def test_requests_match_botocore(name, aws_env):
    config = CASES[name]
    theirs_sent, theirs_url = _botocore(config, None)
    ours_sent, ours_url = await _ours(config)
    assert len(ours_sent) == len(theirs_sent)
    for ours, theirs in zip(ours_sent, theirs_sent, strict=True):
        assert ours[2].get("accept-encoding") == "identity"
        if "transfer-encoding" in theirs[2]:
            assert ours[2].get("content-length") == str(len(ours[3]))
        else:
            assert ours[2].get("content-length") == theirs[2].get("content-length"), (ours[0], ours[1])
        ours = (ours[0], ours[1], {k: v for k, v in ours[2].items() if k not in TRANSPORT}, ours[3])
        theirs = (theirs[0], theirs[1], {k: v for k, v in theirs[2].items() if k not in TRANSPORT}, theirs[3])
        differ = {k: (ours[2].get(k), theirs[2].get(k)) for k in set(ours[2]) | set(theirs[2])
                  if ours[2].get(k) != theirs[2].get(k)}
        assert not differ, (ours[0], ours[1])
        assert ours == theirs
    assert ours_url == theirs_url
