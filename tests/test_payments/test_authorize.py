"""authorize(): who may act for a user_id, per the payments authorization rules."""
from types import SimpleNamespace

import pytest

from kirak.core.exceptions import AuthenticationError, PermissionDenied
from kirak.core.manifest import PaymentsManifest
from kirak.payments.operations._authorize import (
    authorize,
    authorize_checkout,
    is_limited_caller,
    is_privileged,
)
from kirak.payments.payments import Payments


def _payments(require_auth=True):
    return SimpleNamespace(require_auth=require_auth)


GUEST = {"role": "guest", "token": None, "status_code": 200}


class TestAuthorize:
    def test_require_auth_off_does_not_admit_a_guest(self):
        """require_auth: false only lets guests check out; owner and admin
        operations still need an identity."""
        with pytest.raises(AuthenticationError):
            authorize(_payments(False), GUEST, "42")

    def test_require_auth_off_does_not_let_a_user_act_for_someone_else(self):
        with pytest.raises(PermissionDenied):
            authorize(_payments(False), {"role": "user", "user_id": "42"}, "99")

    def test_require_auth_off_does_not_admit_a_guest_to_admin_operations(self):
        with pytest.raises(AuthenticationError):
            authorize(_payments(False), GUEST, None)


class TestAuthorizeCheckout:
    def test_require_auth_off_admits_a_guest(self):
        authorize_checkout(_payments(False), GUEST, "42")

    def test_require_auth_on_refuses_a_guest(self):
        with pytest.raises(AuthenticationError):
            authorize_checkout(_payments(), GUEST, "42")

    def test_require_auth_on_applies_the_owner_rule(self):
        with pytest.raises(PermissionDenied):
            authorize_checkout(_payments(), {"role": "user", "user_id": "42"}, "99")

    @pytest.mark.parametrize("role", ["admin", "system"])
    def test_privileged_roles_may_act_for_anyone(self, role):
        authorize(_payments(), {"role": role, "user_id": "1"}, "42")

    def test_a_user_may_act_for_themselves_whatever_the_id_type(self):
        authorize(_payments(), {"role": "user", "user_id": 42}, "42")

    def test_a_user_may_not_act_for_someone_else(self):
        with pytest.raises(PermissionDenied) as ei:
            authorize(_payments(), {"role": "user", "user_id": "42"}, "99")
        assert ei.value.status_code == 403

    def test_a_guest_is_unauthenticated(self):
        with pytest.raises(AuthenticationError) as ei:
            authorize(_payments(), GUEST, "42")
        assert ei.value.status_code == 401

    def test_no_identity_at_all_is_the_same_as_guest(self):
        with pytest.raises(AuthenticationError):
            authorize(_payments(), None, "42")

    def test_in_process_code_with_no_identity_is_also_refused(self):
        """O1 resolved as Option B: no special exception for "no request context" --
        script/hook code must set a user context (typically system) before calling a
        Payments operation directly, matching Auth and CRUD. authorize() has no way to
        tell an HTTP guest from an in-process call with nothing set -- both come in as
        the same current_user, so both are refused identically."""
        with pytest.raises(AuthenticationError):
            authorize(_payments(), GUEST, "42")

    def test_in_process_code_with_a_system_context_is_trusted(self):
        authorize(_payments(), {"role": "system", "user_id": None}, "42")

    def test_a_none_target_is_admin_only(self):
        with pytest.raises(PermissionDenied):
            authorize(_payments(), {"role": "user", "user_id": "42"}, None)
        authorize(_payments(), {"role": "admin", "user_id": "1"}, None)


class TestHelpers:
    def test_is_privileged(self):
        assert is_privileged({"role": "admin"}) is True
        assert is_privileged({"role": "system"}) is True
        assert is_privileged({"role": "superadmin"}) is False  # removed from the admin roles
        assert is_privileged({"role": "user"}) is False
        assert is_privileged(None) is False

    def test_is_limited_caller(self):
        assert is_limited_caller(_payments(), {"role": "user"}) is True
        assert is_limited_caller(_payments(), {"role": "admin"}) is False
        assert is_limited_caller(_payments(), GUEST) is False
        assert is_limited_caller(_payments(False), {"role": "user"}) is False


class TestRequireAuthProperty:
    def test_defaults_to_true_without_a_manifest(self):
        assert Payments().require_auth is True

    def test_reads_the_manifest(self):
        manifest = PaymentsManifest(require_auth=False)
        instance = SimpleNamespace(manifest=SimpleNamespace(payments=manifest))
        assert Payments(kirak_instance=instance).require_auth is False
