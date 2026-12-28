"""Every successful answer an integrations test gets must match its operation's declared result
(tests/operation_results.py)."""

import pytest

from kirak.catalog.specs.integrations import OPERATIONS
from tests.operation_results import answers_match_their_results, wrap_operations

wrap_operations("kirak.integrations.integrations", OPERATIONS, "kirak.integrations.operations")


@pytest.fixture(autouse=True)
def _answers_match_their_results(request):
    yield from answers_match_their_results(request)
