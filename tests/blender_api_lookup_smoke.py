"""Check the add-on's API lookup against the real RNA of the running Blender.

Run from the repository root:

    blender --background --factory-startup --python-exit-code 1 \
        --python tests/blender_api_lookup_smoke.py

It loads addon.py without starting a network listener and calls bpy_api_lookup
directly. This script is not part of the regular pytest suite.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

import bpy


def main():
    os.environ["BLENDERMCP_NO_UPDATE_CHECK"] = "1"
    source = Path(__file__).resolve().parents[1] / "addon.py"
    spec = importlib.util.spec_from_file_location("blendermcp_lookup_smoke", source)
    addon = importlib.util.module_from_spec(spec)
    sys.modules["blendermcp_lookup_smoke"] = addon
    spec.loader.exec_module(addon)
    lookup = addon.BlenderMCPServer.__new__(addon.BlenderMCPServer).bpy_api_lookup

    bevel = lookup("bpy.ops.mesh.bevel")
    parameters = {p["identifier"]: p for p in bevel["parameters"]}
    assert bevel["kind"] == "operator" and {"offset", "segments"} <= set(parameters), bevel
    assert parameters["segments"]["type"] == "INT" and "default" in parameters["segments"]
    assert isinstance(bevel["poll"], bool)
    assert bevel["manual_url"].startswith("https://docs.blender.org/manual/"), bevel["manual_url"]

    decimate = lookup("bpy.types.DecimateModifier")
    properties = {p["identifier"]: p for p in decimate["properties"]}
    assert decimate["kind"] == "type" and "COLLAPSE" in properties["decimate_type"]["enum_items"]
    assert "modeling/modifiers/generate/decimate" in decimate["manual_url"], decimate["manual_url"]

    member = lookup("bpy.types.Mesh.loop_triangles")
    assert member["kind"] == "property" and member["is_readonly"], member
    noise = lookup("ShaderNodeTexNoise")
    assert noise["kind"] == "type", noise

    found = lookup("decimate")
    names = [m["name"] for m in found["matches"]]
    assert found["kind"] == "search" and "bpy.types.DecimateModifier" in names, names
    page = lookup("decimate", limit=2, offset=2)
    assert len(page["matches"]) == 2 and page["total"] == found["total"], page
    assert page["matches"][0]["name"] == lookup("decimate", limit=4)["matches"][2]["name"]

    unknown = lookup("bpy.ops.mesh.bevl")
    assert unknown["kind"] == "search" and unknown["nearest"], unknown
    assert unknown["matches"][0]["name"] == "bpy.ops.mesh.bevel", unknown["matches"]

    print("API_LOOKUP_SMOKE " + json.dumps({
        "blender": bpy.app.version_string,
        "search_hits_for_decimate": found["total"],
        "bevel_manual_url": bevel["manual_url"],
        "passed": True,
    }))


if __name__ == "__main__":
    main()
