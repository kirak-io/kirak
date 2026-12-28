# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for the local customer / saved-method store."""
import json
from pathlib import Path

import pytest

from kirak.core.context import get_user_context, set_user_context
from kirak.payments.utils import method_store

MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "payments" / "payments_models.json").read_text(encoding="utf-8-sig"))


class TestModels:
    def test_both_models_are_declared(self):
        assert MODELS["payment_customers"]["table"] == "payments_customers"
        assert MODELS["payment_methods"]["table"] == "payments_methods"

    def test_keys_are_unique(self):
        assert MODELS["payment_customers"]["schema"]["customer_key"]["unique"] is True
        assert MODELS["payment_methods"]["schema"]["method_key"]["unique"] is True

    def test_off_session_idempotency_scope_is_unique(self):
        field = MODELS["transactions"]["schema"]["idempotency_scope"]
        assert field["unique"] is True
        assert field["required"] is False

    def test_a_user_may_fetch_only_their_own_methods(self):
        fetch = MODELS["payment_methods"]["access"]["fetch"]
        assert {"role": "*", "condition": "user_id = {user_id}"} in fetch  # any signed-in role
        assert all(rule["role"] in ("admin", "system") for rule in MODELS["payment_customers"]["access"]["fetch"])


class TestCustomers:
    async def test_save_then_find(self, fake_crud):
        await method_store.save_customer(fake_crud, "stripe", 42, "cus_1", "a@b.c")
        row = await method_store.find_customer(fake_crud, "stripe", 42)
        assert row["gateway_customer_id"] == "cus_1"
        assert row["customer_key"] == "stripe:42"

    async def test_customers_are_per_instance(self, fake_crud):
        await method_store.save_customer(fake_crud, "stripe", 42, "cus_1")
        assert await method_store.find_customer(fake_crud, "stripe_eu", 42) is None

    async def test_second_save_merges_meta_instead_of_duplicating(self, fake_crud):
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", meta={"contact": "1"})
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", meta={"consent": {"text_version": "v1"}})
        assert len(fake_crud.rows("payment_customers")) == 1
        assert fake_crud.rows("payment_customers")[0]["meta"] == {"contact": "1", "consent": {"text_version": "v1"}}

    async def test_find_by_gateway_id(self, fake_crud):
        await method_store.save_customer(fake_crud, "stripe", 42, "cus_1")
        row = await method_store.find_customer_by_gateway_id(fake_crud, "stripe", "cus_1")
        assert row["user_id"] == 42

    async def test_second_save_updates_a_changed_gateway_customer_id(self, fake_crud):
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1")
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_2")
        row = await method_store.find_customer(fake_crud, "razorpay", 42)
        assert row["gateway_customer_id"] == "cust_2"
        assert len(fake_crud.rows("payment_customers")) == 1
        assert await method_store.find_customer_by_gateway_id(fake_crud, "razorpay", "cust_2") is not None

    async def test_per_gateway_customer_keeps_a_row_per_customer_id(self, fake_crud):
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", meta={"a": 1}, per_gateway_customer=True)
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_2", per_gateway_customer=True)
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", meta={"b": 2}, per_gateway_customer=True)
        rows = fake_crud.rows("payment_customers")
        assert [(r["customer_key"], r["gateway_customer_id"]) for r in rows] == [
            ("razorpay:42:cust_1", "cust_1"), ("razorpay:42:cust_2", "cust_2"),
        ]
        assert rows[0]["meta"] == {"a": 1, "b": 2}
        found = await method_store.find_customer(fake_crud, "razorpay", 42, gateway_customer_id="cust_2")
        assert found["id"] == rows[1]["id"]

    async def test_second_save_with_no_gateway_customer_id_keeps_the_old_one(self, fake_crud):
        await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1")
        await method_store.save_customer(fake_crud, "razorpay", 42, "", meta={"contact": "1"})
        row = await method_store.find_customer(fake_crud, "razorpay", 42)
        assert row["gateway_customer_id"] == "cust_1"


