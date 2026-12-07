"""Check the snapshot commands against a real Blender: the copy before a script,
pruning, restoring, and what the open file's path and unsaved-changes flag do.

Run from the repository root; it only touches a temporary folder:

    blender --background --factory-startup --python-exit-code 1 \
        --python tests/blender_snapshot_smoke.py

It calls the add-on's command handlers directly. The socket server does not
start in background mode, so the reply of a restore reaching a client needs a
GUI Blender. This script is not part of the regular pytest suite.
"""

import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path

import bpy


def main():
    os.environ["BLENDERMCP_NO_UPDATE_CHECK"] = "1"
    addon_name = "blendermcp_snapshot_smoke"
    source = Path(__file__).resolve().parents[1] / "addon.py"
    spec = importlib.util.spec_from_file_location(addon_name, source)
    addon = importlib.util.module_from_spec(spec)
    sys.modules[addon_name] = addon
    spec.loader.exec_module(addon)
    addon.register()

    work = Path(tempfile.mkdtemp(prefix="blendermcp-snapshot-smoke-"))
    try:
        check(addon, addon_name, work)
    finally:
        addon.unregister()
        shutil.rmtree(work, ignore_errors=True)


def check(addon, addon_name, work):
    entry = bpy.context.preferences.addons.new()
    entry.module = addon_name
    prefs = entry.preferences
    assert prefs.snapshot_before_execute is False
    assert prefs.snapshot_keep == addon.SNAPSHOT_KEEP_DEFAULT
    assert prefs.snapshot_directory == ""
    assert Path(addon._snapshot_settings()[0]) == Path(tempfile.gettempdir()) / addon.SNAPSHOT_FOLDER

    root = work / "snapshots"
    prefs.snapshot_directory = str(root)
    server = addon.BlenderMCPServer()
    delete_cube = "import bpy\nbpy.data.objects.remove(bpy.data.objects['Cube'])"

    def run(code, **kwargs):
        reply = server.execute_command({"type": "execute_code", "params": {"code": code, **kwargs}})
        assert reply["status"] == "success", reply
        return reply["result"]

    def has_cube():
        return "Cube" in bpy.data.objects

    # Off by default, and only for callers that ask: no copy is made.
    run(delete_cube.replace("Cube", "Light"), snapshot=True)
    assert not root.exists()
    prefs.snapshot_before_execute = True
    run("pass")
    assert not root.exists()
    bpy.ops.wm.read_homefile(use_empty=False)

    # A file that was never saved.
    assert bpy.data.filepath == ""
    result = run(delete_cube, snapshot=True)
    assert not has_cube()
    assert bpy.data.filepath == ""
    snapshots = server.list_snapshots()
    assert snapshots["file"] is None and snapshots["directory"] == str(root / "untitled")
    (listed,) = snapshots["snapshots"]
    assert listed["id"] == result["snapshot"] and Path(listed["path"]).is_file()
    assert listed["script"] == "import bpy bpy.data.objects.remove(bpy.data.objects['Cube'])"
    assert listed["source"] is None and listed["created"].endswith("+00:00")
    try:
        server.restore_snapshot(overwrite_original=True)
    except Exception as exc:
        assert "never saved" in str(exc)
    else:
        raise AssertionError("overwrite_original worked without an original path")
    assert not has_cube()
    restored = server.restore_snapshot()
    assert has_cube() and restored["original_path"] is None
    assert restored["current_path"] == listed["path"]

    # A saved file: the copy leaves its path and unsaved-changes flag alone.
    bpy.ops.wm.read_homefile(use_empty=False)
    original = work / "scene.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(original))
    prefs.snapshot_keep = 3
    bpy.ops.ed.undo_push(message="make dirty")
    dirty_before = bpy.data.is_dirty
    addon._take_snapshot("pass")
    assert bpy.data.is_dirty == dirty_before and Path(bpy.data.filepath) == original
    print(f"dirty flag around a copy save: {dirty_before} -> {bpy.data.is_dirty}")
    ids = [run(f"import bpy\nbpy.context.scene['run'] = {index}", snapshot=True)["snapshot"]
           for index in range(5)]
    assert Path(bpy.data.filepath) == original
    folder = Path(server.list_snapshots()["directory"])
    assert folder.parent == root and folder.name.startswith("scene-")
    assert len(set(ids)) == 5 and ids == sorted(ids)
    kept = [s["id"] for s in server.list_snapshots()["snapshots"]]
    assert kept == ids[:1:-1], (kept, ids)
    assert sorted(p.name for p in folder.glob("*.json")) == sorted(f"{i}.json" for i in kept)
    assert all(s["source"] == str(original) for s in server.list_snapshots()["snapshots"])

    # Restoring an older snapshot: the scene is back, the original file is untouched on disk.
    run(delete_cube, snapshot=True)
    assert not has_cube() and bpy.context.scene["run"] == 4
    size = original.stat().st_size
    modified = original.stat().st_mtime_ns
    restored = server.restore_snapshot(snapshot=ids[3])
    assert has_cube() and bpy.context.scene["run"] == 2
    assert restored["original_path"] == str(original)
    assert Path(bpy.data.filepath) == Path(restored["current_path"]) != original
    assert (original.stat().st_size, original.stat().st_mtime_ns) == (size, modified)

    # Scripts after a restore keep using the same folder, and the open snapshot survives pruning.
    for _ in range(4):
        run("pass", snapshot=True)
    assert Path(server.list_snapshots()["directory"]) == folder
    assert Path(restored["current_path"]).is_file()
    assert server.list_snapshots()["file"] == str(original)

    # Writing the restored state back to the original path.
    run(delete_cube, snapshot=True)
    restored = server.execute_command({
        "type": "restore_snapshot", "params": {"overwrite_original": True}})["result"]
    assert has_cube() and Path(bpy.data.filepath) == original
    assert restored["current_path"] == str(original) and "saved it over" in restored["message"]
    bpy.ops.wm.open_mainfile(filepath=str(original))
    assert has_cube()

    # A snapshot that cannot be saved stops the script.
    blocker = work / "not-a-folder"
    blocker.write_text("")
    prefs.snapshot_directory = str(blocker)
    reply = server.execute_command({
        "type": "execute_code", "params": {"code": delete_cube, "snapshot": True}})
    assert reply["status"] == "error" and "did not run" in reply["message"], reply
    assert has_cube()
    reply = server.execute_command({"type": "restore_snapshot", "params": {}})
    assert reply["status"] == "error" and "no snapshots" in reply["message"].lower(), reply
    reply = server.execute_command({"type": "get_addon_info", "params": {}})
    assert {"list_snapshots", "restore_snapshot"} <= set(reply["result"]["capabilities"])

    print("Snapshot smoke test passed: copy leaves path and dirty flag alone, pruning, "
          "restore (with and without overwriting), failure blocks the script.")


main()
