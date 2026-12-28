# SPDX-License-Identifier: Apache-2.0
"""scheduler.mode in kirak.json: loops (default) or tick."""

import json

import pytest

from kirak.core.manifest import SCHEDULER_MODE_LOOPS, SCHEDULER_MODE_TICK, load_manifest


def _load(tmp_path, scheduler):
    (tmp_path / "kirak.json").write_text(json.dumps({"scheduler": scheduler}), encoding="utf-8")
    return load_manifest(tmp_path)


def test_default_mode_is_loops(tmp_path):
    assert _load(tmp_path, {}).scheduler.mode == SCHEDULER_MODE_LOOPS


@pytest.mark.parametrize("mode", ["loops", "tick"])
def test_accepts_known_modes(tmp_path, mode):
    assert _load(tmp_path, {"mode": mode}).scheduler.mode == mode


@pytest.mark.parametrize("mode", ["Tick", "cron", "", None])
def test_rejects_other_values(tmp_path, mode):
    with pytest.raises(ValueError, match=r"kirak.json validation failed"):
        _load(tmp_path, {"mode": mode})


def test_constants_match_schema_enum():
    from kirak import schemas
    enum = schemas.load_schema("manifest")["properties"]["scheduler"]["properties"]["mode"]["enum"]
    assert enum == [SCHEDULER_MODE_LOOPS, SCHEDULER_MODE_TICK]
