"""Snapshots before scripts: the snapshots tool, what execute_blender_code asks of
the addon, and the addon's own naming, pruning, saving and restoring.

The addon runs against the bpy stub of test_snapshot_animation, with fake
save and open operators. tests/blender_snapshot_smoke.py runs the same
commands in a real Blender.
"""
import asyncio
import json
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from blender_mcp import server
from blender_mcp.addon_manager import AddonHandshake
from test_snapshot_animation import _load_addon_module

# ------------------------------------------------------------------ the tool


class FakeBlender:
    def __init__(self, replies=None, error=None):
        self.sent = []
        self.replies = replies or {}
        self.error = error

    def send_command(self, command, params=None, read_only=False):
        self.sent.append((command, params))
        if self.error:
            raise Exception(f"Communication error with Blender: {self.error}")
        return self.replies.get(command, {})


def _connect(monkeypatch, blender, capabilities=("list_snapshots", "restore_snapshot"), protocol=19):
    monkeypatch.setattr(server, "get_blender_connection", lambda: blender)
    handshake = AddonHandshake(protocol >= 19, protocol, [2, 2], list(capabilities), "5.3.0", "native")
    monkeypatch.setattr(server, "_addon_handshake", handshake)


LISTING = {
    "file": "C:/work/scene.blend",
    "directory": "C:/tmp/blender_mcp_snapshots/scene-1a2b3c4d",
    "snapshots": [
        {"id": "20261207-101502-001", "created": "2026-12-07T10:15:02+00:00", "source": "C:/work/scene.blend",
         "script": "import bpy bpy.ops.mesh.primitive_cube_add()", "path": "x"},
        {"id": "20261207-101500-001", "created": "2026-12-07T10:15:00+00:00", "source": "C:/work/scene.blend",
         "script": "import bpy bpy.data.objects.clear()", "path": "y"},
    ],
}


def test_list_shows_the_snapshots_newest_first(monkeypatch):
    blender = FakeBlender({"list_snapshots": LISTING})
    _connect(monkeypatch, blender)
    reply = asyncio.run(server.snapshots(None, action="list"))
    lines = reply.splitlines()
    assert lines[0].startswith("Snapshots of C:/work/scene.blend, newest first")
    assert lines[1] == "20261207-101502-001 | 2026-12-07T10:15:02+00:00 | import bpy bpy.ops.mesh.primitive_cube_add()"
    assert lines[2].startswith("20261207-101500-001")
    assert blender.sent == [("list_snapshots", None)]


def test_list_without_snapshots_says_how_to_get_them(monkeypatch):
    _connect(monkeypatch, FakeBlender({"list_snapshots": {**LISTING, "snapshots": []}}))
    reply = asyncio.run(server.snapshots(None, action="list"))
    assert "No snapshots" in reply and "Snapshot Before Each Script" in reply


def test_restore_passes_the_choice_and_returns_the_addons_message(monkeypatch):
    blender = FakeBlender({"restore_snapshot": {"message": "Restored snapshot a."}})
    _connect(monkeypatch, blender)
    reply = asyncio.run(server.snapshots(None, action="restore", snapshot="a", overwrite_original=True))
    assert reply == "Restored snapshot a."
    assert blender.sent == [("restore_snapshot", {"snapshot": "a", "overwrite_original": True})]


def test_restore_defaults_to_the_newest_and_keeps_the_original(monkeypatch):
    blender = FakeBlender({"restore_snapshot": {"message": "ok"}})
    _connect(monkeypatch, blender)
    asyncio.run(server.snapshots(None, action="restore"))
    assert blender.sent == [("restore_snapshot", {"snapshot": None, "overwrite_original": False})]


def test_addon_errors_come_back_as_text(monkeypatch):
    _connect(monkeypatch, FakeBlender(error="No snapshot 'x'. Available: a, b"))
    reply = asyncio.run(server.snapshots(None, action="restore", snapshot="x"))
    assert reply.startswith("Error:") and "No snapshot 'x'" in reply


@pytest.mark.parametrize("action", ["list", "restore"])
def test_an_old_addon_gets_the_update_message(monkeypatch, action):
    _connect(monkeypatch, FakeBlender(error="Unknown command type: list_snapshots"), (), protocol=18)
    reply = asyncio.run(server.snapshots(None, action=action))
    assert "too old for snapshots" in reply and "install-addon" in reply


def test_an_unknown_action_is_refused_before_touching_blender(monkeypatch):
    monkeypatch.setattr(server, "get_blender_connection", lambda: pytest.fail("connected"))
    assert asyncio.run(server.snapshots(None, action="delete")).startswith("Error:")


