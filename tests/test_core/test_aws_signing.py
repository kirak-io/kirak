# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Signing and hosts of kirak.core.aws against AWS's published examples.
Parity with botocore itself is test_aws_parity.py."""
from datetime import datetime, timezone

import pytest

from kirak.core import aws

SUITE_KEYS = aws.Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
SUITE_TIME = datetime(2015, 8, 30, 12, 36, tzinfo=timezone.utc)
S3_DOC_KEYS = aws.Credentials("AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
S3_DOC_TIME = datetime(2013, 5, 24, tzinfo=timezone.utc)


def _signature(headers):
    return headers["Authorization"].rsplit("Signature=", 1)[1]


class TestSigV4TestSuite:
    """Cases of AWS's SigV4 test suite (aws-sig-v4-test-suite): host example.amazonaws.com,
    service "service", region us-east-1."""

    @pytest.mark.parametrize("method,url,headers,body,signature", [
        ("GET", "https://example.amazonaws.com/", {}, b"",
         "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"),          # get-vanilla
        ("GET", "https://example.amazonaws.com/example1/example2/../..", {}, b"",
         "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"),          # get-relative-relative
        ("GET", "https://example.amazonaws.com/?Param2=value2&Param1=value1", {}, b"",
         "b97d918cfa904a5beff61c982a1b6f458b799221646efd99d3219ec94cdf2500"),          # get-vanilla-query-order-key-case
        ("POST", "https://example.amazonaws.com/", {"Content-Type": "application/x-www-form-urlencoded"},
         b"Param1=value1", "ff11897932ad3f4e8b18135d722051e5ac45fc38421b1da7b9d196a0fe09473a"),  # post-x-www-form-urlencoded
    ])
    def test_case(self, method, url, headers, body, signature):
        signed = aws.sign(method, url, headers, body, credentials=SUITE_KEYS, region="us-east-1",
                          service="service", now=SUITE_TIME)
        assert _signature(signed) == signature
        assert signed["X-Amz-Date"] == "20150830T123600Z"
        assert "X-Amz-Content-SHA256" not in signed  # only S3 sends it


class TestS3DocumentationExamples:
    """The worked examples of "Signature Calculations for the Authorization Header" and "Query
    String Authentication" in the S3 API reference."""

    def test_get_object(self):
        signed = aws.sign("GET", "https://examplebucket.s3.amazonaws.com/test.txt", {"Range": "bytes=0-9"}, b"",
                          credentials=S3_DOC_KEYS, region="us-east-1", service="s3", s3=True, now=S3_DOC_TIME)
        assert "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date," in signed["Authorization"]
        assert _signature(signed) == "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
        assert signed["X-Amz-Content-SHA256"] == aws.EMPTY_SHA256

    def test_put_object(self):
        signed = aws.sign("PUT", "https://examplebucket.s3.amazonaws.com/test%24file.text",
                          {"Date": "Fri, 24 May 2013 00:00:00 GMT", "x-amz-storage-class": "REDUCED_REDUNDANCY"},
                          b"Welcome to Amazon S3.", credentials=S3_DOC_KEYS, region="us-east-1", service="s3",
                          s3=True, now=S3_DOC_TIME)
        assert _signature(signed) == "98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd"

    @pytest.mark.parametrize("query,signature", [
        ("lifecycle", "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"),
        ("max-keys=2&prefix=J", "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"),
    ])
    def test_bucket_requests(self, query, signature):
        signed = aws.sign("GET", f"https://examplebucket.s3.amazonaws.com/?{query}", {}, b"",
                          credentials=S3_DOC_KEYS, region="us-east-1", service="s3", s3=True, now=S3_DOC_TIME)
        assert _signature(signed) == signature

    def test_presigned_url(self):
        url = aws.presign_s3("https://examplebucket.s3.amazonaws.com/test.txt", credentials=S3_DOC_KEYS,
                             region="us-east-1", expires=86400, now=S3_DOC_TIME)
        assert url == (
            "https://examplebucket.s3.amazonaws.com/test.txt?X-Amz-Algorithm=AWS4-HMAC-SHA256"
            "&X-Amz-Credential=AKIAIOSFODNN7EXAMPLE%2F20130524%2Fus-east-1%2Fs3%2Faws4_request"
            "&X-Amz-Date=20130524T000000Z&X-Amz-Expires=86400&X-Amz-SignedHeaders=host"
            "&X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404")