class TestSaveMethod:
    async def test_first_method_is_default(self, fake_crud):
        row, created = await method_store.save_method(fake_crud, "stripe", 42, "pm_1", brand="visa", last4="4242")
        assert created is True
        assert row["is_default"] is True
        assert row["status"] == method_store.METHOD_ACTIVE

    async def test_second_method_is_not_default(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        row, _ = await method_store.save_method(fake_crud, "stripe", 42, "pm_2")
        assert row["is_default"] is False

    async def test_repeat_save_refreshes_display_and_is_not_created(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1", last4="4242", exp_year=2027)
        row, created = await method_store.save_method(fake_crud, "stripe", 42, "pm_1", last4="4242", exp_year=2030)
        assert created is False
        assert len(fake_crud.rows("payment_methods")) == 1
        assert fake_crud.rows("payment_methods")[0]["exp_year"] == 2030

    async def test_saving_a_revoked_method_again_reactivates_it(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        await method_store.revoke_method(fake_crud, "stripe", "pm_1")
        row, created = await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        assert created is True
        assert row["status"] == method_store.METHOD_ACTIVE

    async def test_reactivation_stores_the_new_consent_and_customer(self, fake_crud):
        await method_store.save_method(
            fake_crud, "stripe", 42, "pm_1", consent={"text_version": "v1"}
        )
        await method_store.revoke_method(fake_crud, "stripe", "pm_1")
        row, created = await method_store.save_method(
            fake_crud, "stripe", 42, "pm_1", gateway_customer_id="cus_2",
            consent={"text_version": "v2"},
        )
        assert created is True
        assert row["consent"] == {"text_version": "v2"}
        assert row["gateway_customer_id"] == "cus_2"
        stored = fake_crud.rows("payment_methods")[0]
        assert stored["consent"] == {"text_version": "v2"}
        assert stored["gateway_customer_id"] == "cus_2"

    async def test_another_users_revoked_method_is_taken_over(self, fake_crud):
        """A removed card gives nobody charge authority: the new owner takes the row over
        with their own consent and meta instead of being blocked for good."""
        await method_store.save_method(fake_crud, "stripe", 7, "pm_1", last4="1111", consent={"text_version": "v1"})
        await method_store.revoke_method(fake_crud, "stripe", "pm_1")
        row, created = await method_store.save_method(
            fake_crud, "stripe", 42, "pm_1", last4="2222", consent={"text_version": "v2"}, meta={"email": "b@x"},
        )
        [stored] = fake_crud.rows("payment_methods")
        assert created is True
        assert (stored["user_id"], stored["status"], stored["consent"], stored["meta"]) == (
            42, "active", {"text_version": "v2"}, {"email": "b@x"},
        )
        assert row["user_id"] == 42

    @pytest.mark.parametrize("status", ["active", "PENDING"])
    async def test_another_users_live_method_is_never_written(self, fake_crud, status):
        await method_store.save_method(
            fake_crud, "stripe", 7, "pm_1", last4="1111", consent={"text_version": "v1"}, status=status,
        )
        before = dict(fake_crud.rows("payment_methods")[0])
        with pytest.raises(method_store.MethodOwnedByAnotherUser) as exc:
            await method_store.save_method(
                fake_crud, "stripe", 42, "pm_1", last4="2222", consent={"text_version": "v2"}, meta={"email": "b@x"},
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PAYMENT_METHOD_OWNED_BY_ANOTHER_USER"
        assert fake_crud.rows("payment_methods") == [before]

    async def test_the_owner_check_compares_ids_as_strings(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        _, created = await method_store.save_method(fake_crud, "stripe", "42", "pm_1")
        assert created is False

    async def test_runs_as_system_and_restores_the_caller(self, fake_crud):
        seen = []

        class _Recording(type(fake_crud)):
            async def create(self, model, data, **options):
                payload = {"data": data, **options}
                seen.append(get_user_context())
                return await super().create(model, data, **options)

        set_user_context({"role": "user", "user_id": "42"})
        try:
            await method_store.save_method(_Recording(), "stripe", 42, "pm_1")
            after = get_user_context()
        finally:
            set_user_context(None)
        assert seen[0]["role"] == "system"
        assert after == {"role": "user", "user_id": "42"}


class TestPendingMethod:
    async def test_pending_method_is_not_default(self, fake_crud):
        row, created = await method_store.save_method(
            fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING
        )
        assert created is True
        assert row["status"] == method_store.METHOD_PENDING
        assert row["is_default"] is False

    async def test_pending_method_is_not_listed_or_default(self, fake_crud):
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING)
        assert await method_store.default_method(fake_crud, 42) is None
        assert await method_store.list_methods(fake_crud, 42) == []

    async def test_pending_method_does_not_block_a_later_active_default(self, fake_crud):
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING)
        row, _ = await method_store.save_method(fake_crud, "razorpay", 42, "token_2")
        assert row["is_default"] is True

    async def test_repeat_save_of_pending_updates_display_only(self, fake_crud):
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING, last4="1111")
        row, created = await method_store.save_method(
            fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING, last4="2222"
        )
        assert created is False
        assert row["last4"] == "2222"
        assert row["status"] == method_store.METHOD_PENDING
        assert len(fake_crud.rows("payment_methods")) == 1

    async def test_active_save_promotes_a_pending_row(self, fake_crud):
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING)
        row, created = await method_store.save_method(fake_crud, "razorpay", 42, "token_1", last4="4242")
        assert created is True
        assert row["status"] == method_store.METHOD_ACTIVE
        assert row["is_default"] is True
        assert row["last4"] == "4242"
        assert (await method_store.default_method(fake_crud, 42))["gateway_method_id"] == "token_1"
        assert len(fake_crud.rows("payment_methods")) == 1

    async def test_active_save_of_pending_row_keeps_an_existing_default(self, fake_crud):
        await method_store.save_method(fake_crud, "razorpay", 42, "token_existing")
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING)
        row, created = await method_store.save_method(fake_crud, "razorpay", 42, "token_1")
        assert created is True
        assert row["status"] == method_store.METHOD_ACTIVE
        assert row["is_default"] is False

    async def test_activate_method_makes_it_active_and_default(self, fake_crud):
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING)
        row = await method_store.activate_method(fake_crud, "razorpay", "token_1")
        assert row["status"] == method_store.METHOD_ACTIVE
        assert row["is_default"] is True
        assert (await method_store.default_method(fake_crud, 42))["gateway_method_id"] == "token_1"
        assert [r["gateway_method_id"] for r in await method_store.list_methods(fake_crud, 42)] == ["token_1"]

    async def test_activate_method_does_not_override_an_existing_default(self, fake_crud):
        await method_store.save_method(fake_crud, "razorpay", 42, "token_existing")
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING)
        row = await method_store.activate_method(fake_crud, "razorpay", "token_1")
        assert row["is_default"] is False
        assert (await method_store.default_method(fake_crud, 42))["gateway_method_id"] == "token_existing"

    async def test_activate_method_returns_none_when_not_pending(self, fake_crud):
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1")
        assert await method_store.activate_method(fake_crud, "razorpay", "token_1") is None
        assert await method_store.activate_method(fake_crud, "razorpay", "unknown") is None

    async def test_activate_method_is_none_on_repeat_confirmation(self, fake_crud):
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING)
        await method_store.activate_method(fake_crud, "razorpay", "token_1")
        assert await method_store.activate_method(fake_crud, "razorpay", "token_1") is None

    async def test_revoke_pending_method(self, fake_crud):
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING)
        row = await method_store.revoke_method(fake_crud, "razorpay", "token_1")
        assert row["gateway_method_id"] == "token_1"
        assert fake_crud.rows("payment_methods")[0]["status"] == method_store.METHOD_REVOKED
        assert await method_store.revoke_method(fake_crud, "razorpay", "token_1") is None


