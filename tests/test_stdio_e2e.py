"""End to end over the real stdio transport, with the spawned extraction worker.

Note: the SDK's client skips non-JSON lines on stdout, so this test would NOT notice
stray output polluting the protocol stream. That is guarded at the file-descriptor
level by test_worker_output_never_reaches_the_mcp_stdout in test_isolation.py.
"""

import sys
from pathlib import Path

from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parent.parent


async def test_tools_work_over_real_stdio_including_isolated_extraction() -> None:
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "tests.stdio_harness"], cwd=str(ROOT)
    )

    async with Client(params) as client:
        listed = await client.call_tool("list_messages", {})
        assert listed.structured_content is not None
        message = listed.structured_content["messages"][0]
        detail = await client.call_tool("get_message", {"id": message["id"]})
        assert detail.structured_content is not None
        attachment = detail.structured_content["attachments"][0]
        text = await client.call_tool(
            "get_attachment_text",
            {"id": message["id"], "attachment_id": attachment["attachment_id"]},
        )

    assert message["subject"] == "stdio invoice"
    assert not text.is_error, text.content
    assert text.structured_content is not None
    assert text.structured_content["text"] == "Paid over stdio"
