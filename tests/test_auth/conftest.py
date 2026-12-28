"""Every successful answer an auth test gets must match its operation's declared result
(tests/operation_results.py)."""

import pytest

from kirak.catalog.specs.auth import OPERATIONS
from tests.operation_results import answers_match_their_results, wrap_operations, wrap_route_answers

wrap_operations("kirak.auth.auth", OPERATIONS, "kirak.auth.operations")

wrap_route_answers()

@pytest.fixture(autouse=True)
def _answers_match_their_results(request):
    yield from answers_match_their_results(request)
