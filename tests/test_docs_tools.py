"""lookup_api and read_docs: the model checks names against the connected Blender and
the official documentation instead of guessing. Every request here is mocked; the
suite never touches the network."""
import ast
import asyncio

import httpx
import pytest

from blender_mcp import docs, server
from blender_mcp.addon_manager import EXPECTED_ADDON_PROTOCOL_VERSION, AddonHandshake
from conftest import ROOT_ADDON

BEVEL = {
    "kind": "operator", "idname": "bpy.ops.mesh.bevel", "label": "Bevel",
    "description": "Cut into selected items at an angle to create bevel or chamfer", "poll": False,
    "manual_url": "https://docs.blender.org/manual/en/5.3/modeling/meshes/editing/edge/bevel.html#bpy-ops-mesh-bevel",
    "parameters": [
        {"identifier": "offset_type", "type": "ENUM", "description": "Width Type", "default": "OFFSET",
         "enum_items": ["OFFSET", "WIDTH"]},
        {"identifier": "segments", "type": "INT", "description": "Segments", "default": 1,
         "hard_min": 1, "hard_max": 1000},
    ],
}
DECIMATE = {
    "kind": "type", "bl_idname": "DecimateModifier", "description": "Decimation modifier",
    "manual_url": "https://docs.blender.org/manual/en/5.3/modeling/modifiers/generate/decimate.html#bpy-types-decimatemodifier",
    "properties": [
        {"identifier": "decimate_type", "type": "ENUM", "description": "", "default": "COLLAPSE",
         "enum_items": ["COLLAPSE", "UNSUBDIV", "DISSOLVE"]},
        {"identifier": "vertex_group", "type": "STRING", "description": "Vertex group name", "is_readonly": False},
    ],
    "functions": [{"identifier": "evaluate", "description": "Run it", "parameters": [
        {"identifier": "depsgraph", "type": "POINTER"}], "returns": [{"identifier": "r", "type": "FLOAT"}]}],
}
SEARCH = {
    "kind": "search", "query": "decimate", "offset": 0, "total": 3,
    "matches": [
        {"kind": "type", "name": "bpy.types.DecimateModifier", "description": "Decimation modifier"},
        {"kind": "operator", "name": "bpy.ops.mesh.decimate", "description": ""},
    ],
}

PAGE = """<html><body><article id="furo-main-content"><section id="s">
<span id="bpy-types-decimatemodifier"></span><h1>Decimate Modifier<a class="headerlink" href="#s">&para;</a></h1>
<p>Reduce the face count.</p><p>Second paragraph.</p></section></article></body></html>"""


class _Blender:
    def __init__(self, reply):
        self.reply = reply
        self.sent = []

    def send_command(self, command, params=None, read_only=False):
        self.sent.append((command, params))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _connect(monkeypatch, reply, blender_version="5.3.0"):
    blender = _Blender(reply)
    monkeypatch.setattr(server, "get_blender_connection", lambda: blender)
    monkeypatch.setattr(server, "_addon_handshake", AddonHandshake(
        True, EXPECTED_ADDON_PROTOCOL_VERSION, [2, 5], [], blender_version, "native"))
    return blender


def _lookup(**kwargs):
    return asyncio.run(server.lookup_api(None, **kwargs))


def test_operator_lookup_lists_parameters_poll_and_manual(monkeypatch):
    blender = _connect(monkeypatch, BEVEL)
    text = _lookup(query="bpy.ops.mesh.bevel")
    assert blender.sent == [("bpy_api_lookup", {"query": "bpy.ops.mesh.bevel", "limit": 10, "offset": 0})]
    assert "- offset_type (ENUM, default 'OFFSET'): Width Type Values: OFFSET, WIDTH" in text
    assert "- segments (INT, default 1, range 1 to 1000): Segments" in text
    assert "poll() fails in the current context" in text
    assert "Manual: https://docs.blender.org/manual/en/5.3/" in text


def test_type_lookup_lists_properties_and_functions(monkeypatch):
    _connect(monkeypatch, DECIMATE)
    text = _lookup(query="bpy.types.DecimateModifier")
    assert "- decimate_type (ENUM, default 'COLLAPSE') Values: COLLAPSE, UNSUBDIV, DISSOLVE" in text
    assert "- evaluate(depsgraph: POINTER) -> FLOAT: Run it" in text


