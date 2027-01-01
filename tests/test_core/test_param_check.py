# SPDX-License-Identifier: Apache-2.0
"""OPS-VAL: module operation params checked against the catalog spec before the operation runs."""
import pytest

from kirak.catalog.types import ARRAY, BOOLEAN, INTEGER, NUMBER, OBJECT, STRING, OperationSpec, ParamSpec
from kirak.core.exceptions import ValidationError
from kirak.core.param_check import FRAMEWORK_KEYS, check_params, param_errors

SPEC = OperationSpec("send", "Send.", params=(
    ParamSpec("to", STRING, "Recipient.", required=True),
    ParamSpec("count", INTEGER, "How many."),
    ParamSpec("ratio", NUMBER, "A ratio."),
    ParamSpec("urgent", BOOLEAN, "Urgent."),
    ParamSpec("tags", ARRAY, "Tags."),
    ParamSpec("meta", OBJECT, "Metadata."),
    ParamSpec("kind", STRING, "Kind.", enum=("email", "sms")),
    ParamSpec("body", STRING, "Raw body.", format="binary"),
))


def _codes(params, spec=SPEC):
    return [(e["field"], e["code"]) for e in param_errors(spec, params)]


def test_valid_params_pass():
    assert _codes({"to": "a", "count": 2, "ratio": 0.5, "urgent": False, "tags": ["x"], "meta": {},
                   "kind": "sms", "body": b"\x00"}) == []


def test_a_missing_or_null_required_param():
    assert _codes({}) == [("to", "required")]
    assert _codes({"to": None}) == [("to", "required")]


def test_an_optional_param_may_be_null():
    assert _codes({"to": "a", "count": None}) == []


@pytest.mark.parametrize("key, value", [
    ("count", "2"), ("count", True), ("count", 2.5), ("ratio", "0.5"), ("urgent", 1),
    ("tags", "x"), ("meta", []), ("to", True), ("to", ["a"]),
])
def test_a_wrong_type(key, value):
    assert (key, "type") in _codes({"to": "a", key: value})


def test_a_string_param_takes_a_number():
    """Ids are often integers, and query strings arrive coerced to numbers."""
    assert _codes({"to": 7}) == []


def test_an_or_boolean_param_takes_its_type_or_a_boolean():
    spec = OperationSpec("upload", "Upload.", params=(ParamSpec("sizes", ARRAY, "Sizes.", or_boolean=True),))
    assert _codes({"sizes": True}, spec) == _codes({"sizes": False}, spec) == _codes({"sizes": []}, spec) == []
    assert _codes({"sizes": "true"}, spec) == [("sizes", "type")]


def test_a_value_outside_the_enum():
    assert _codes({"to": "a", "kind": "fax"}) == [("kind", "enum")]


def test_an_unknown_key_is_refused_but_framework_keys_are_not():
    assert _codes({"to": "a", "colour": "red"}) == [("colour", "unknown")]
    assert _codes({"to": "a", "_kirak_caller": {}, "_anything": 1, **{k: 1 for k in FRAMEWORK_KEYS}}) == []


def test_additional_params_takes_unknown_keys():
    spec = OperationSpec("run", "Run.", additional_params=True, params=(ParamSpec("to", STRING, "To.", required=True),))
    assert _codes({"to": "a", "customer_id": "c1"}, spec) == []


def test_an_alias_satisfies_a_required_param():
    spec = OperationSpec("prompt", "Prompt.", params=(ParamSpec("prompt", STRING, "Prompt.", required=True),))
    assert _codes({"message": "hi"}, spec) == []


def test_the_error_names_every_field():
    with pytest.raises(ValidationError) as ei:
        check_params("notifications", SPEC, {"count": "x", "colour": "red"})
    assert ei.value.status_code == 400 and ei.value.code == "VALIDATION_ERROR"
    assert ei.value.message == "Invalid params for notifications.send: to, count, colour"
    assert [f["field"] for f in ei.value.details["fields"]] == ["to", "count", "colour"]
    assert ei.value.details["field"] == "to"


def test_not_a_dict_is_left_to_the_operation():
    check_params("notifications", SPEC, None)


def test_the_drift_guards_framework_keys_are_exempt():
    """The keys tests/test_catalog/test_operation_specs.py lets wrappers read without declaring
    them must be ones the check does not refuse."""
    from tests.test_catalog.test_operation_specs import WRAPPER_INTERNAL
    assert _codes({"to": "a", **{k: 1 for k in WRAPPER_INTERNAL}}) == []


async def test_dispatch_checks_before_the_hooks_and_the_operation():
    from kirak.core.base_module import BaseModule
    from kirak.core.context import user_context

    class Notes(BaseModule):
        def _setup_module(self):
            self.slug = "notifications"
            self.operations = {"_send_email": self._op}
            self.ran = []

        async def _op(self, _module, _model, params, _user):
            self.ran.append(params)
            return params

    module = Notes()
    with user_context({"role": "system"}), pytest.raises(ValidationError) as ei:
        await module.dispatch("notifications", "send_email", {"to": "a@b.c", "colour": "red"})
    assert module.ran == [] and ei.value.details["field"] == "colour"
