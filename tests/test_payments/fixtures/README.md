# Payment gateway fixtures

One JSON file per recorded webhook (or other gateway response) at
`fixtures/<provider>/<name>.json`, loaded in tests with the `payment_fixture`
fixture (`tests/test_payments/conftest.py`):

```python
def test_something(payment_fixture):
    fixture = payment_fixture("paystack", "charge_success")
    fixture["headers"]  # dict of request headers, e.g. the signature header
    fixture["body"]     # raw request body as a string, exactly as the gateway sent it
    fixture["query"]    # optional dict of query string parameters
```

## File format

```json
{
  "headers": {"x-provider-signature": "..."},
  "body": "{\"event\": \"charge.success\", ...}",
  "query": {"data.id": "123"}
}
```

- `headers` (required): the HTTP headers the gateway sent with the webhook,
  including whichever header carries the signature.
- `body` (required): the raw request body as a JSON string, not a nested
  JSON object. Signature verification is computed over the exact bytes the
  gateway sent, so the body must be captured verbatim, not re-serialized.
- `query` (optional): the webhook URL's query string parameters, for
  gateways whose signature manifest includes one (e.g. Mercado Pago's
  `data.id`).

## Source of every fixture

Every fixture must be either:

- a real sandbox capture (the actual body and headers received from the
  provider's test/sandbox environment), or
- copied from the provider's own API/webhook documentation.

Note the source at the top of the provider's test file or in a comment next
to where the fixture is loaded (e.g. "captured from the Paystack sandbox
2026-09-24" or "from https://paystack.com/docs/payments/webhooks#events").
Never hand-write a fixture's body/signature from guesswork.

## `_example/`

`fixtures/_example/sample.json` is a test-only fixture for the
`payment_fixture` loader's own unit test. It is not a real gateway payload
and providers must not read it.