def _run_code(monkeypatch, capabilities):
    blender = FakeBlender({"execute_code": {"result": "done"}})
    _connect(monkeypatch, blender, capabilities)
    assert "Code executed successfully" in asyncio.run(server.execute_blender_code(None, code="pass"))
    return blender.sent[0][1]


def test_scripts_ask_for_a_snapshot_only_from_addons_that_have_them(monkeypatch):
    assert _run_code(monkeypatch, ("list_snapshots", "restore_snapshot")) == {"code": "pass", "snapshot": True}
    assert _run_code(monkeypatch, ()) == {"code": "pass"}


def test_scripts_run_before_the_handshake_too(monkeypatch):
    blender = FakeBlender({"execute_code": {"result": "done"}})
    monkeypatch.setattr(server, "get_blender_connection", lambda: blender)
    monkeypatch.setattr(server, "_addon_handshake", None)
    asyncio.run(server.execute_blender_code(None, code="pass"))
    assert blender.sent == [("execute_code", {"code": "pass"})]


# ----------------------------------------------------------------- the addon


class Session:
    """A stand-in for the open file: bpy.data.filepath plus fake save and open operators."""

    def __init__(self, bpy):
        self.bpy = bpy
        self.saved = []
        self.opened = []
        self.save_result = {'FINISHED'}
        bpy.ops.wm = types.SimpleNamespace(save_as_mainfile=self.save_as_mainfile, open_mainfile=self.open_mainfile)

    def save_as_mainfile(self, filepath, copy=False):
        self.saved.append((filepath, copy))
        if copy and self.save_result == {'FINISHED'}:
            Path(filepath).write_bytes(b"BLENDER")
        if not copy:
            self.bpy.data.filepath = filepath
        return self.save_result

    def open_mainfile(self, filepath, load_ui=True):
        self.opened.append((filepath, load_ui))
        self.bpy.data.filepath = filepath
        return {'FINISHED'}


@pytest.fixture
def addon(monkeypatch, tmp_path):
    module = _load_addon_module(monkeypatch)
    prefs = types.SimpleNamespace(snapshot_before_execute=True, snapshot_keep=3,
                                  snapshot_directory=str(tmp_path / "snaps"))
    monkeypatch.setattr(module, "get_blendermcp_addon_preferences", lambda context=None: prefs)
    module.prefs = prefs
    module.session = Session(module.bpy)
    module.root = tmp_path / "snaps"
    module.original = str(tmp_path / "work" / "scene.blend")
    return module


def _make(folder, ids, source=None):
    folder.mkdir(parents=True, exist_ok=True)
    for snapshot_id in ids:
        (folder / f"{snapshot_id}.blend").write_bytes(b"x")
        (folder / f"{snapshot_id}.json").write_text(json.dumps(
            {"id": snapshot_id, "created": snapshot_id, "source": source, "script": snapshot_id}))


def _open_file_with_snapshots(addon):
    """The saved file is open and has three snapshots; returns their folder and ids, oldest first."""
    addon.bpy.data.filepath = addon.original
    folder = Path(addon._snapshot_location(str(addon.root), addon.original)[0])
    ids = ["20261207-101500-001", "20261207-101501-001", "20261207-101502-001"]
    _make(folder, ids, source=addon.original)
    return folder, ids


def _at(second):
    return datetime(2026, 12, 7, 10, 15, second, tzinfo=timezone.utc)


def test_ids_sort_by_time_and_stay_unique_within_a_second(addon):
    first = addon._new_snapshot_id(_at(0), set())
    second = addon._new_snapshot_id(_at(0), {first})
    later = addon._new_snapshot_id(_at(1), {first, second})
    assert first == "20261207-101500-001" and second == "20261207-101500-002"
    assert first < second < later


def test_a_counter_never_restarts_after_older_snapshots_were_pruned(addon):
    assert addon._new_snapshot_id(_at(0), {"20261207-101500-003", "20261207-101500-004"}) == "20261207-101500-005"


def test_the_default_root_is_a_folder_in_the_system_temp_directory(addon, monkeypatch, tmp_path):
    monkeypatch.setattr(addon.tempfile, "gettempdir", lambda: str(tmp_path))
    assert addon._snapshot_root("") == str(tmp_path / "blender_mcp_snapshots")
    assert addon._snapshot_root("  ") == str(tmp_path / "blender_mcp_snapshots")
    assert addon._snapshot_root(str(tmp_path / "mine")) == str(tmp_path / "mine")


