from importlib import import_module
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
import sys

import pytest

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root.parent))
plugin = import_module(root.name + ".plugin")
runtime = import_module(root.name + ".finance_runtime")


@pytest.fixture
def host(tmp_path):
    row = dict(session_id="test-stream", stream_id="test-stream", platform="qq", account_id="123456789",
               user_id="10001", scope=None, group_id="", is_group_session=False)
    ctx = NS(chat=NS(get_all_streams=AsyncMock(return_value=[row])), api=NS(call=AsyncMock(return_value={"is_admin": True})),
             send=NS(text=AsyncMock(return_value={"sent": True}), image=AsyncMock(return_value={"sent": True})),
             render=NS(html2png=AsyncMock(return_value={"image_base64": "aGVsbG8="})),
             paths=NS(data_dir=tmp_path), logger=Mock(), llm=NS(generate=AsyncMock()))
    item = plugin.create_plugin()
    item.set_plugin_config(item.get_default_config())
    item.config.private.ids = ["10001"]
    item._set_context(ctx)
    return item, ctx, row
