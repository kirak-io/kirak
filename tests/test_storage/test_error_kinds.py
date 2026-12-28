# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Each storage backend says whose fault a failed call is: unavailable (502) when it is down or
refuses Kirak's credentials or settings, rejected (400) when it refused the request, unexpected
(500) for anything else."""
import pytest


class TestS3:
    def _provider(self):
        from kirak.storage.services.b2 import B2Provider

        return B2Provider({"name": "media", "aws_bucket": "assets", "aws_region": "us-west-004",
                           "access_key": "AKIDEXAMPLE", "secret_key": "secret"})

    @pytest.mark.parametrize("code, kind", [("InvalidAccessKeyId", "unavailable"), ("SlowDown", "unavailable"),
                                            ("NoSuchBucket", "unavailable"), ("NoSuchKey", "rejected"),
                                            ("EntityTooLarge", "rejected")])
    def test_client_error(self, code, kind):
        from kirak.core.aws import ClientError

        assert self._provider().error_kind(ClientError({"Error": {"Code": code}}, "PutObject")) == kind

    def test_connection_failure_is_unavailable(self):
        from kirak.core.aws import EndpointConnectionError

        assert self._provider().error_kind(EndpointConnectionError(endpoint_url="https://s3.example")) == "unavailable"

    def test_anything_else_is_unexpected(self):
        assert self._provider().error_kind(RuntimeError("bug")) == "unexpected"


class TestGcs:
    @pytest.fixture(autouse=True)
    def _gcs(self):
        pytest.importorskip("google.cloud.storage")

    @pytest.mark.parametrize("error, kind", [("Forbidden", "unavailable"), ("ServiceUnavailable", "unavailable"),
                                             ("NotFound", "rejected"), ("BadRequest", "rejected")])
    def test_api_error_follows_its_status(self, error, kind):
        from google.api_core import exceptions as api

        from kirak.storage.services.gcs import GcsProvider

        assert GcsProvider.error_kind(None, getattr(api, error)("x")) == kind

    def test_refused_credentials_are_unavailable(self):
        from google.auth.exceptions import RefreshError

        from kirak.storage.services.gcs import GcsProvider

        assert GcsProvider.error_kind(None, RefreshError("no token")) == "unavailable"


class TestAzure:
    @pytest.fixture(autouse=True)
    def _azure(self):
        pytest.importorskip("azure.storage.blob")

    @pytest.mark.parametrize("status, kind", [(403, "unavailable"), (503, "unavailable"), (404, "rejected"),
                                              (413, "rejected")])
    def test_http_error_follows_its_status(self, status, kind):
        from azure.core.exceptions import HttpResponseError

        from kirak.storage.services.azure import AzureBlobProvider

        error = HttpResponseError("x")
        error.status_code = status
        assert AzureBlobProvider.error_kind(None, error) == kind

    def test_error_code_is_azures_own_code_not_the_enum(self):
        """Regression: provider_code read StorageErrorCode.AUTHORIZATION_FAILURE."""
        from azure.core.exceptions import HttpResponseError
        from azure.storage.blob import StorageErrorCode

        from kirak.storage.services.azure import AzureBlobProvider

        error = HttpResponseError("x")
        error.error_code = StorageErrorCode.AUTHORIZATION_FAILURE
        assert AzureBlobProvider.error_code(None, error) == "AuthorizationFailure"

    def test_unreachable_is_unavailable(self):
        from azure.core.exceptions import ServiceRequestError

        from kirak.storage.services.azure import AzureBlobProvider

        assert AzureBlobProvider.error_kind(None, ServiceRequestError("no route")) == "unavailable"