def test_search_is_paginated(monkeypatch):
    blender = _connect(monkeypatch, SEARCH)
    text = _lookup(query="decimate", limit=2)
    assert "3 matches for 'decimate', best first:" in text
    assert "- bpy.types.DecimateModifier (type): Decimation modifier" in text
    assert "1 more: call again with offset=2." in text
    assert blender.sent[0][1]["limit"] == 2


def test_misspelt_name_lists_the_nearest(monkeypatch):
    _connect(monkeypatch, {**SEARCH, "query": "bpy.ops.mesh.bevl", "nearest": True})
    assert "No API name 'bpy.ops.mesh.bevl'. Nearest names:" in _lookup(query="bpy.ops.mesh.bevl")


@pytest.mark.parametrize("error", ["Unknown command type: bpy_api_lookup", "got an unexpected keyword argument 'limit'"])
def test_an_old_addon_is_asked_to_update(monkeypatch, error):
    _connect(monkeypatch, Exception(error))
    monkeypatch.setattr(server, "_addon_handshake", AddonHandshake(False, 18, [2, 4], [], "5.3.0", "native"))
    assert "install-addon" in _lookup(query="decimate")


def _ranker():
    """_api_rank_matches from the addon, which cannot be imported without bpy."""
    tree = ast.parse(ROOT_ADDON.read_text(encoding="utf-8"))
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_api_rank_matches")
    namespace = {"re": __import__("re")}
    exec(compile(ast.Module([function], []), "addon.py", "exec"), namespace)
    return namespace["_api_rank_matches"]


def test_ranking_prefers_names_over_labels_over_descriptions():
    entries = [
        {"name": "bpy.ops.mesh.dissolve", "label": "Dissolve", "description": "Like decimate but planar"},
        {"name": "bpy.types.Mesh.use_decimate_hint", "label": "Hint", "description": ""},
        {"name": "bpy.types.DecimateModifier", "label": "Decimate", "description": "Decimation"},
        {"name": "bpy.ops.mesh.decimate_all", "label": "All", "description": ""},
        {"name": "bpy.types.Cube", "label": "Cube", "description": "unrelated"},
    ]
    names = [e["name"] for e in _ranker()(entries, "decimate")]
    assert names == ["bpy.types.DecimateModifier", "bpy.ops.mesh.decimate_all", "bpy.types.Mesh.use_decimate_hint",
                     "bpy.ops.mesh.dissolve"]


def test_ranking_needs_every_word_and_an_exact_name_wins():
    entries = [
        {"name": "bpy.ops.mesh.bevel", "label": "Bevel", "description": "Cut edges"},
        {"name": "bpy.types.BevelModifier", "label": "Bevel Modifier", "description": "Cut edges"},
    ]
    rank = _ranker()
    assert [e["name"] for e in rank(entries, "bevel cut")][0] == "bpy.ops.mesh.bevel"
    assert rank(entries, "bevel nothing") == [] and rank(entries, "  ") == []
    assert rank(entries, "BevelModifier")[0]["name"] == "bpy.types.BevelModifier"


def test_version_series_and_urls():
    assert docs.version_series("5.3.0 Alpha") == "5.3" and docs.version_series(None) is None
    assert docs.api_url("bpy.types.Mesh.vertices", "5.3") == \
        "https://docs.blender.org/api/5.3/bpy.types.Mesh.html#bpy.types.Mesh.vertices"
    assert docs.api_url("bpy.ops.mesh.bevel", "5.3") == \
        "https://docs.blender.org/api/5.3/bpy.ops.mesh.html#bpy.ops.mesh.bevel"
    assert docs.api_url("mesh.bevel", "5.3") is None


def test_cache_key_ignores_the_fragment():
    assert docs.cache_key("https://x/a.html#one") == docs.cache_key("https://x/a.html#two")
    assert docs.cache_key("https://x/a.html") != docs.cache_key("https://x/b.html")


def test_trim_cuts_at_a_paragraph_and_counts_the_rest():
    text = "first paragraph\n\nsecond paragraph\n\nthird paragraph"
    assert docs.trim_text(text, 100) == text
    trimmed = docs.trim_text(text, 40)
    assert trimmed.startswith("first paragraph\n\nsecond paragraph") and "third" not in trimmed
    assert "more characters" in trimmed


