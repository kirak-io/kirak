# SPDX-License-Identifier: Apache-2.0
import json

import pytest

from kirak.core.formatting import check_file, format_file, format_json, is_canonical


def test_format_json_2space_indent():
    assert format_json('{"a": 1}') == '{\n  "a": 1\n}\n'


def test_format_json_preserves_key_order():
    text = '{"z": 1, "a": 2, "m": 3}'
    result = format_json(text)
    assert list(json.loads(result).keys()) == ["z", "a", "m"]


def test_format_json_adds_exactly_one_trailing_newline():
    result = format_json('{"a": 1}')
    assert result.endswith("\n")
    assert not result.endswith("\n\n")


def test_format_json_normalizes_crlf():
    result = format_json('{\r\n  "a": 1\r\n}\r\n')
    assert "\r" not in result


def test_is_canonical_true_for_formatted():
    assert is_canonical('{\n  "a": 1\n}\n')


def test_is_canonical_false_for_4space():
    assert not is_canonical('{\n    "a": 1\n}\n')


def test_is_canonical_false_no_trailing_newline():
    assert not is_canonical('{\n  "a": 1\n}')


def test_format_file_modifies_unformatted(tmp_path):
    f = tmp_path / "test.json"
    f.write_text('{"a":1}', encoding="utf-8")
    assert format_file(f) is True
    assert f.read_text(encoding="utf-8") == '{\n  "a": 1\n}\n'


def test_format_file_no_change_if_canonical(tmp_path):
    canonical = '{\n  "a": 1\n}\n'
    f = tmp_path / "test.json"
    f.write_text(canonical, encoding="utf-8")
    assert format_file(f) is False
    assert f.read_text(encoding="utf-8") == canonical


def test_check_file_true_for_canonical(tmp_path):
    f = tmp_path / "test.json"
    f.write_text('{\n  "a": 1\n}\n', encoding="utf-8")
    assert check_file(f) is True


def test_check_file_false_for_unformatted(tmp_path):
    f = tmp_path / "test.json"
    f.write_text('{"a":1}', encoding="utf-8")
    assert check_file(f) is False


def test_format_json_idempotent():
    text = '{"z": 1, "a": [1, 2, 3], "m": {"x": true}}'
    once = format_json(text)
    assert format_json(once) == once


def test_format_json_raises_on_invalid():
    with pytest.raises(json.JSONDecodeError):
        format_json("not json {{{")
