# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from kirak.core.utils.serializer import ModelSerializer
from kirak.core.error_response import create_error_response, create_success_response
from kirak.core.exceptions import PermissionDenied, KirakException


def test_success_envelope_shape_no_token():
    r = ModelSerializer.format_api_response(data=[{"id": 1}], status=200, message="ok")
    assert r == {
        "statusCode": 200, "status": "success", "message": "ok",
        "data": [{"id": 1}], "pagination": None,
    }
    assert "token" not in r


def test_error_envelope_shape_no_token():
    r = ModelSerializer.format_error_response("bad", status=400, error="VALIDATION_ERROR")
    assert r == {
        "statusCode": 400, "status": "error", "error": "VALIDATION_ERROR",
        "message": "bad", "data": None,
    }
    assert "token" not in r


def test_create_error_response_from_kirak_exception():
    r = create_error_response(PermissionDenied("no", resource="posts"))
    assert r["statusCode"] == 403
    assert r["status"] == "error"
    assert r["error"] == "PERMISSION_DENIED"
    assert r["message"] == "no"
    assert r["details"] == {"resource": "posts"}
    assert "token" not in r


def test_create_error_response_omits_empty_details():
    r = create_error_response(KirakException("boom", code="X", status_code=500))
    assert "details" not in r
    assert r["error"] == "X"


def test_create_success_response_no_token():
    r = create_success_response({"a": 1}, message="done", status_code=200)
    assert r == {"statusCode": 200, "status": "success", "message": "done", "data": {"a": 1}}
    assert "token" not in r


def test_error_helpers_agree_on_shape():
    a = set(ModelSerializer.format_error_response("m", status=403, error="PERMISSION_DENIED"))
    b = set(create_error_response(PermissionDenied("m")))
    assert a == b
