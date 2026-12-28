# SPDX-License-Identifier: Apache-2.0
"""Every provider in the catalog names its vendor's website (for a logo in Kirak Studio)."""
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from kirak.auth.social.discovery import social_backends
from kirak.catalog import assemble, specs
from kirak.catalog.specs import ai, auth

# Provider types with no vendor of their own: nothing to link to.
# Generic protocol types with no vendor site: an integration instance is any OAuth 2 or API key provider.
NO_VENDOR = {("storage", "local"), ("scheduler", "database"), ("notifications", "smtp"), ("notifications", "generic"),
             ("integrations", "oauth2"), ("integrations", "api_key")}

ALL_PROVIDERS = [
    pytest.param(module, spec, id=f"{module.name}.{spec.type}")
    for module in specs.MODULES for kind in module.provider_kinds for spec in kind.providers
]


def _is_https_url(url):
    parsed = urlparse(url)
    return parsed.scheme == "https" and bool(parsed.netloc) and not parsed.query and not parsed.fragment


@pytest.mark.parametrize("module, spec", ALL_PROVIDERS)
def test_every_vendor_provider_has_a_website(module, spec):
    if (module.name, spec.type) in NO_VENDOR:
        assert spec.website is None
    else:
        assert spec.website and _is_https_url(spec.website), spec.website


def test_ai_model_providers_have_a_website():
    assert all(p.website and _is_https_url(p.website) for p in ai.MODEL_PROVIDERS)


def test_every_installed_social_backend_has_a_website():
    backends = set(social_backends())
    assert set(auth.SOCIAL_WEBSITES) <= backends
    assert backends - set(auth.SOCIAL_WEBSITES) == set(auth.SOCIAL_NO_VENDOR)
    assert all(_is_https_url(url) for url in auth.SOCIAL_WEBSITES.values())


def test_the_catalog_outputs_social_websites():
    socials = {p["name"]: p for p in assemble.social_providers()}
    assert socials["telegram"]["website"] == "https://telegram.org/"
    assert socials["saml"]["website"] is None


def test_the_catalog_outputs_the_website():
    stripe = assemble.find_module("payments")
    kind = stripe.provider_kinds[0]
    (entry,) = [p for p in assemble.kind_providers(stripe, kind, None) if p["type"] == "stripe"]
    assert entry["website"] == "https://stripe.com/"
    models = {p["name"]: p for p in assemble.ai_model_providers(None)}
    assert models["anthropic"]["website"] == "https://www.anthropic.com/"


def test_a_third_party_provider_gives_its_website_on_the_class():
    module = assemble.find_module("payments")
    kind = module.provider_kinds[0]

    class AcmePay:
        """Acme payments."""
        WEBSITE = "https://acme.example/"
        SECRET_FIELDS = ()

    entry_point = SimpleNamespace(name="acme", value="acme:AcmePay", load=lambda: AcmePay)
    assert assemble._third_party_provider(module, kind, entry_point)["website"] == "https://acme.example/"
    AcmePay.WEBSITE = None
    assert assemble._third_party_provider(module, kind, entry_point)["website"] is None