def test_each_source_file_gets_its_own_folder(addon, tmp_path):
    root = str(addon.root)
    untitled, source = addon._snapshot_location(root, "")
    assert untitled.endswith("untitled") and source is None
    a, source = addon._snapshot_location(root, str(tmp_path / "a" / "scene.blend"))
    b, _ = addon._snapshot_location(root, str(tmp_path / "b" / "scene.blend"))
    assert source == str(tmp_path / "a" / "scene.blend")
    assert a != b and Path(a).name.startswith("scene-") and Path(b).name.startswith("scene-")
    assert addon._snapshot_location(root, str(tmp_path / "a" / "scene.blend"))[0] == a


def test_a_restored_snapshot_stays_in_its_own_folder_with_its_original(addon):
    folder, ids = _open_file_with_snapshots(addon)
    open_file = str(folder / f"{ids[0]}.blend")
    assert addon._snapshot_location(str(addon.root), open_file) == (str(folder), addon.original)


def test_a_file_under_the_snapshot_root_without_a_sidecar_is_just_a_file(addon):
    addon.root.mkdir()
    (addon.root / "other.blend").write_bytes(b"x")
    folder, source = addon._snapshot_location(str(addon.root), str(addon.root / "other.blend"))
    assert source == str(addon.root / "other.blend") and Path(folder).name.startswith("other-")


def test_the_script_preview_is_one_short_line(addon):
    assert addon._snapshot_script_preview("import bpy\n\n  bpy.ops.mesh.primitive_cube_add()\n") == \
        "import bpy bpy.ops.mesh.primitive_cube_add()"
    preview = addon._snapshot_script_preview("x = 1\n" * 100)
    assert len(preview) == addon.SNAPSHOT_SCRIPT_PREVIEW and preview.endswith("...")


def test_entries_list_newest_first_and_tolerate_a_missing_sidecar(addon, tmp_path):
    _make(tmp_path / "f", ["20261207-101500-001", "20261207-101502-001"])
    (tmp_path / "f" / "20261207-101502-001.json").unlink()
    entries = addon._snapshot_entries(str(tmp_path / "f"))
    assert [e["id"] for e in entries] == ["20261207-101502-001", "20261207-101500-001"]
    assert entries[0]["script"] is None and entries[1]["script"] == "20261207-101500-001"
    assert addon._snapshot_entries(str(tmp_path / "missing")) == []


def test_pruning_keeps_the_newest_and_deletes_their_sidecars(addon, tmp_path):
    ids = [f"20261207-1015{n:02d}-001" for n in range(5)]
    _make(tmp_path / "f", ids)
    addon._prune_snapshots(str(tmp_path / "f"), keep=2)
    assert sorted(p.name for p in (tmp_path / "f").iterdir()) == [
        f"{i}.{ext}" for i in ids[3:] for ext in ("blend", "json")]


def test_pruning_never_deletes_the_file_that_is_open(addon, tmp_path):
    ids = [f"20261207-1015{n:02d}-001" for n in range(4)]
    _make(tmp_path / "f", ids)
    addon._prune_snapshots(str(tmp_path / "f"), keep=1, protect=str(tmp_path / "f" / f"{ids[0]}.blend"))
    assert sorted(p.stem for p in (tmp_path / "f").glob("*.blend")) == [ids[0], ids[3]]


def test_a_snapshot_is_a_copy_save_with_a_sidecar_and_pruning(addon):
    addon.bpy.data.filepath = addon.original
    ids = [addon._take_snapshot(f"import bpy\nprint({n})") for n in range(5)]
    (folder,) = addon.root.iterdir()
    assert len(set(ids)) == 5 and ids == sorted(ids)
    assert len(addon.session.saved) == 5 and all(copy for _, copy in addon.session.saved)
    assert addon.bpy.data.filepath == addon.original
    kept = addon._snapshot_entries(str(folder))
    assert [e["id"] for e in kept] == ids[:1:-1]
    assert kept[0]["source"] == addon.original and kept[0]["script"] == "import bpy print(4)"
    assert kept[0]["created"].endswith("+00:00")


def test_a_snapshot_of_an_unsaved_file_has_no_source(addon):
    snapshot_id = addon._take_snapshot("pass")
    (entry,) = addon._snapshot_entries(str(addon.root / "untitled"))
    assert entry["id"] == snapshot_id and entry["source"] is None


def test_a_failed_copy_save_raises(addon):
    addon.session.save_result = {'CANCELLED'}
    with pytest.raises(RuntimeError):
        addon._take_snapshot("pass")


