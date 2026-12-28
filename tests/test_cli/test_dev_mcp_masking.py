# SPDX-License-Identifier: Apache-2.0
"""The Dev MCP kirak_deploy tool masks what `kirak deploy` masks."""
import json
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("mcp")

from kirak.core.problems import error

# Not secret-looking by name or shape: only the KIRAK_HOSTING_ prefix says to mask it
_TENANT_ID = "3f2b8c1e-9d4a-4e7b-8c2f-1a5d6e7f8091"


@pytest.mark.asyncio
async def test_kirak_deploy_masks_every_hosting_value(tmp_path, monkeypatch):
    from kirak.cli.mcp_dev.server import build_server
    monkeypatch.delenv("KIRAK_HOSTING_AZURE_TENANT_ID", raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    (root / ".env").write_text(f"KIRAK_HOSTING_AZURE_TENANT_ID={_TENANT_ID}\n")
    result = (
        {"tenant": _TENANT_ID},
        [error("BYOC_REFUSED", f"Azure refused tenant {_TENANT_ID}")],
    )

    with patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(return_value=result)):
        res = await build_server().call_tool("kirak_deploy", {"directory": str(root)})

    text = res.content[0].text
    assert _TENANT_ID not in text
    envelope = json.loads(text)
    assert envelope["data"]["tenant"] == "***"
    assert "***" in envelope["problems"][0]["message"]
