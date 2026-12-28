# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""botocore 1.44.18's answers, frozen for the parity tests.

The parity tests compare Kirak's AWS client with what botocore did. botocore is no longer a
dependency of Core, not even of the tests: each test's botocore side is a function whose result
is stored in tests/aws_fixtures/<name>.json.gz under the test's id and call number, and replayed.

To check a change against botocore itself, or to add a case, record again:

    pip install boto3==1.44.18
    KIRAK_AWS_RECORD=1 pytest -p no:xdist tests/test_core/test_aws_parity.py ...

Recording runs botocore for real and rewrites the entries of the tests it ran; replaying never
imports it. A test whose entry is missing fails and says to record.
"""
import atexit
import base64
import gzip
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict

import pytest

FIXTURES = Path(__file__).parent / "aws_fixtures"
RECORD = os.environ.get("KIRAK_AWS_RECORD") == "1"
BOTOCORE_VERSION = "1.44.18"


def _encode(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"$bytes": base64.b64encode(value).decode()}
    if isinstance(value, tuple):
        return {"$tuple": [_encode(v) for v in value]}
    if isinstance(value, datetime):
        return {"$datetime": value.isoformat()}
    if isinstance(value, list):
        return [_encode(v) for v in value]
    if isinstance(value, dict):
        if any(not isinstance(k, str) or k.startswith("$") for k in value):
            return {"$items": [[_encode(k), _encode(v)] for k, v in value.items()]}
        return {k: _encode(v) for k, v in value.items()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"cannot freeze {type(value).__name__}: reduce it to plain data first")


def _decode(value: Any) -> Any:
    if isinstance(value, list):
        return [_decode(v) for v in value]
    if isinstance(value, dict):
        if "$bytes" in value:
            return base64.b64decode(value["$bytes"])
        if "$tuple" in value:
            return tuple(_decode(v) for v in value["$tuple"])
        if "$datetime" in value:
            return datetime.fromisoformat(value["$datetime"])
        if "$items" in value:
            return {_decode(k): _decode(v) for k, v in value["$items"]}
        return {k: _decode(v) for k, v in value.items()}
    return value


class Frozen:
    """The botocore side of one test file."""

    def __init__(self, name: str):
        self.path = FIXTURES / f"{name}.json.gz"
        self._data: Dict[str, Any] = {}
        self._loaded = False
        self._calls: Dict[str, int] = {}
        self._dirty = False

    def _load(self) -> Dict[str, Any]:
        if not self._loaded:
            if self.path.exists():
                with gzip.open(self.path, "rt", encoding="utf-8") as f:
                    self._data = json.load(f)
            self._loaded = True
        return self._data

    def _key(self) -> str:
        test = os.environ["PYTEST_CURRENT_TEST"].rsplit(" (", 1)[0]
        test = test.split("::", 1)[1] if "::" in test else test
        n = self._calls[test] = self._calls.get(test, 0) + 1
        return f"{test}#{n}"

    def value(self, botocore_side: Callable[[], Any]) -> Any:
        """botocore_side() when recording (stored), else what it returned when it was recorded."""
        key = self._key()
        data = self._load()
        if RECORD:
            if os.environ.get("PYTEST_XDIST_WORKER"):
                pytest.fail("record with -p no:xdist: workers would overwrite each other's entries")
            encoded = _encode(botocore_side())
            data[key] = encoded
            if not self._dirty:
                self._dirty = True
                atexit.register(self._save)
            return _decode(encoded)
        if key not in data:
            pytest.fail(f"no frozen botocore answer for {key} in {self.path.name}: record it "
                        f"(pip install boto3=={BOTOCORE_VERSION}, then KIRAK_AWS_RECORD=1 pytest -p no:xdist ...)")
        return _decode(data[key])

    def _save(self) -> None:
        FIXTURES.mkdir(exist_ok=True)
        text = json.dumps(dict(sorted(self._data.items())), sort_keys=True, separators=(",", ":"))
        # mtime=0: the same answers give the same file bytes.
        with open(self.path, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as f:
            f.write(text.encode("utf-8"))
