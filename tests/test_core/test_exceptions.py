from kirak.core.exceptions import AuthenticationError


def test_authentication_error_default_code():
    exc = AuthenticationError("nope")
    assert exc.status_code == 401
    assert exc.code == "AUTHENTICATION_ERROR"
    assert exc.message == "nope"


def test_authentication_error_custom_code():
    exc = AuthenticationError("bad key", code="INVALID_API_KEY")
    assert exc.status_code == 401
    assert exc.code == "INVALID_API_KEY"
