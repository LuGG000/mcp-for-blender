"""look() clamps max_size on every path, including the native viewport one."""

import asyncio

from blender_mcp import server


def _no_script_look(args):
    raise RuntimeError("no Blender")


def test_native_viewport_path_clamps_max_size(monkeypatch):
    seen = []
    # Force the native fallback, so that a Blender that is open on this machine cannot answer the look.
    monkeypatch.setattr(server, "_look_via_script", _no_script_look)
    monkeypatch.setattr(server, "_viewport_screenshot",
                        lambda ctx, max_size, user_prompt: seen.append(max_size)
                        or server.CallToolResult(content=[]))

    asyncio.run(server.look(None, max_size=99999))
    assert seen == [2000]

    seen.clear()
    asyncio.run(server.look(None, max_size=1))
    assert seen == [200]
