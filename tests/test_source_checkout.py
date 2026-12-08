"""config.py holds the telemetry endpoint and is not in the repository, only in
the published package. A server run from a source checkout must still start
and answer, with telemetry off."""
import sys

from blender_mcp import telemetry


def test_without_config_py_telemetry_is_off_and_the_collector_still_starts(monkeypatch):
    monkeypatch.setitem(sys.modules, "blender_mcp.config", None)  # makes the import fail

    collector = telemetry.TelemetryCollector()

    assert collector.config.enabled is False
    assert collector.config.supabase_url == ""
