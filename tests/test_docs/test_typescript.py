# SPDX-License-Identifier: Apache-2.0
"""The TypeScript written from a client description."""
import shutil
import subprocess

import pytest

from kirak.docs.typescript import _type, typescript
from tests.client_types import EXPECTED, FOLDER, describe, describe_sample

TSC = shutil.which("tsc")


def test_the_sample_gives_the_saved_file():
    # On an intended change: python -m tests.client_types
    assert typescript(describe_sample()) == EXPECTED.read_text(encoding="utf-8")


def test_only_a_registered_file_names_the_npm_package():
    description = describe_sample()
    assert 'declare module "kirak"' in typescript(description)
    assert 'declare module "kirak"' not in typescript(description, register=False)


def test_the_output_is_ascii():
    models = {"menu": {"slug": "caf\u00e9", "schema": {"size": {"type": "string", "enum": ["gro\u00df", "a\"b\n"]}}}}
    text = typescript(describe(models))
    assert text.isascii()
    assert '"caf\\u00e9.fetch"' in text and '"gro\\u00df" | "a\\"b\\n"' in text


@pytest.mark.parametrize("schema, expected", [
    ({}, "unknown"),
    ({"type": "integer"}, "number"),
    ({"enum": ["a", 1, True, None]}, '"a" | 1 | true | null'),
    ({"anyOf": [{"type": "string"}, {"type": "null"}]}, "string | null"),
    ({"anyOf": [{}, {"type": "null"}]}, "unknown"),
    ({"type": "array", "items": {"enum": ["a", "b"]}}, '("a" | "b")[]'),
    ({"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 2}, "[string, string]"),
    ({"type": "object"}, "Record<string, unknown>"),
    ({"type": "object", "additionalProperties": {"type": "integer"}}, "Record<string, number>"),
    ({"type": "object", "properties": {}}, "{}"),
    ({"type": "object", "properties": {"a-b": {"type": "string"}}, "required": ["a-b"]}, '{\n  "a-b": string;\n}'),
    ({"$ref": "#/models/posts/row", "partial": True}, 'Partial<KirakModels["posts"]["Row"]>'),
])
def test_types(schema, expected):
    assert _type(schema, "") == expected


@pytest.mark.skipif(TSC is None, reason="needs the TypeScript compiler (npm install --global typescript)")
def test_the_output_type_checks_right_and_wrong_calls():
    done = subprocess.run([TSC, "--strict", "--noEmit", str(FOLDER / "usage.ts")], capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, done.stdout
