"""Every successful answer a monitoring test gets must match the answer its route declares
(route_answer, checked by tests/operation_results.py)."""

import pytest

from tests.operation_results import answers_match_their_results, wrap_route_answers

wrap_route_answers()


@pytest.fixture(autouse=True)
def _answers_match_their_results(request):
    yield from answers_match_their_results(request)
