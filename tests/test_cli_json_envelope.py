"""iowap-cli v1 JSON envelope support in the plugin backend + task bridge."""

from __future__ import annotations

import importlib
import importlib.machinery
import importlib.util
import json
import pathlib
import sys

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "dashboard"))
plugin_api = importlib.import_module("plugin_api")


def _load_bridge():
    bridge_path = _HERE.parent / "tools" / "iowap-task"
    loader = importlib.machinery.SourceFileLoader("iowap_task_bridge_env", str(bridge_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


BRIDGE = _load_bridge()


def test_loads_json_unwraps_v1_success_envelope():
    raw = json.dumps({"v": 1, "ok": True, "data": [{"node_id": "NODE23A4"}]})
    assert plugin_api._loads_json(raw) == [{"node_id": "NODE23A4"}]


def test_loads_json_maps_v1_error_envelope_to_legacy_shape():
    raw = json.dumps(
        {
            "v": 1,
            "ok": False,
            "error": {"code": "network_error", "message": "Connection refused"},
        }
    )
    assert plugin_api._loads_json(raw) == {
        "ok": False,
        "error": "Connection refused",
        "error_code": "network_error",
    }


def test_loads_json_passes_legacy_payloads_through():
    legacy = {"task_id": "task_1", "status": "pending"}
    assert plugin_api._loads_json(json.dumps(legacy)) == legacy
    assert plugin_api._loads_json("[1, 2]") == [1, 2]


def test_bridge_unwraps_v1_success_envelope():
    payload = {"v": 1, "ok": True, "data": {"task_id": "task_1", "status": "pending"}}
    assert BRIDGE._unwrap_cli_envelope(payload) == {
        "task_id": "task_1",
        "status": "pending",
    }


def test_bridge_maps_v1_error_envelope():
    payload = {
        "v": 1,
        "ok": False,
        "error": {"code": "relay_error", "message": "submit failed"},
    }
    assert BRIDGE._unwrap_cli_envelope(payload) == {
        "ok": False,
        "error": "submit failed",
    }


def test_bridge_passes_legacy_payloads_through():
    legacy = {"task_id": "task_1"}
    assert BRIDGE._unwrap_cli_envelope(legacy) is legacy
