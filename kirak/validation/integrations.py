# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""kirak validate for the integrations module: the project's profile files, each instance's profile, the
settings its URLs need, and the host entries of its allow-list."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from kirak.core.problems import Problem, error, warning
from kirak.integrations.profile_files import (INSTANCE_TYPE_MISMATCH, INSTANCE_TYPE_MISSING, PROFILE_UNKNOWN,
                                              fill_instance_types, find_profile, project_profiles)
from kirak.integrations.profile_rules import GRANT_CLIENT_CREDENTIALS, GRANT_CODE, bad_host_entry, placeholders

MANIFEST_FILE = "kirak.json"
SETTING_MISSING = "integration_setting_missing"
SETTING_INVALID = "integration_setting_invalid"
SETTING_UNKNOWN = "integration_setting_unknown"
HOST_ENTRY_INVALID = "integration_allowed_host_invalid"
PROVIDER_SETTING_MISSING = "provider_setting_missing"
MULTIPLE_ACCOUNTS_NO_ACCOUNT = "integration_multiple_accounts_no_account"
GRANT_UNSUPPORTED = "integration_grant_unsupported"
BASE_URL_TYPES = ("oauth2", "api_key")


def check_integrations(root: Path, manifest: Dict[str, Any], enabled: List[str]) -> List[Problem]:
    """Problems with the project's profile files and with the integrations in kirak.json."""
    profiles, problems = project_profiles(root)
    if "integrations" not in enabled:
        return problems
    # An unknown profile is reported once, below, so only the type problems are taken from here.
    _, type_problems = fill_instance_types(manifest, root)
    problems.extend(p for p in type_problems if p.code in (INSTANCE_TYPE_MISSING, INSTANCE_TYPE_MISMATCH))
    section = manifest.get("integrations") or {}
    instances = section.get("providers") or {}
    for name, cfg in instances.items():
        if not isinstance(cfg, dict):
            continue
        where = f"integrations.providers.{name}"
        base_url = _base_url_problem(cfg, where)
        if base_url is not None:
            problems.append(base_url)
        for host in cfg.get("allowed_hosts") or []:
            reason = bad_host_entry(str(host))
            if reason:
                problems.append(error(HOST_ENTRY_INVALID, f"{where}.allowed_hosts '{host}': {reason}",
                                      MANIFEST_FILE, f"{where}.allowed_hosts"))
        profile_name = cfg.get("profile")
        if not profile_name:
            continue
        profile = find_profile(str(profile_name), profiles)
        if profile is None:
            problems.append(error(PROFILE_UNKNOWN, (
                f"{where}.profile '{profile_name}' is neither bundled nor in integrations/<name>.json"
            ), MANIFEST_FILE, f"{where}.profile"))
            continue
        problems.extend(_settings_problems(profile, cfg, where))
        account = _multiple_accounts_problem(profile, cfg, where)
        if account is not None:
            problems.append(account)
        grant = _grant_problem(profile, cfg, where)
        if grant is not None:
            problems.append(grant)
    return problems


def _grant_problem(profile: Dict[str, Any], cfg: Dict[str, Any], where: str) -> Optional[Problem]:
    """The instance's grant must be one the profile supports (auth.grants, default authorization_code)."""
    grant = cfg.get("grant")
    if grant is None or (profile.get("auth") or {}).get("type") != "oauth2":
        return None
    supported = (profile.get("auth") or {}).get("grants") or [GRANT_CODE]
    if grant in supported:
        return None
    return error(GRANT_UNSUPPORTED, (
        f"{where}.grant is '{grant}'; profile '{profile.get('name')}' supports {', '.join(supported)}"
    ), MANIFEST_FILE, f"{where}.grant")


def _multiple_accounts_problem(profile: Dict[str, Any], cfg: Dict[str, Any], where: str) -> Optional[Problem]:
    """An oauth2 connection is keyed by its account id. Without the profile's account section that id is empty,
    so with multiple_accounts every connect of a user would replace the same row."""
    if not cfg.get("multiple_accounts") or profile.get("account"):
        return None
    if (profile.get("auth") or {}).get("type") != "oauth2":
        return None
    return error(MULTIPLE_ACCOUNTS_NO_ACCOUNT, (
        f"{where}.multiple_accounts is on, but profile '{profile.get('name')}' does not read the account at "
        "connect (no account section), so each connect would replace the user's one connection. Turn it off, "
        "or use a profile with an account section"
    ), MANIFEST_FILE, f"{where}.multiple_accounts")


def _base_url_problem(cfg: Dict[str, Any], where: str) -> Optional[Problem]:
    """An instance needs a base_url unless it names a profile: every profile has an api.base_url (its
    schema requires one), and an unknown profile is reported on its own."""
    if cfg.get("base_url") or cfg.get("profile") or cfg.get("type") not in BASE_URL_TYPES:
        return None
    return error(PROVIDER_SETTING_MISSING, (
        f"{where} ({cfg['type']}) needs 'base_url' (API base URL, https) unless it names a profile"
    ), MANIFEST_FILE, where)


def _needed_settings(profile: Dict[str, Any], cfg: Dict[str, Any]) -> set:
    """The settings keys the instance needs: those a URL of the profile uses (and redirect_uri and the authorize
    params), those in its default scopes (unless kirak.json sets scope), and, for a client credentials instance,
    those its token request sends."""
    texts = [((profile.get("api") or {}).get("base_url") or "")]
    auth = profile.get("auth") or {}
    texts += [auth.get(key) or "" for key in ("authorize_url", "token_url", "refresh_url", "revoke_url",
                                              "redirect_uri")]
    texts += [value for value in (auth.get("authorize_params") or {}).values() if isinstance(value, str)]
    if "scope" not in cfg:
        texts += [scope for scope in (profile.get("scopes") or {}).get("default") or [] if isinstance(scope, str)]
    if cfg.get("grant") == GRANT_CLIENT_CREDENTIALS:
        texts += [value for value in (auth.get("client_credentials_params") or {}).values() if isinstance(value, str)]
    return {key for text in texts for kind, key in placeholders(text) if kind == "settings"}


def _settings_problems(profile: Dict[str, Any], cfg: Dict[str, Any], where: str) -> List[Problem]:
    declared = profile.get("settings") or {}
    given = cfg.get("settings") or {}
    problems: List[Problem] = []
    for key, spec in declared.items():
        value = given.get(key, spec.get("default"))
        if value is None:
            if key in _needed_settings(profile, cfg):
                problems.append(error(SETTING_MISSING, (
                    f"{where}.settings.{key} is needed by the profile and has no default: "
                    f"{spec.get('description', '')}"
                ), MANIFEST_FILE, f"{where}.settings.{key}"))
            continue
        pattern = spec.get("pattern")
        if pattern and not re.fullmatch(pattern, str(value)):
            problems.append(error(SETTING_INVALID, (
                f"{where}.settings.{key} '{value}' does not match the profile's pattern"
            ), MANIFEST_FILE, f"{where}.settings.{key}"))
    for key in given:
        if key not in declared:
            problems.append(warning(SETTING_UNKNOWN, (
                f"{where}.settings.{key} is not a setting of the profile and is ignored"
            ), MANIFEST_FILE, f"{where}.settings.{key}"))
    return problems