def test_extract_section_from_an_anchor_or_the_main_content():
    text = docs.extract_section(PAGE, "bpy-types-decimatemodifier")
    assert text == "Decimate Modifier\n\nReduce the face count.\n\nSecond paragraph."
    assert docs.extract_section(PAGE, "missing-anchor") == text


@pytest.fixture
def cached(monkeypatch, tmp_path):
    monkeypatch.setattr(docs, "cache_dir", lambda: tmp_path)
    monkeypatch.delenv(docs.DOCS_OFFLINE_ENV, raising=False)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return httpx.Response(200, text=PAGE, request=httpx.Request("GET", url))

    monkeypatch.setattr(docs.httpx, "get", fake_get)
    return calls


def _read(**kwargs):
    return asyncio.run(server.read_docs(None, **kwargs))


def test_read_docs_returns_the_section_and_its_url_then_uses_the_cache(monkeypatch, cached):
    _connect(monkeypatch, DECIMATE)
    first = _read(query="bpy.types.DecimateModifier")
    assert first.startswith(DECIMATE["manual_url"] + "\n\nDecimate Modifier\n\nReduce the face count.")
    assert _read(query="bpy.types.DecimateModifier") == first
    assert cached == ["https://docs.blender.org/manual/en/5.3/modeling/modifiers/generate/decimate.html"]


def test_read_docs_api_source_is_pinned_to_the_blender_version(monkeypatch, cached):
    _connect(monkeypatch, DECIMATE, blender_version="5.2.1")
    assert _read(query="bpy.types.DecimateModifier", source="api").startswith(
        "https://docs.blender.org/api/5.2/bpy.types.DecimateModifier.html#bpy.types.DecimateModifier\n")


def test_read_docs_trims_to_max_chars(monkeypatch, cached):
    _connect(monkeypatch, DECIMATE)
    text = _read(query="bpy.types.DecimateModifier", max_chars=1)
    assert len(text) < len(DECIMATE["manual_url"]) + 600 and "more characters" not in text


def test_read_docs_fails_soft_offline(monkeypatch, cached):
    _connect(monkeypatch, DECIMATE)

    def refuse(url, **kwargs):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(docs.httpx, "get", refuse)
    text = _read(query="bpy.types.DecimateModifier")
    assert "offline" in text and DECIMATE["manual_url"] in text


def test_read_docs_off_switch_never_requests(monkeypatch, cached):
    _connect(monkeypatch, DECIMATE)
    monkeypatch.setenv(docs.DOCS_OFFLINE_ENV, "1")
    text = _read(query="bpy.types.DecimateModifier")
    assert docs.DOCS_OFFLINE_ENV in text and DECIMATE["manual_url"] in text and cached == []


def test_read_docs_never_requests_another_host(monkeypatch, cached):
    elsewhere = dict(DECIMATE, manual_url="https://example.com/addon/manual.html#decimate")
    _connect(monkeypatch, elsewhere)
    text = _read(query="bpy.types.DecimateModifier")
    assert "docs.blender.org" in text and elsewhere["manual_url"] in text and cached == []


def test_a_redirect_to_another_host_is_not_followed(monkeypatch, cached):
    def redirect(url, **kwargs):
        cached.append(url)
        return httpx.Response(302, headers={"location": "https://example.com/"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(docs.httpx, "get", redirect)
    _connect(monkeypatch, DECIMATE)
    text = _read(query="bpy.types.DecimateModifier")
    assert "docs.blender.org" in text and len(cached) == 1


def test_a_redirect_within_the_docs_host_is_followed(monkeypatch, cached):
    def get(url, **kwargs):
        cached.append(url)
        if len(cached) == 1:
            return httpx.Response(301, headers={"location": "/manual/en/latest/x.html"}, request=httpx.Request("GET", url))
        return httpx.Response(200, text=PAGE, request=httpx.Request("GET", url))

    monkeypatch.setattr(docs.httpx, "get", get)
    _connect(monkeypatch, DECIMATE)
    text = _read(query="bpy.types.DecimateModifier")
    assert "Reduce the face count." in text and cached[1] == "https://docs.blender.org/manual/en/latest/x.html"


def test_read_docs_wants_an_exact_name(monkeypatch, cached):
    _connect(monkeypatch, SEARCH)
    text = _read(query="decimate")
    assert "not an exact API name" in text and "bpy.types.DecimateModifier" in text and cached == []