class TestSigning:
    def test_session_token_is_signed(self):
        keys = aws.Credentials("AKID", "secret", "token/with+chars=")
        signed = aws.sign("POST", "https://email.eu-west-2.amazonaws.com/", {"Content-Type": "x"}, b"a=b",
                          credentials=keys, region="eu-west-2", service="ses", now=SUITE_TIME)
        assert signed["X-Amz-Security-Token"] == "token/with+chars="
        assert "SignedHeaders=content-type;host;x-amz-date;x-amz-security-token," in signed["Authorization"]

    def test_unsigned_headers(self):
        signed = aws.sign("PUT", "https://b.s3.amazonaws.com/k", {"User-Agent": "x", "Expect": "100-continue",
                                                                  "Transfer-Encoding": "chunked"}, b"",
                          credentials=SUITE_KEYS, region="us-east-1", service="s3", s3=True, now=SUITE_TIME)
        assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date," in signed["Authorization"]

    def test_host_keeps_a_non_default_port(self):
        signed = aws.sign("GET", "http://127.0.0.1:9000/b", {}, b"", credentials=SUITE_KEYS, region="us-east-1",
                          service="s3", s3=True, now=SUITE_TIME)
        reference = aws.sign("GET", "http://127.0.0.1:9000/b", {"host": "127.0.0.1:9000"}, b"",
                             credentials=SUITE_KEYS, region="us-east-1", service="s3", s3=True, now=SUITE_TIME)
        assert signed["Authorization"] == reference["Authorization"]

    def test_repr_hides_the_secrets(self):
        text = repr(aws.Credentials("AKID", "very-secret", "very-token"))
        assert "very-secret" not in text and "very-token" not in text


class TestAwsChunked:
    def test_hello(self):
        assert aws.aws_chunked(b"hello") == b"5\r\nhello\r\n0\r\nx-amz-checksum-crc32:NhCmhg==\r\n\r\n"

    def test_empty(self):
        assert aws.aws_chunked(b"") == b"0\r\nx-amz-checksum-crc32:AAAAAA==\r\n\r\n"

    def test_one_mebibyte_chunks(self):
        data = b"x" * (aws.AWS_CHUNK_SIZE + 3)
        body = aws.aws_chunked(data)
        assert body.startswith(b"100000\r\n" + b"x" * aws.AWS_CHUNK_SIZE + b"\r\n3\r\nxxx\r\n0\r\n")
        assert body.endswith(f"x-amz-checksum-crc32:{aws.crc32_base64(data)}\r\n\r\n".encode())