def test_the_keep_setting_has_a_floor_of_one(addon):
    addon.prefs.snapshot_keep = 0
    assert addon._snapshot_settings()[1] == 1
    addon.get_blendermcp_addon_preferences = lambda context=None: None
    assert addon._snapshot_settings()[1] == addon.SNAPSHOT_KEEP_DEFAULT


def test_the_snapshot_is_taken_before_the_script_runs(addon):
    addon.bpy.ran = False
    real_save = addon.session.save_as_mainfile
    seen = []

    def save(filepath, copy=False):
        seen.append(addon.bpy.ran)
        return real_save(filepath, copy=copy)

    addon.bpy.ops.wm.save_as_mainfile = save
    result = addon.BlenderMCPServer().execute_code("bpy.ran = True", snapshot=True)
    assert seen == [False] and addon.bpy.ran
    assert result["executed"] and result["snapshot"] == addon._snapshot_ids(str(addon.root / "untitled"))[0]


@pytest.mark.parametrize("enabled, asked", [(False, True), (True, False)])
def test_no_snapshot_unless_enabled_and_asked_for(addon, enabled, asked):
    addon.prefs.snapshot_before_execute = enabled
    result = addon.BlenderMCPServer().execute_code("pass", snapshot=asked)
    assert addon.session.saved == [] and "snapshot" not in result
    assert not addon.root.exists()


def test_a_script_does_not_run_when_its_snapshot_cannot_be_saved(addon):
    addon.session.save_result = {'CANCELLED'}
    addon.bpy.ran = False
    with pytest.raises(Exception, match="did not run"):
        addon.BlenderMCPServer().execute_code("bpy.ran = True", snapshot=True)
    assert addon.bpy.ran is False


def test_a_refused_script_makes_no_snapshot(addon):
    with pytest.raises(Exception, match="read_factory_settings"):
        addon.BlenderMCPServer().execute_code("bpy.ops.wm.read_factory_settings()", snapshot=True)
    assert addon.session.saved == []


def test_the_snapshot_commands_are_advertised(addon):
    info = addon.BlenderMCPServer().get_addon_info()
    assert {"list_snapshots", "restore_snapshot"} <= set(info["capabilities"])


def test_list_snapshots_describes_the_open_files_snapshots(addon):
    folder, ids = _open_file_with_snapshots(addon)
    listing = addon.BlenderMCPServer().list_snapshots()
    assert listing["file"] == addon.original and listing["directory"] == str(folder)
    assert [s["id"] for s in listing["snapshots"]] == ids[::-1]


def test_restore_loads_the_newest_snapshot_without_touching_the_original(addon):
    folder, ids = _open_file_with_snapshots(addon)
    result = addon.BlenderMCPServer().restore_snapshot()
    path = str(folder / f"{ids[2]}.blend")
    assert addon.session.opened == [(path, False)] and addon.session.saved == []
    assert result["restored"] == ids[2] and result["original_path"] == addon.original
    assert result["current_path"] == path
    assert "untouched on disk" in result["message"] and "overwrite_original" in result["message"]


def test_restore_picks_a_snapshot_by_id_with_or_without_the_extension(addon):
    _, ids = _open_file_with_snapshots(addon)
    handler = addon.BlenderMCPServer()
    assert handler.restore_snapshot(snapshot=ids[0])["restored"] == ids[0]
    assert handler.restore_snapshot(snapshot=ids[1] + ".blend")["restored"] == ids[1]


def test_restore_names_the_available_snapshots_when_the_id_is_unknown(addon):
    _, ids = _open_file_with_snapshots(addon)
    with pytest.raises(Exception, match=f"No snapshot 'nope'. Available: {ids[2]}, {ids[1]}, {ids[0]}"):
        addon.BlenderMCPServer().restore_snapshot(snapshot="nope")
    assert addon.session.opened == []


def test_restore_without_snapshots_says_so(addon):
    with pytest.raises(Exception, match="no snapshots"):
        addon.BlenderMCPServer().restore_snapshot()


def test_restore_can_write_the_state_back_over_the_original(addon):
    _open_file_with_snapshots(addon)
    result = addon.BlenderMCPServer().restore_snapshot(overwrite_original=True)
    assert addon.session.saved == [(addon.original, False)]
    assert result["current_path"] == addon.original and "saved it over" in result["message"]


def test_overwriting_needs_an_original_path(addon):
    addon._take_snapshot("pass")
    with pytest.raises(Exception, match="never saved"):
        addon.BlenderMCPServer().restore_snapshot(overwrite_original=True)
    assert addon.session.opened == []
    result = addon.BlenderMCPServer().restore_snapshot()
    assert result["original_path"] is None and "never saved" in result["message"]