class TestRevokeAndDefault:
    async def test_revoke_returns_the_row_once(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        first = await method_store.revoke_method(fake_crud, "stripe", "pm_1")
        second = await method_store.revoke_method(fake_crud, "stripe", "pm_1")
        assert first["gateway_method_id"] == "pm_1"
        assert second is None
        assert fake_crud.rows("payment_methods")[0]["status"] == method_store.METHOD_REVOKED
        assert fake_crud.rows("payment_methods")[0]["is_default"] is False

    async def test_revoking_the_default_promotes_the_newest_other_active(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        await method_store.save_method(fake_crud, "stripe", 42, "pm_2")
        await method_store.save_method(fake_crud, "square", 42, "sq_3")
        await method_store.save_method(fake_crud, "stripe", 7, "pm_other_user")
        await method_store.revoke_method(fake_crud, "stripe", "pm_1")
        assert (await method_store.default_method(fake_crud, 42))["gateway_method_id"] == "sq_3"
        assert (await method_store.default_method(fake_crud, 7))["gateway_method_id"] == "pm_other_user"

    async def test_revoking_the_only_default_leaves_none(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        await method_store.save_method(fake_crud, "razorpay", 42, "token_1", status=method_store.METHOD_PENDING)
        await method_store.revoke_method(fake_crud, "stripe", "pm_1")
        assert await method_store.default_method(fake_crud, 42) is None
        assert fake_crud.rows("payment_methods")[1]["is_default"] is False

    async def test_revoking_a_non_default_keeps_the_default(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        await method_store.save_method(fake_crud, "stripe", 42, "pm_2")
        await method_store.save_method(fake_crud, "stripe", 42, "pm_3")
        await method_store.revoke_method(fake_crud, "stripe", "pm_3")
        assert (await method_store.default_method(fake_crud, 42))["gateway_method_id"] == "pm_1"

    async def test_list_returns_active_newest_first(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        await method_store.save_method(fake_crud, "stripe", 42, "pm_2")
        await method_store.save_method(fake_crud, "stripe", 42, "pm_3")
        await method_store.revoke_method(fake_crud, "stripe", "pm_2")
        rows = await method_store.list_methods(fake_crud, 42)
        assert [r["gateway_method_id"] for r in rows] == ["pm_3", "pm_1"]

    async def test_set_default_moves_the_flag(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        second, _ = await method_store.save_method(fake_crud, "stripe", 42, "pm_2")
        await method_store.set_default(fake_crud, second)
        default = await method_store.default_method(fake_crud, 42)
        assert default["gateway_method_id"] == "pm_2"
        assert [r["is_default"] for r in fake_crud.rows("payment_methods")] == [False, True]

    async def test_set_default_by_gateway_id(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        await method_store.save_method(fake_crud, "stripe", 42, "pm_2")
        await method_store.set_default_by_gateway_id(fake_crud, "stripe", "pm_2")
        assert (await method_store.default_method(fake_crud, 42))["gateway_method_id"] == "pm_2"

    async def test_set_default_by_unknown_gateway_id_is_a_no_op(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        await method_store.set_default_by_gateway_id(fake_crud, "stripe", "pm_unknown")
        assert (await method_store.default_method(fake_crud, 42))["gateway_method_id"] == "pm_1"

    async def test_update_display(self, fake_crud):
        await method_store.save_method(fake_crud, "stripe", 42, "pm_1", last4="4242")
        await method_store.update_method_display(fake_crud, "stripe", "pm_1", {"last4": "1111"})
        assert fake_crud.rows("payment_methods")[0]["last4"] == "1111"

    async def test_get_method(self, fake_crud):
        row, _ = await method_store.save_method(fake_crud, "stripe", 42, "pm_1")
        assert (await method_store.get_method(fake_crud, row["id"]))["gateway_method_id"] == "pm_1"
        assert await method_store.get_method(fake_crud, 999) is None