class TestHosts:
    """Spot cases of Appendix A; the full matrix is compared with botocore in test_aws_parity.py."""

    @pytest.mark.parametrize("bucket,region,config,url,signing", [
        ("kirak-bucket", "us-east-1", aws.EndpointConfig(), "https://kirak-bucket.s3.amazonaws.com", "us-east-1"),
        ("kirak-bucket", "eu-west-2", aws.EndpointConfig(), "https://kirak-bucket.s3.eu-west-2.amazonaws.com", "eu-west-2"),
        ("my.dotted.bucket", "eu-west-2", aws.EndpointConfig(), "https://s3.eu-west-2.amazonaws.com/my.dotted.bucket", "eu-west-2"),
        ("kirak-bucket", "cn-north-1", aws.EndpointConfig(), "https://kirak-bucket.s3.cn-north-1.amazonaws.com.cn", "cn-north-1"),
        ("kirak-bucket", "us-gov-west-1", aws.EndpointConfig(), "https://kirak-bucket.s3.us-gov-west-1.amazonaws.com", "us-gov-west-1"),
        ("kirak-bucket", "us-east-1", aws.EndpointConfig(us_east_1_regional=True),
         "https://kirak-bucket.s3.us-east-1.amazonaws.com", "us-east-1"),
        ("kirak-bucket", "eu-west-2", aws.EndpointConfig(use_fips=True), "https://kirak-bucket.s3-fips.eu-west-2.amazonaws.com", "eu-west-2"),
        ("kirak-bucket", "eu-west-2", aws.EndpointConfig(use_dualstack=True), "https://kirak-bucket.s3.dualstack.eu-west-2.amazonaws.com", "eu-west-2"),
        ("kirak-bucket", "eu-west-2", aws.EndpointConfig(use_accelerate=True), "https://kirak-bucket.s3-accelerate.amazonaws.com", "eu-west-2"),
        ("kirak-bucket", "eu-west-2", aws.EndpointConfig(addressing_style="path"), "https://s3.eu-west-2.amazonaws.com/kirak-bucket", "eu-west-2"),
        ("kirak-bucket", "auto", aws.EndpointConfig(endpoint_url="https://acct.r2.cloudflarestorage.com"),
         "https://acct.r2.cloudflarestorage.com/kirak-bucket", "auto"),
        ("kirak-bucket", "us-east-1", aws.EndpointConfig(endpoint_url="https://s3.wasabisys.com", addressing_style="virtual"),
         "https://kirak-bucket.s3.wasabisys.com", "us-east-1"),
        ("kirak-bucket", "us-east-1", aws.EndpointConfig(endpoint_url="http://127.0.0.1:9000"), "http://127.0.0.1:9000/kirak-bucket", "us-east-1"),
        ("kirak-bucket", "us-east-1", aws.EndpointConfig(endpoint_url="https://s3.example.com", use_fips=True),
         "https://s3.example.com/kirak-bucket", "us-east-1"),
        ("arn:aws:s3:us-east-1:123456789012:accesspoint/myap", "us-east-1", aws.EndpointConfig(),
         "https://myap-123456789012.s3-accesspoint.us-east-1.amazonaws.com", "us-east-1"),
        ("arn:aws:s3:eu-west-2:123456789012:accesspoint/myap", "us-east-1", aws.EndpointConfig(),
         "https://myap-123456789012.s3-accesspoint.eu-west-2.amazonaws.com", "eu-west-2"),
    ])
    def test_s3(self, bucket, region, config, url, signing):
        assert aws.s3_endpoint(bucket, region, config) == aws.Endpoint(url, signing)

    @pytest.mark.parametrize("region,url", [
        ("us-east-1", "https://kirak-bucket.s3.amazonaws.com"),
        ("eu-west-2", "https://kirak-bucket.s3.amazonaws.com"),
    ])
    def test_presigned_urls_use_the_global_host(self, region, url):
        assert aws.s3_endpoint("kirak-bucket", region, presign=True).url == url

    def test_presign_with_fips_uses_us_east_1(self):
        endpoint = aws.s3_endpoint("kirak-bucket", "eu-west-2", aws.EndpointConfig(use_fips=True), presign=True)
        assert endpoint.url == "https://kirak-bucket.s3-fips.us-east-1.amazonaws.com"

    def test_object_url(self):
        endpoint = aws.s3_endpoint("kirak-bucket", "eu-west-2", aws.EndpointConfig(addressing_style="path"))
        assert aws.join_url(endpoint.url, "/" + aws.encode_key("dir/a b+c%d~e.txt")) == \
            "https://s3.eu-west-2.amazonaws.com/kirak-bucket/dir/a%20b%2Bc%25d~e.txt"
        assert aws.join_url("https://b.s3.amazonaws.com", "") == "https://b.s3.amazonaws.com/"

    @pytest.mark.parametrize("bucket,region,config,url,signing_name", [
        # Kirak signs S3 as "s3v4": a directory bucket is signed as plain S3 (no session), as today
        ("mybucket--use1-az4--x-s3", "us-east-1", aws.EndpointConfig(),
         "https://mybucket--use1-az4--x-s3.s3express-use1-az4.us-east-1.amazonaws.com", "s3"),
        ("mybucket--use1-az4--x-s3", "us-east-1", aws.EndpointConfig(s3_disable_express_session_auth=True),
         "https://mybucket--use1-az4--x-s3.s3express-use1-az4.us-east-1.amazonaws.com", "s3express"),
        ("arn:aws:s3-outposts:us-west-2:123456789012:outpost/op-01234567890123456/accesspoint/reports", "us-west-2",
         aws.EndpointConfig(), "https://reports-123456789012.op-01234567890123456.s3-outposts.us-west-2.amazonaws.com",
         "s3-outposts"),
        ("arn:aws:s3-object-lambda:us-east-1:123456789012:accesspoint/mybanner", "us-east-1", aws.EndpointConfig(),
         "https://mybanner-123456789012.s3-object-lambda.us-east-1.amazonaws.com", "s3-object-lambda"),
        ("arn:aws:s3::123456789012:accesspoint/mfzwi23gnjvgw.mrap", "us-east-1", aws.EndpointConfig(),
         "https://mfzwi23gnjvgw.mrap.accesspoint.s3-global.amazonaws.com", "s3"),
    ])
    def test_other_bucket_forms(self, bucket, region, config, url, signing_name):
        assert aws.s3_endpoint(bucket, region, config) == aws.Endpoint(url, region, signing_name)

    @pytest.mark.parametrize("service,region,config,url", [
        ("ses", "eu-west-2", aws.EndpointConfig(), "https://email.eu-west-2.amazonaws.com"),
        ("ses", "eu-west-2", aws.EndpointConfig(use_fips=True), "https://email-fips.eu-west-2.amazonaws.com"),
        ("ses", "eu-west-2", aws.EndpointConfig(use_dualstack=True), "https://email.eu-west-2.api.aws"),
        ("sns", "cn-north-1", aws.EndpointConfig(), "https://sns.cn-north-1.amazonaws.com.cn"),
        ("sns", "us-gov-west-1", aws.EndpointConfig(use_fips=True), "https://sns.us-gov-west-1.amazonaws.com"),
        ("s3vectors", "us-east-1", aws.EndpointConfig(), "https://s3vectors.us-east-1.api.aws"),
        ("s3vectors", "us-east-1", aws.EndpointConfig(use_fips=True), "https://s3vectors-fips.us-east-1.api.aws"),
        ("sns", "eu-west-2", aws.EndpointConfig(endpoint_url="http://localhost:4566"), "http://localhost:4566"),
    ])
    def test_services(self, service, region, config, url):
        assert aws.service_endpoint(service, region, config) == aws.Endpoint(url, region, service)

    @pytest.mark.parametrize("region", ["eu west 1", "-eu-west-1", "1234", "a" * 64])
    def test_region_names(self, region):
        with pytest.raises(aws.InvalidRegionError, match=f"Provided region_name '{region}' doesn't match a supported format."):
            aws.check_region(region)

    def test_region_name_accepted(self):
        aws.check_region("eu-west-1")
        aws.check_region("auto")
