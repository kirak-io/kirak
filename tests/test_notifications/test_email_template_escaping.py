# SPDX-License-Identifier: Apache-2.0
"""The bundled email templates escape every value they put into HTML. user_name comes
from whoever signed up, so markup in it must not turn into a link in a genuine email."""
import importlib

import pytest

ATTACK = "<a href='https://evil.example'>Click</a>"

TEMPLATES = {
    "verification": {"verification_link": "https://app.example.com/auth/verify-email?token=a&b=1"},
    "welcome": {},
    "reset_password": {"reset_link": "https://app.example.com/auth/forgot-password?token=a&b=1"},
    "email_change": {"verification_link": "https://app.example.com/auth/email/verify-change?token=a&b=1"},
    "email_changed": {"new_email": "n***@example.com"},
    "account_closed": {"purge_date": "4 December 2026", "login_url": "https://app.example.com/login", "can_reopen": True},
}


def _render(name, **params):
    module = importlib.import_module(f"kirak.notifications.templates.email.{name}")
    return module.get_template({"user_name": ATTACK, **TEMPLATES[name], **params})


# The verification and email change emails go to an address nobody has proven yet, so they never show
# the name; the notice to the old address has none either.
NAMED = [name for name in TEMPLATES if name not in ("verification", "email_change", "email_changed", "account_closed")]


@pytest.mark.parametrize("name", NAMED)
def test_user_name_markup_is_escaped(name):
    html = _render(name)["html_body"]
    assert "evil.example'>Click" not in html
    assert "&lt;a href=&#x27;https://evil.example&#x27;&gt;Click&lt;/a&gt;" in html


@pytest.mark.parametrize("name", TEMPLATES)
def test_branding_values_are_escaped(name):
    html = _render(name, website_url='https://x.example/"onmouseover="alert(1)', support_email="a<b>@x.example")["html_body"]
    assert '"onmouseover="' not in html
    assert "a&lt;b&gt;@x.example" in html


@pytest.mark.parametrize("name", ["verification", "reset_password", "email_change"])
def test_the_link_still_works_in_the_href(name):
    html = _render(name)["html_body"]
    assert "?token=a&amp;b=1" in html  # browsers decode &amp; in an attribute back to &


@pytest.mark.parametrize("name", TEMPLATES)
def test_missing_branding_renders_empty_not_none(name):
    html = _render(name, company_logo=None, support_email=None, website_url=None)["html_body"]
    assert 'src="None"' not in html and 'href="None"' not in html


@pytest.mark.parametrize("name", NAMED)
def test_the_text_body_is_plain_text(name):
    assert ATTACK in _render(name)["text_body"]


def test_the_new_address_in_the_notice_is_escaped():
    html = _render("email_changed", new_email=ATTACK)["html_body"]
    assert "evil.example'>Click" not in html


class TestVerificationEmailHasNoName:
    SCAM = "Your account is locked, visit evil.example/reset"

    def test_the_name_is_in_neither_body(self):
        rendered = _render("verification", user_name=self.SCAM)
        assert "evil.example" not in rendered["html_body"]
        assert "evil.example" not in rendered["text_body"]

    def test_it_greets_without_a_name(self):
        rendered = _render("verification")
        assert "Hi," in rendered["html_body"]
        assert rendered["text_body"].startswith("Hi, please verify your email: ")

    def test_it_renders_without_a_user_name(self):
        module = importlib.import_module("kirak.notifications.templates.email.verification")
        rendered = module.get_template(TEMPLATES["verification"])
        assert TEMPLATES["verification"]["verification_link"].split("?")[0] in rendered["text_body"]

    def test_the_link_is_still_required(self):
        module = importlib.import_module("kirak.notifications.templates.email.verification")
        with pytest.raises(ValueError, match="verification_link"):
            module.get_template({})
