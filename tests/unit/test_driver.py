"""Tests for proxmox_fleet.driver — run_custom_phase() and helpers.

RunnerExecutor is monkeypatched with a ScriptedExecutor so no ansible-runner is
required for unit tests. The state JSON output is verified via dump_for_ansible().
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest
import yaml

import proxmox_fleet.driver as driver_mod
from proxmox_fleet import scan_notifications as scan_notif
from proxmox_fleet.driver import (
    _deep_merge,
    _merge_state,
    run_custom_phase,
    run_fleet,
    run_node_phase,
    run_notify_phase,
)
from proxmox_fleet.flows.vm import VmFlowOutcome
from proxmox_fleet.housekeeping_checkpoint import CheckpointStore, GuestKey
from proxmox_fleet.inventory import VmSpec
from proxmox_fleet.log_plugins import LogCatalogueError
from proxmox_fleet.models.log_plugins import GuestLogOverride
from proxmox_fleet.models.settings import GlobalSettings
from proxmox_fleet.models.state import (
    DiskUsageEntry,
    DiskUsageInsight,
    FleetState,
    WarningEntry,
)
from proxmox_fleet.runner import PrimitiveResult
from tests.unit.test_housekeeping import CacheSpec, Guest, LokiStub, _base, _cache_dir, _compliant, _measure


def _ok(stdout: str = "", changed: bool = True, facts: Optional[Dict[str, Any]] = None) -> PrimitiveResult:
    return PrimitiveResult(rc=0, changed=changed, stdout=stdout, facts=facts or {})


def _fail(rc: int = 1) -> PrimitiveResult:
    return PrimitiveResult(rc=rc, failed=True, stderr="boom")


class ScriptedExecutor:
    """Fake executor injected by tests."""

    def __init__(
        self,
        script: Optional[Dict[str, List[PrimitiveResult]]] = None,
        default: Optional[PrimitiveResult] = None,
    ) -> None:
        self.host = "test-host"
        self.script: Dict[str, List[PrimitiveResult]] = {k: list(v) for k, v in (script or {}).items()}
        self.default = default if default is not None else _ok()
        self.commands: List[str] = []
        self.reboots = 0

    def _resp(self, command: str) -> PrimitiveResult:
        for key, queue in self.script.items():
            if key in command and queue:
                return queue.pop(0)
        return self.default

    def run_shell(self, command: str, **opts: Any) -> PrimitiveResult:
        self.commands.append(command)
        return self._resp(command)

    def run_local(self, command: str) -> PrimitiveResult:
        return _ok()

    def reboot(self, **kw: Any) -> PrimitiveResult:
        self.reboots += 1
        return _ok()

    def node_post_upgrade(
        self,
        *,
        nvidia_host: bool = False,
        after_reboot: bool = False,
    ) -> PrimitiveResult:
        self.commands.append(
            f"node_post_upgrade nvidia_host={nvidia_host} after_reboot={after_reboot}"
        )
        return self._resp("vmlinuz")


@pytest.fixture()
def inventory_path(tmp_path: Path) -> str:
    p = tmp_path / "hosts.ini"
    p.write_text("[custom_hosts]\n")  # empty, populated per test
    return str(p)


def _write_inventory(tmp_path: Path, lines: str) -> str:
    p = tmp_path / "hosts.ini"
    p.write_text(f"[custom_hosts]\n{lines}\n")
    return str(p)


def _write_config(tmp_path: Path, name: str, data: dict) -> None:
    d = tmp_path / "configs"
    d.mkdir(exist_ok=True)
    (d / f"{name}.yml").write_text(yaml.dump(data))


def _settings(tmp_path: Path, **kw: Any) -> GlobalSettings:
    return GlobalSettings(configs_dir=str(tmp_path / "configs"), **kw)


# --- _deep_merge helper -------------------------------------------------------


def test_deep_merge_simple():
    assert _deep_merge({"a": 1}, {"b": 2}) == {"a": 1, "b": 2}


def test_deep_merge_override():
    assert _deep_merge({"a": 1}, {"a": 2}) == {"a": 2}


def test_deep_merge_nested_dicts():
    base = {"hc": {"type": "none", "slug": "old"}}
    override = {"hc": {"type": "kuma"}}
    result = _deep_merge(base, override)
    assert result["hc"]["type"] == "kuma"
    assert result["hc"]["slug"] == "old"


def test_deep_merge_list_replaces():
    base = {"steps": [1, 2, 3]}
    override = {"steps": [4, 5]}
    assert _deep_merge(base, override)["steps"] == [4, 5]


# --- run_custom_phase — dep order abort ---------------------------------------


def test_dep_order_abort_on_problems(tmp_path, monkeypatch):
    inv = _write_inventory(
        tmp_path,
        "app-01 ansible_host=10.0.0.1 custom_config=app\ndb-01 ansible_host=10.0.0.2 custom_config=db",
    )
    # host_vars says app-01 depends_on db-01, but db-01 is AFTER app-01 → error.
    hv = tmp_path / "host_vars"
    hv.mkdir()
    (hv / "app-01.yml").write_text("depends_on:\n  - db-01\n")

    settings = GlobalSettings(
        configs_dir=str(tmp_path / "configs"),
        host_vars_dir=str(hv),
    )
    with pytest.raises(SystemExit) as exc:
        run_custom_phase(settings=settings, inventory_path=inv)
    assert exc.value.code == 1


# --- run_custom_phase — happy path -------------------------------------------


def test_normal_run_writes_state_json(tmp_path, monkeypatch):
    inv = _write_inventory(tmp_path, "gitea ansible_host=10.0.0.1 custom_config=gitea")
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "version_command": "ver",
            "update_steps": [{"name": "upgrade", "command": "do-upgrade"}],
            "changed_when": {"type": "version"},
            "health_check": {"type": "none"},
        },
    )
    settings = _settings(tmp_path)

    executor = ScriptedExecutor({"ver": [_ok("1.0"), _ok("1.1")]})
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: executor)

    state_path = tmp_path / "out.json"
    state = run_custom_phase(
        settings=settings,
        inventory_path=inv,
        state_output_path=str(state_path),
    )

    assert state.changed is True
    assert state.failed is False
    assert len(state.custom) == 1
    assert "Updated" in state.custom[0].app

    # Verify JSON file exists with fleet_* keys.
    raw = json.loads(state_path.read_text())
    assert "fleet_custom_data" in raw
    assert raw["fleet_changed"] is True


def test_empty_custom_hosts_produces_empty_state(tmp_path, monkeypatch):
    inv = _write_inventory(tmp_path, "")  # empty group
    settings = _settings(tmp_path)
    state_path = tmp_path / "out.json"
    state = run_custom_phase(settings=settings, inventory_path=inv, state_output_path=str(state_path))
    assert state.custom == []
    assert state.changed is False


def test_dry_run_flag_propagated(tmp_path, monkeypatch):
    inv = _write_inventory(tmp_path, "gitea ansible_host=10.0.0.1 custom_config=gitea")
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "version_command": "ver",
            "update_steps": [{"name": "upgrade", "command": "do-upgrade"}],
            "changed_when": {"type": "version"},
            "health_check": {"type": "none"},
        },
    )
    settings = _settings(tmp_path, fleet_dry_run=True)

    executor = ScriptedExecutor({"ver": [_ok("1.0")]})
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: executor)

    state = run_custom_phase(settings=settings, inventory_path=inv, state_output_path=str(tmp_path / "out.json"))
    # dry-run: only version command ran, update step did not.
    assert "do-upgrade" not in executor.commands
    assert "dry-run" in state.custom[0].app


def test_extra_vars_fleet_dry_run_propagated(tmp_path, monkeypatch):
    inv = _write_inventory(tmp_path, "gitea ansible_host=10.0.0.1 custom_config=gitea")
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "version_command": "ver",
            "update_steps": [{"name": "upgrade", "command": "do-upgrade"}],
            "changed_when": {"type": "version"},
            "health_check": {"type": "none"},
        },
    )
    settings = _settings(tmp_path)

    executor = ScriptedExecutor({"ver": [_ok("1.0")]})
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: executor)

    state = run_custom_phase(
        settings=settings,
        inventory_path=inv,
        extra_vars={"fleet_dry_run": "true"},
        state_output_path=str(tmp_path / "out.json"),
    )
    assert "dry-run" in state.custom[0].app


def test_extra_vars_false_string_is_not_truthy(tmp_path, monkeypatch):
    """-e fleet_dry_run=false arrives as the string 'false' — it must NOT put
    the phase in dry-run (bool('false') is True; _truthy must not be)."""
    inv = _write_inventory(tmp_path, "gitea ansible_host=10.0.0.1 custom_config=gitea")
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "version_command": "ver",
            "update_steps": [{"name": "upgrade", "command": "do-upgrade"}],
            "changed_when": {"type": "version"},
            "health_check": {"type": "none"},
        },
    )
    settings = _settings(tmp_path)

    executor = ScriptedExecutor({"ver": [_ok("1.0"), _ok("1.1")]})
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: executor)

    state = run_custom_phase(
        settings=settings,
        inventory_path=inv,
        extra_vars={"fleet_dry_run": "false", "custom_dry_run": "no", "force_window": "0"},
        state_output_path=str(tmp_path / "out.json"),
    )
    # Real run: the update step executed, status is not dry-run.
    assert "do-upgrade" in executor.commands
    assert "dry-run" not in state.custom[0].app


def test_check_puts_custom_phase_in_dry_run(tmp_path, monkeypatch):
    """check=True must imply dry-run (run_shell primitives have check_mode: false,
    so without this the custom phase would execute real update steps)."""
    inv = _write_inventory(tmp_path, "gitea ansible_host=10.0.0.1 custom_config=gitea")
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "version_command": "ver",
            "update_steps": [{"name": "upgrade", "command": "do-upgrade"}],
            "changed_when": {"type": "version"},
            "health_check": {"type": "none"},
        },
    )
    settings = _settings(tmp_path)

    executor = ScriptedExecutor({"ver": [_ok("1.0")]})
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: executor)

    state = run_custom_phase(
        settings=settings, inventory_path=inv, check=True, state_output_path=str(tmp_path / "out.json")
    )
    assert "do-upgrade" not in executor.commands
    assert "dry-run" in state.custom[0].app


def test_failed_host_recorded_in_state(tmp_path, monkeypatch):
    inv = _write_inventory(tmp_path, "gitea ansible_host=10.0.0.1 custom_config=gitea")
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "version_command": "ver",
            "update_steps": [{"name": "fail-step", "command": "bad-cmd"}],
            "changed_when": {"type": "version"},
            "health_check": {"type": "none"},
        },
    )
    settings = _settings(tmp_path)

    executor = ScriptedExecutor(
        {
            "ver": [_ok("1.0")],
            "bad-cmd": [_fail()],
        }
    )
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: executor)

    state = run_custom_phase(settings=settings, inventory_path=inv, state_output_path=str(tmp_path / "out.json"))
    assert state.failed is True
    assert state.custom[0].app == "FAILED"
    assert len(state.errors) == 1


def test_window_skip_outside_window(tmp_path, monkeypatch):
    inv = _write_inventory(tmp_path, "gitea ansible_host=10.0.0.1 custom_config=gitea")
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "update_steps": [{"name": "upgrade", "command": "do-upgrade"}],
            "health_check": {"type": "none"},
        },
    )
    # Set maintenance_window in host_vars.
    hv = tmp_path / "host_vars"
    hv.mkdir()
    (hv / "gitea.yml").write_text("maintenance_window:\n  days: [Sat]\n  start: '02:00'\n  end: '04:00'\n  tz: UTC\n")
    settings = GlobalSettings(
        configs_dir=str(tmp_path / "configs"),
        host_vars_dir=str(hv),
    )

    executor = ScriptedExecutor()
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: executor)

    # Use a fixed "now" that is outside the Saturday window (it's a Monday).
    from datetime import datetime, timezone

    monday_noon = datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc)  # Monday
    monkeypatch.setattr(
        "proxmox_fleet.window.datetime",
        type(
            "FakeDT",
            (),
            {
                "now": staticmethod(lambda **kw: monday_noon),
            },
        ),
    )

    state = run_custom_phase(settings=settings, inventory_path=inv, state_output_path=str(tmp_path / "out.json"))
    # Host was skipped → no record, no commands run.
    assert state.custom == []
    assert executor.commands == []


# --- run_node_phase helpers ---------------------------------------------------

APT_UPGRADED = "3 upgraded, 0 newly installed, 0 to remove.\n"
APT_NOOP = "0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
NOT_MANAGER = _ok(stdout="1\n", changed=False)  # pct list grep → not manager
NO_REBOOT = _ok(
    changed=False,
    facts={
        "diagnostics_version": 2,
        "running_kernel_rc": 0,
        "running_kernel": "6.8.12-8-pve",
        "latest_kernel_rc": 0,
        "latest_kernel": "6.8.12-8-pve",
        "target_kernel_rc": 0,
        "target_kernel": "6.8.12-8-pve",
        "target_kernel_source": "automatic",
        "reboot_required_exists": False,
        "reboot_required_packages": "",
        "nvidia_checked": False,
    },
)


def _node_inventory(tmp_path: Path, node_lines: str) -> str:
    p = tmp_path / "hosts.ini"
    p.write_text(f"[proxmox_nodes]\n{node_lines}\n")
    return str(p)


def _node_settings(**kw) -> GlobalSettings:
    return GlobalSettings(manager_lxc_id="121", node_apt_retry_delay=0, **kw)


class ScriptedNodeExecutor(ScriptedExecutor):
    """ScriptedExecutor that also handles reboot() calls."""

    def snapshot(self, *a, **kw):
        raise AssertionError("snapshot should not be called for node phase")


def _make_node_executor(script=None):
    """Return an executor that answers the standard node-update command sequence."""
    base = {
        "pct list": [NOT_MANAGER],
        "dist-upgrade": [_ok(stdout=APT_NOOP)],
        "vmlinuz": [NO_REBOOT],
    }
    if script:
        base.update(script)
    return ScriptedNodeExecutor(base)


# --- run_node_phase — happy path ---------------------------------------------


def test_node_phase_all_ok_writes_state_json(tmp_path, monkeypatch):
    """Two nodes, both idle → state JSON contains 2 node records + manager."""
    inv = _node_inventory(
        tmp_path,
        "pve-01 ansible_host=10.0.0.1\npve-02 ansible_host=10.0.0.2",
    )
    mgr_executor = ScriptedNodeExecutor(
        {
            "dist-upgrade": [_ok(stdout=APT_NOOP)],
            "reboot-required": [_ok(stdout="ok\n", changed=False)],
        }
    )

    def _fake_executor(host, **kw):
        ex = mgr_executor if host == "localhost" else _make_node_executor()
        ex.host = host
        return ex

    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    state_path = tmp_path / "out.json"
    state = run_node_phase(
        settings=_node_settings(),
        inventory_path=inv,
        check=False,
        state_output_path=str(state_path),
    )

    assert state.failed is False
    assert state.changed is False
    # 2 nodes + 1 manager
    assert len(state.node) == 3
    assert all(r.status == "OK" for r in state.node)
    assert state.node[-1].node == "Ansible-Manager"

    raw = json.loads(state_path.read_text())
    assert "fleet_node_data" in raw
    assert len(raw["fleet_node_data"]) == 3
    assert raw["fleet_changed"] is False


def test_node_phase_state_json_has_fleet_keys(tmp_path, monkeypatch):
    """dump_for_ansible() uses fleet_* key names, not short names."""
    inv = _node_inventory(tmp_path, "pve-01 ansible_host=10.0.0.1")
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: _make_node_executor())

    state_path = tmp_path / "out.json"
    run_node_phase(settings=_node_settings(), inventory_path=inv, check=False, state_output_path=str(state_path))

    raw = json.loads(state_path.read_text())
    for key in ("fleet_node_data", "fleet_changed", "fleet_failed", "fleet_error_log", "fleet_warning_log"):
        assert key in raw, f"missing key: {key}"


def test_node_phase_passes_nvidia_host_from_inventory(tmp_path, monkeypatch):
    from proxmox_fleet.flows.node import NodeFlowOutcome
    from proxmox_fleet.models.state import NodeRecord

    inv = _node_inventory(
        tmp_path,
        "pve-01 ansible_host=10.0.0.1 nvidia_host=true",
    )
    captured = {}

    def fake_update(node, executor, settings, **kwargs):
        captured.update(kwargs)
        return NodeFlowOutcome(record=NodeRecord(node=node, status="OK"))

    monkeypatch.setattr(driver_mod, "run_node_update", fake_update)
    state = run_node_phase(
        settings=_node_settings(),
        inventory_path=inv,
        include_manager=False,
        state_output_path=None,
    )

    assert captured["nvidia_host"] is True
    assert [record.node for record in state.node] == ["pve-01"]


def test_nvidia_node_failure_keeps_serial_abort_behavior(tmp_path, monkeypatch):
    from proxmox_fleet.flows.node import NodeFlowOutcome
    from proxmox_fleet.models.state import ErrorEntry, NodeRecord

    inv = _node_inventory(
        tmp_path,
        "pve-01 ansible_host=10.0.0.1 nvidia_host=true\n"
        "pve-02 ansible_host=10.0.0.2",
    )
    visited = []

    def fake_update(node, executor, settings, **kwargs):
        visited.append(node)
        if kwargs["nvidia_host"]:
            return NodeFlowOutcome(
                record=NodeRecord(node=node, status="FAILED"),
                failed=True,
                error=ErrorEntry(host=node, task="NVIDIA post-upgrade check", error="missing DKMS"),
            )
        return NodeFlowOutcome(record=NodeRecord(node=node, status="OK"))

    monkeypatch.setattr(driver_mod, "run_node_update", fake_update)
    state = run_node_phase(
        settings=_node_settings(),
        inventory_path=inv,
        include_manager=False,
        state_output_path=None,
    )

    assert state.failed
    assert visited == ["pve-01"]
    assert [record.node for record in state.node] == ["pve-01"]


def test_node_phase_dry_run_propagated(tmp_path, monkeypatch):
    """fleet_dry_run=True sends apt-get -s (not -y) to nodes."""
    inv = _node_inventory(tmp_path, "pve-01 ansible_host=10.0.0.1")
    executor = _make_node_executor()
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: executor)

    run_node_phase(
        settings=_node_settings(fleet_dry_run=True),
        inventory_path=inv,
        check=False,
        state_output_path=str(tmp_path / "out.json"),
    )

    apt_cmds = [c for c in executor.commands if "dist-upgrade" in c]
    assert apt_cmds, "expected an apt command"
    assert all("-s" in c for c in apt_cmds), "dry-run should use apt-get -s"


# --- run_node_phase — failure / abort ----------------------------------------


def test_node_phase_failure_aborts_remaining_nodes(tmp_path, monkeypatch):
    """First node fails → second node is not processed; manager still runs."""
    monkeypatch.setattr("time.sleep", lambda s: None)  # skip retry delays

    inv = _node_inventory(
        tmp_path,
        "pve-01 ansible_host=10.0.0.1\npve-02 ansible_host=10.0.0.2",
    )
    # default=_fail() so every apt attempt fails, exhausting all retries.
    fail_executor = ScriptedNodeExecutor({"pct list": [NOT_MANAGER]}, default=_fail())
    pve02_executor = _make_node_executor()
    mgr_executor = ScriptedNodeExecutor(
        {
            "dist-upgrade": [_ok(stdout=APT_NOOP)],
            "reboot-required": [_ok(stdout="ok\n", changed=False)],
        }
    )

    dispatch = {"pve-01": fail_executor, "pve-02": pve02_executor, "localhost": mgr_executor}

    def _fake(host, **kw):
        ex = dispatch.get(host, _make_node_executor())
        ex.host = host
        return ex

    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake)

    state = run_node_phase(
        settings=_node_settings(),
        inventory_path=inv,
        check=False,
        state_output_path=str(tmp_path / "out.json"),
    )

    assert state.failed is True
    assert len(state.errors) == 1

    node_names = [r.node for r in state.node]
    assert "pve-01" in node_names
    assert "pve-02" not in node_names  # aborted
    assert "Ansible-Manager" in node_names  # always runs

    # pve-02 executor was never called.
    assert pve02_executor.commands == []


def test_node_phase_failure_recorded_in_state(tmp_path, monkeypatch):
    """A failed node produces a FAILED record and sets fleet_failed."""
    monkeypatch.setattr("time.sleep", lambda s: None)

    inv = _node_inventory(tmp_path, "pve-01 ansible_host=10.0.0.1")
    fail_executor = ScriptedNodeExecutor({"pct list": [NOT_MANAGER]}, default=_fail())
    mgr_executor = ScriptedNodeExecutor(
        {
            "dist-upgrade": [_ok(stdout=APT_NOOP)],
            "reboot-required": [_ok(stdout="ok\n", changed=False)],
        }
    )
    dispatch = {"pve-01": fail_executor, "localhost": mgr_executor}

    def _fake(host, **kw):
        ex = dispatch.get(host, _make_node_executor())
        ex.host = host
        return ex

    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake)

    state_path = tmp_path / "out.json"
    state = run_node_phase(
        settings=_node_settings(), inventory_path=inv, check=False, state_output_path=str(state_path)
    )

    assert state.failed is True
    failed = [r for r in state.node if r.node == "pve-01"]
    assert len(failed) == 1
    assert failed[0].status == "FAILED"

    raw = json.loads(state_path.read_text())
    assert raw["fleet_failed"] is True


def test_node_phase_empty_inventory_still_runs_manager(tmp_path, monkeypatch):
    """No [proxmox_nodes] entries → only manager record in state."""
    inv = _node_inventory(tmp_path, "")  # empty group
    mgr_executor = ScriptedNodeExecutor(
        {
            "dist-upgrade": [_ok(stdout=APT_NOOP)],
            "reboot-required": [_ok(stdout="ok\n", changed=False)],
        }
    )
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: mgr_executor)

    state = run_node_phase(
        settings=_node_settings(), inventory_path=inv, check=False, state_output_path=str(tmp_path / "out.json")
    )

    assert state.failed is False
    assert len(state.node) == 1
    assert state.node[0].node == "Ansible-Manager"


# --- run_custom_phase (existing) -----------------------------------------------


def test_dep_failed_propagates_to_next_host(tmp_path, monkeypatch):
    inv = _write_inventory(
        tmp_path,
        "db-01 ansible_host=10.0.0.1 custom_config=db\napp-01 ansible_host=10.0.0.2 custom_config=app",
    )
    # db fails; app depends_on db.
    hv = tmp_path / "host_vars"
    hv.mkdir()
    (hv / "app-01.yml").write_text("depends_on:\n  - db-01\n")

    _write_config(
        tmp_path,
        "db",
        {
            "name": "DB",
            "update_steps": [{"name": "fail-step", "command": "bad-db"}],
            "health_check": {"type": "none"},
        },
    )
    _write_config(
        tmp_path,
        "app",
        {
            "name": "App",
            "update_steps": [{"name": "upgrade", "command": "do-app"}],
            "health_check": {"type": "none"},
        },
    )

    settings = GlobalSettings(
        configs_dir=str(tmp_path / "configs"),
        host_vars_dir=str(hv),
    )

    executor = ScriptedExecutor({"bad-db": [_fail()]})
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: executor)

    state = run_custom_phase(settings=settings, inventory_path=inv, state_output_path=str(tmp_path / "out.json"))
    assert state.failed is True
    # app-01 should have a warning (dep skip), not a FAILED record.
    assert any("dependency" in w.warning.lower() for w in state.warnings)
    assert "do-app" not in executor.commands


# --------------------------------------------------------------------------- #
# run_notify_phase — Phase 4 (briefing / history / notifiers)
# --------------------------------------------------------------------------- #


def _notify_state(**kw) -> FleetState:
    return FleetState.from_raw(kw)


def _patch_notifiers(monkeypatch):
    """Capture dispatch / ping_deadmans calls made by the driver."""
    calls: Dict[str, List[Any]] = {"dispatch": [], "ping": []}
    monkeypatch.setattr(
        "proxmox_fleet.driver.notifiers.dispatch",
        lambda nl, **kw: calls["dispatch"].append((nl, kw)),
    )
    monkeypatch.setattr(
        "proxmox_fleet.driver.notifiers.ping_deadmans",
        lambda url, **kw: calls["ping"].append((url, kw)),
    )
    return calls


def test_notify_phase_dispatches_and_writes_history(tmp_path, monkeypatch):
    calls = _patch_notifiers(monkeypatch)
    state = _notify_state(
        fleet_changed=True,
        fleet_node_data=[{"node": "pve-01", "status": "OK"}],
        fleet_lxc_data=[
            {"node": "pve-01", "name": "sonarr", "id": "101", "app": "Updated: v4.0 → v4.1", "os": "OK", "snap": True}
        ],
    )
    settings = GlobalSettings(
        discord_webhook="https://d/hook",
        fleet_history_dir=str(tmp_path),
        fleet_deadmans_url="https://hc.io/abc",
    )

    body = run_notify_phase(settings=settings, state=state)

    # dispatched once, to the synthesized discord notifier, with the rendered body
    assert len(calls["dispatch"]) == 1
    notifier_list, kw = calls["dispatch"][0]
    assert notifier_list == [{"type": "discord", "enabled": True, "webhook": "https://d/hook"}]
    assert kw["body"] == body
    assert kw["title"] == "✅ Briefing: All Systems Clear"
    assert kw["color"] == 3066993

    # dead-man pinged
    assert calls["ping"][0][0] == "https://hc.io/abc"
    assert calls["ping"][0][1]["failed"] is False

    # history written, carrying the exact briefing body
    latest = json.loads((tmp_path / "latest.json").read_text())
    assert latest["briefing"] == body
    assert "sonarr" in latest["briefing"]


def test_notify_phase_piggybacks_due_manual_attention(tmp_path, monkeypatch):
    calls = _patch_notifiers(monkeypatch)
    manual_entry = {
        "host": "firewall",
        "display_name": "Firewall",
        "adapter": "opnsense",
        "current": "24.1",
        "latest": "24.7",
        "update_available": True,
        "reboot_required": False,
        "details": "Checking upgrades...\nVersion 24.7 available",
        "apply_hint": "System → Firmware → Status",
        "unreachable": False,
        "error": "",
    }
    scan_notif.record_manual_results([manual_entry], history_dir=tmp_path)
    settings = GlobalSettings(
        discord_webhook="https://d/hook",
        fleet_history_dir=str(tmp_path),
    )

    body = run_notify_phase(settings=settings, state=_notify_state())

    assert len(calls["dispatch"]) == 1
    _, dispatched = calls["dispatch"][0]
    assert dispatched["title"] == "⚠️ Briefing: Manual Attention Required"
    assert dispatched["color"] == 16766720
    assert dispatched["failed"] is False
    assert "**Manual Systems: (ATTENTION REQUIRED)**" in body
    assert "- Updates / reboots" in body
    assert "  - **Firewall (firewall)** — 24.1 → 24.7" in body
    assert "    - Checking upgrades..." in body
    assert "    - Version 24.7 available" in body
    assert "    - GUI apply: System → Firmware → Status" in body
    assert calls["ping"][0][1]["failed"] is False

    stored = scan_notif.load_state(tmp_path)["firewall"]
    assert stored["notified_fingerprint"] == stored["fingerprint"]
    assert "last_notified" in stored

    latest = json.loads((tmp_path / "latest.json").read_text())
    assert latest["changed"] is False
    assert latest["failed"] is False
    assert latest["briefing"] == body


def test_notify_phase_manual_check_error_is_attention_not_fleet_failure(tmp_path, monkeypatch):
    calls = _patch_notifiers(monkeypatch)
    scan_notif.record_manual_results(
        [
            {
                "host": "firewall",
                "adapter": "opnsense",
                "update_available": False,
                "reboot_required": False,
                "unreachable": False,
                "error": "connection refused",
            }
        ],
        history_dir=tmp_path,
    )
    settings = GlobalSettings(
        discord_webhook="https://d/hook",
        fleet_history_dir=str(tmp_path),
    )

    body = run_notify_phase(settings=settings, state=_notify_state())

    _, dispatched = calls["dispatch"][0]
    assert "- Check errors" in body
    assert dispatched["failed"] is False
    assert dispatched["title"] == "⚠️ Briefing: Manual Attention Required"
    assert dispatched["color"] == 16766720
    assert calls["ping"][0][1]["failed"] is False


def test_notify_phase_does_not_repeat_manual_attention_before_reminder(tmp_path, monkeypatch):
    calls = _patch_notifiers(monkeypatch)
    entry = {
        "host": "nas",
        "adapter": "truenas_scale",
        "current": "1.0",
        "latest": "2.0",
        "update_available": True,
        "unreachable": False,
        "error": "",
    }
    scan_notif.record_manual_results([entry], history_dir=tmp_path)
    state = scan_notif.load_state(tmp_path)
    decision = scan_notif.decide_stored_notifications(state)
    scan_notif.save_state(tmp_path, decision.new_state)

    settings = GlobalSettings(
        discord_webhook="https://d/hook",
        fleet_history_dir=str(tmp_path),
    )
    run_notify_phase(settings=settings, state=_notify_state())

    assert calls["dispatch"] == []


def test_notify_phase_notifying_warning_dispatches_amber_success(tmp_path, monkeypatch):
    calls = _patch_notifiers(monkeypatch)
    state = _notify_state(fleet_warning_log=[{
        "host": "vm-01",
        "task": "Alloy compliance",
        "warning": "service is not active",
        "notifying": True,
    }])
    settings = GlobalSettings(discord_webhook="https://d/hook", fleet_history_dir=str(tmp_path))
    run_notify_phase(settings=settings, state=state)
    assert len(calls["dispatch"]) == 1
    _, dispatched = calls["dispatch"][0]
    assert dispatched["failed"] is False
    assert dispatched["color"] == 16766720
    assert "Attention Required" in dispatched["title"]
    assert calls["ping"][0][1]["failed"] is False


def test_notify_phase_legacy_warning_does_not_dispatch_idle_run(tmp_path, monkeypatch):
    calls = _patch_notifiers(monkeypatch)
    state = _notify_state(fleet_warning_log=[{
        "host": "pve-01",
        "task": "disk space",
        "warning": "low",
    }])
    run_notify_phase(
        settings=GlobalSettings(discord_webhook="https://d/hook", fleet_history_dir=str(tmp_path)),
        state=state,
    )
    assert calls["dispatch"] == []
    assert calls["ping"][0][1]["failed"] is False


_DISK_GIB = 1024 ** 3


def _disk_insight(*, status="complete", detail="", entries=None):
    return DiskUsageInsight(
        status=status,
        used_bytes=20 * _DISK_GIB,
        entries=(
            entries
            if entries is not None
            else [
                DiskUsageEntry(
                    path="/var/log",
                    allocated_bytes=14 * _DISK_GIB,
                    share_percent=70.0,
                    max_expected_share_percent=20.0,
                )
            ]
        ),
        detail=detail,
    )


def _disk_warning_entry(insight):
    from proxmox_fleet.briefing import format_disk_usage_warning

    base = (
        "rootfs 77% full, 5.0 GiB free — apt can fail to unpack; keep at "
        "least 10 GiB free"
    )
    return WarningEntry(
        host="pve-01/135",
        task="disk space",
        warning=format_disk_usage_warning(base, insight),
        disk_usage=insight,
    )


def test_notify_phase_disk_insight_alone_stays_idle(tmp_path, monkeypatch):
    """Structured diagnostics never create their own notification trigger."""
    calls = _patch_notifiers(monkeypatch)
    state = _notify_state(fleet_warning_log=[_disk_warning_entry(_disk_insight())])

    body = run_notify_phase(
        settings=GlobalSettings(
            discord_webhook="https://d/hook", fleet_history_dir=str(tmp_path)
        ),
        state=state,
    )

    assert calls["dispatch"] == []
    # History still records the enriched warning; the priority block appears
    # once even though the same warning would also be in the generic block.
    latest = json.loads((tmp_path / "latest.json").read_text())
    assert latest["briefing"] == body
    assert body.count("/var/log") == 1
    assert "70% of used" in body


@pytest.mark.parametrize("trigger", ["failed", "changed", "forced"])
def test_existing_dispatch_includes_the_disk_insight_once(tmp_path, monkeypatch, trigger):
    """Once the existing gates already dispatch, the insight rides along."""
    calls = _patch_notifiers(monkeypatch)
    state_kw: Dict[str, Any] = {}
    settings_kw: Dict[str, Any] = {
        "discord_webhook": "https://d/hook",
        "fleet_history_dir": str(tmp_path),
    }
    if trigger == "failed":
        state_kw["fleet_failed"] = True
    elif trigger == "changed":
        state_kw["fleet_changed"] = True
    else:
        settings_kw["force_notify"] = True
    state = _notify_state(
        fleet_warning_log=[_disk_warning_entry(_disk_insight())], **state_kw
    )

    body = run_notify_phase(settings=GlobalSettings(**settings_kw), state=state)

    assert len(calls["dispatch"]) == 1
    assert "/var/log" in body
    assert "70% of used" in body
    assert body.count("/var/log") == 1
    if trigger == "failed":
        assert "Failures" in calls["dispatch"][0][1]["title"]


def test_partial_disk_insight_is_labelled_incomplete_in_existing_dispatch(
    tmp_path, monkeypatch
):
    calls = _patch_notifiers(monkeypatch)
    state = _notify_state(
        fleet_failed=True,
        fleet_warning_log=[
            _disk_warning_entry(
                _disk_insight(status="partial", detail="scan incomplete")
            )
        ],
    )

    body = run_notify_phase(
        settings=GlobalSettings(
            discord_webhook="https://d/hook", fleet_history_dir=str(tmp_path)
        ),
        state=state,
    )

    assert len(calls["dispatch"]) == 1
    assert "incomplete" in body
    assert body.count("/var/log") == 1


def test_notify_phase_suppressed_when_idle_but_history_still_written(tmp_path, monkeypatch):
    calls = _patch_notifiers(monkeypatch)
    state = _notify_state()  # nothing changed/failed
    settings = GlobalSettings(discord_webhook="https://d/hook", fleet_history_dir=str(tmp_path))

    body = run_notify_phase(settings=settings, state=state)

    assert calls["dispatch"] == []  # should_notify is False
    # history still records the (empty) briefing
    latest = json.loads((tmp_path / "latest.json").read_text())
    assert latest["briefing"] == body


def test_notify_phase_force_notify_overrides_idle(tmp_path, monkeypatch):
    calls = _patch_notifiers(monkeypatch)
    settings = GlobalSettings(discord_webhook="https://d/hook", fleet_history_dir=str(tmp_path), force_notify=True)
    run_notify_phase(settings=settings, state=_notify_state())
    assert len(calls["dispatch"]) == 1


def test_notify_phase_history_disabled(tmp_path, monkeypatch):
    _patch_notifiers(monkeypatch)
    settings = GlobalSettings(fleet_history_enabled=False, fleet_history_dir=str(tmp_path))
    run_notify_phase(settings=settings, state=_notify_state(fleet_changed=True))
    assert not (tmp_path / "latest.json").exists()


def test_notify_phase_failed_state_titles(tmp_path, monkeypatch):
    calls = _patch_notifiers(monkeypatch)
    settings = GlobalSettings(discord_webhook="https://d/hook", fleet_history_dir=str(tmp_path))
    run_notify_phase(settings=settings, state=_notify_state(
        fleet_failed=True,
        fleet_warning_log=[{
            "host": "vm-01",
            "task": "Alloy compliance",
            "warning": "inactive",
            "notifying": True,
        }],
    ))
    _, kw = calls["dispatch"][0]
    assert kw["title"] == "⚠️ Briefing: Failures Detected"
    assert kw["ntfy_title"] == "Fleet Update: Failures Detected"
    assert kw["color"] == 15158332
    assert calls["ping"][0][1]["failed"] is True


def test_notify_phase_passes_package_detail_keep_to_history(tmp_path, monkeypatch):
    """PR1: run_notify_phase threads fleet_package_detail_keep into
    history.write_history's keep_detail argument."""
    _patch_notifiers(monkeypatch)
    captured: Dict[str, Any] = {}
    monkeypatch.setattr(
        driver_mod.history,
        "write_history",
        lambda state, **kw: captured.update(kw),
    )
    settings = GlobalSettings(fleet_history_dir=str(tmp_path), fleet_package_detail_keep=3)
    body = run_notify_phase(settings=settings, state=_notify_state(fleet_changed=True))
    assert captured["keep_detail"] == 3
    assert captured["keep"] == settings.fleet_history_keep
    assert captured["history_dir"] == str(tmp_path)
    assert captured["briefing"] == body


def test_notify_phase_package_detail_keep_default_from_settings(tmp_path, monkeypatch):
    """PR1: with fleet_package_detail_keep unset, the settings default (7) still
    flows through — the driver must never hardcode its own value."""
    _patch_notifiers(monkeypatch)
    captured: Dict[str, Any] = {}
    monkeypatch.setattr(
        driver_mod.history,
        "write_history",
        lambda state, **kw: captured.update(kw),
    )
    run_notify_phase(settings=GlobalSettings(fleet_history_dir=str(tmp_path)), state=_notify_state(fleet_changed=True))
    assert captured["keep_detail"] == GlobalSettings().fleet_package_detail_keep


# --- _merge_state -------------------------------------------------------------


def test_merge_state_concatenates_and_or_joins():
    dst = FleetState.from_raw(
        {
            "fleet_lxc_data": [{"node": "n1", "name": "a", "id": "1", "app": "OK"}],
            "fleet_changed": True,
            "fleet_failed": False,
            "fleet_error_log": [{"host": "h1", "task": "t", "error": "e"}],
        }
    )
    src = FleetState.from_raw(
        {
            "fleet_lxc_data": [{"node": "n2", "name": "b", "id": "2", "app": "OK"}],
            "fleet_vm_data": [{"node": "n2", "vmid": "9", "name": "vm", "status": "OK"}],
            "fleet_changed": False,
            "fleet_failed": True,
            "fleet_warning_log": [{"host": "h2", "task": "u", "warning": "w"}],
        }
    )
    _merge_state(dst, src)
    assert [r.id for r in dst.lxc] == ["1", "2"]
    assert [r.vmid for r in dst.vm] == ["9"]
    assert dst.changed is True  # True or False
    assert dst.failed is True  # False or True
    assert len(dst.errors) == 1 and len(dst.warnings) == 1


# --- run_fleet orchestrator ---------------------------------------------------


def _stub_phases(monkeypatch, *, remote=None, custom=None, lxc=None, vm=None, node=None):
    def mk(state):
        def _fn(**kwargs):
            return state if state is not None else FleetState()

        return _fn

    monkeypatch.setattr(driver_mod, "run_remote_phase", mk(remote))
    monkeypatch.setattr(driver_mod, "run_custom_phase", mk(custom))
    monkeypatch.setattr(driver_mod, "run_lxc_phase", mk(lxc))
    monkeypatch.setattr(driver_mod, "run_vm_phase", mk(vm))
    monkeypatch.setattr(driver_mod, "run_node_phase", mk(node))


def test_run_fleet_merges_all_phases(monkeypatch):
    captured = {}

    def _notify(*, settings, state, check=False):
        captured["state"] = state
        return "body"

    monkeypatch.setattr(driver_mod, "run_notify_phase", _notify)
    _stub_phases(
        monkeypatch,
        remote=FleetState.from_raw({"fleet_remote_data": [{"host": "r", "status": "OK"}]}),
        node=FleetState.from_raw({"fleet_node_data": [{"node": "n", "status": "OK"}]}),
    )
    settings = GlobalSettings(apt_proxy_ip="")  # skip pre-flight
    rc = run_fleet(settings=settings, inventory_path="x", check=True)
    assert rc == 0
    assert len(captured["state"].remote) == 1
    assert len(captured["state"].node) == 1


def test_run_fleet_returns_1_on_failure(monkeypatch):
    monkeypatch.setattr(driver_mod, "run_notify_phase", lambda **kw: "body")
    _stub_phases(monkeypatch, lxc=FleetState.from_raw({"fleet_failed": True}))
    rc = run_fleet(settings=GlobalSettings(apt_proxy_ip=""), inventory_path="x")
    assert rc == 1


def test_run_fleet_preflight_abort(monkeypatch):
    def _boom(host, port, **kw):
        raise TimeoutError("nope")

    monkeypatch.setattr(driver_mod.http, "wait_for_port", _boom)
    monkeypatch.setattr(driver_mod, "run_notify_phase", lambda **kw: "body")
    _stub_phases(monkeypatch)
    with pytest.raises(SystemExit):
        run_fleet(settings=GlobalSettings(apt_proxy_ip="10.0.0.1", apt_proxy_port=3142), inventory_path="x")


# --- run_fleet — --phases / --limit gating -------------------------------------


def _record_phases(monkeypatch):
    """Stub every phase helper, recording (phase, selected kwargs) per call."""
    calls: List[Any] = []

    def mk(name):
        def _fn(**kwargs):
            calls.append(
                (
                    name,
                    {
                        k: kwargs.get(k)
                        for k in (
                            "limit",
                            "include_nodes",
                            "include_manager",
                            "alloy_only",
                            "alloy_config",
                            "catalogue",
                        )
                        if k in kwargs
                    },
                )
            )
            return FleetState()

        return _fn

    monkeypatch.setattr(driver_mod, "run_remote_phase", mk("remote"))
    monkeypatch.setattr(driver_mod, "run_custom_phase", mk("custom"))
    monkeypatch.setattr(driver_mod, "run_lxc_phase", mk("lxc"))
    monkeypatch.setattr(driver_mod, "run_vm_phase", mk("vm"))
    monkeypatch.setattr(driver_mod, "run_node_phase", mk("node"))
    monkeypatch.setattr(driver_mod, "run_notify_phase", lambda **kw: "body")
    return calls


def test_run_fleet_phases_none_runs_everything(monkeypatch):
    calls = _record_phases(monkeypatch)
    run_fleet(settings=GlobalSettings(apt_proxy_ip=""), inventory_path="x")
    assert [c[0] for c in calls] == ["remote", "custom", "lxc", "vm", "node"]
    node_kwargs = calls[-1][1]
    assert node_kwargs["include_nodes"] is True
    assert node_kwargs["include_manager"] is True


def test_run_fleet_phases_subset(monkeypatch):
    calls = _record_phases(monkeypatch)
    run_fleet(settings=GlobalSettings(apt_proxy_ip=""), inventory_path="x", phases={"lxc", "vm"})
    assert [c[0] for c in calls] == ["lxc", "vm"]


def test_run_fleet_phases_node_without_manager(monkeypatch):
    calls = _record_phases(monkeypatch)
    run_fleet(settings=GlobalSettings(apt_proxy_ip=""), inventory_path="x", phases={"node"})
    assert [c[0] for c in calls] == ["node"]
    assert calls[0][1]["include_nodes"] is True
    assert calls[0][1]["include_manager"] is False


def test_run_fleet_phases_manager_only(monkeypatch):
    calls = _record_phases(monkeypatch)
    run_fleet(settings=GlobalSettings(apt_proxy_ip=""), inventory_path="x", phases={"manager"})
    assert [c[0] for c in calls] == ["node"]
    assert calls[0][1]["include_nodes"] is False
    assert calls[0][1]["include_manager"] is True


def test_run_fleet_alloy_only_selects_guest_phases(monkeypatch):
    calls = _record_phases(monkeypatch)
    desired = object()
    monkeypatch.setattr(driver_mod, "_load_alloy_config", lambda settings: (desired, None))
    rc = run_fleet(
        settings=GlobalSettings(apt_proxy_ip=""),
        inventory_path="x",
        alloy_only=True,
        limit={"101", "vm-01"},
    )
    assert rc == 0
    assert [c[0] for c in calls] == ["lxc", "vm"]
    assert all(c[1]["alloy_only"] is True for c in calls)
    assert all(c[1]["alloy_config"] is desired for c in calls)
    assert all(c[1]["limit"] == {"101", "vm-01"} for c in calls)


def test_run_fleet_rejects_alloy_only_with_explicit_phases(monkeypatch):
    _record_phases(monkeypatch)
    with pytest.raises(SystemExit, match="cannot be combined"):
        run_fleet(
            settings=GlobalSettings(apt_proxy_ip=""),
            inventory_path="x",
            alloy_only=True,
            phases={"lxc"},
        )


def test_run_fleet_invalid_alloy_config_warns_once(monkeypatch):
    captured = {}
    _stub_phases(monkeypatch)
    monkeypatch.setattr(
        driver_mod,
        "run_notify_phase",
        lambda **kwargs: captured.setdefault("state", kwargs["state"]),
    )
    missing = WarningEntry(
        host="Ansible-Manager",
        task="Alloy desired config",
        warning="missing",
        notifying=True,
    )
    monkeypatch.setattr(driver_mod, "_load_alloy_config", lambda settings: (None, missing))
    rc = run_fleet(
        settings=GlobalSettings(apt_proxy_ip="", alloy_enabled=True),
        inventory_path="x",
    )
    assert rc == 0
    warnings = captured["state"].warnings
    assert len(warnings) == 1
    assert warnings[0].notifying is True


def test_run_fleet_unknown_phase_exits(monkeypatch):
    _record_phases(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        run_fleet(settings=GlobalSettings(apt_proxy_ip=""), inventory_path="x", phases={"lxc", "bogus"})
    assert "bogus" in str(exc.value)


def test_run_fleet_limit_threaded_to_phases(monkeypatch):
    calls = _record_phases(monkeypatch)
    run_fleet(settings=GlobalSettings(apt_proxy_ip=""), inventory_path="x", limit={"pve-01", "105"})
    assert all(c[1]["limit"] == {"pve-01", "105"} for c in calls)


def test_run_fleet_notify_runs_even_with_phase_subset(monkeypatch):
    notified = {}
    _stub_phases(monkeypatch)
    monkeypatch.setattr(driver_mod, "run_notify_phase", lambda **kw: notified.setdefault("called", True))
    run_fleet(settings=GlobalSettings(apt_proxy_ip=""), inventory_path="x", phases={"remote"})
    assert notified.get("called") is True


# --- per-phase limit filtering --------------------------------------------------


def test_custom_phase_limit_filters_hosts(tmp_path, monkeypatch):
    inv = _write_inventory(
        tmp_path,
        "gitea ansible_host=10.0.0.1 custom_config=gitea\nwiki ansible_host=10.0.0.2 custom_config=wiki",
    )
    for name in ("gitea", "wiki"):
        _write_config(
            tmp_path,
            name,
            {
                "name": name,
                "version_command": "ver",
                "update_steps": [{"name": "upgrade", "command": f"do-{name}"}],
                "changed_when": {"type": "version"},
                "health_check": {"type": "none"},
            },
        )
    settings = _settings(tmp_path)

    executor = ScriptedExecutor({"ver": [_ok("1.0"), _ok("1.1")]})
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: executor)

    state = run_custom_phase(settings=settings, inventory_path=inv, state_output_path=None, limit={"gitea"})
    assert [r.name for r in state.custom] == ["gitea"]
    assert "do-wiki" not in executor.commands


def test_node_phase_limit_filters_nodes_and_skips_manager(tmp_path, monkeypatch):
    inv = _node_inventory(
        tmp_path,
        "pve-01 ansible_host=10.0.0.1\npve-02 ansible_host=10.0.0.2",
    )
    pve02_executor = _make_node_executor()
    mgr_executor = ScriptedNodeExecutor(
        {
            "dist-upgrade": [_ok(stdout=APT_NOOP)],
            "reboot-required": [_ok(stdout="ok\n", changed=False)],
        }
    )
    dispatch = {"pve-02": pve02_executor, "localhost": mgr_executor}

    def _fake(host, **kw):
        return dispatch.get(host, _make_node_executor())

    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake)

    state = run_node_phase(
        settings=_node_settings(), inventory_path=inv, check=False, state_output_path=None, limit={"pve-01"}
    )

    node_names = [r.node for r in state.node]
    assert node_names == ["pve-01"]  # pve-02 filtered out
    assert pve02_executor.commands == []
    assert mgr_executor.commands == []  # manager not in limit → skipped


def test_node_phase_limit_manager_token_runs_manager(tmp_path, monkeypatch):
    inv = _node_inventory(tmp_path, "pve-01 ansible_host=10.0.0.1")
    mgr_executor = ScriptedNodeExecutor(
        {
            "dist-upgrade": [_ok(stdout=APT_NOOP)],
            "reboot-required": [_ok(stdout="ok\n", changed=False)],
        }
    )
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda host, **kw: mgr_executor)

    state = run_node_phase(
        settings=_node_settings(), inventory_path=inv, check=False, state_output_path=None, limit={"manager"}
    )

    # Nodes filtered out entirely; only the manager record remains.
    assert [r.node for r in state.node] == ["Ansible-Manager"]


def _include_flag_fixtures(tmp_path, monkeypatch):
    inv = _node_inventory(tmp_path, "pve-01 ansible_host=10.0.0.1")
    node_executor = _make_node_executor()
    mgr_executor = ScriptedNodeExecutor(
        {
            "dist-upgrade": [_ok(stdout=APT_NOOP)],
            "reboot-required": [_ok(stdout="ok\n", changed=False)],
        }
    )
    dispatch = {"pve-01": node_executor, "localhost": mgr_executor}
    monkeypatch.setattr(
        "proxmox_fleet.driver.RunnerExecutor", lambda host, **kw: dispatch.get(host, _make_node_executor())
    )
    return inv, node_executor, mgr_executor


def test_node_phase_include_manager_false_skips_manager(tmp_path, monkeypatch):
    inv, _node_executor, mgr_executor = _include_flag_fixtures(tmp_path, monkeypatch)
    state = run_node_phase(
        settings=_node_settings(), inventory_path=inv, check=False, state_output_path=None, include_manager=False
    )
    assert [r.node for r in state.node] == ["pve-01"]
    assert mgr_executor.commands == []


def test_node_phase_include_nodes_false_runs_manager_only(tmp_path, monkeypatch):
    inv, node_executor, _mgr_executor = _include_flag_fixtures(tmp_path, monkeypatch)
    state = run_node_phase(
        settings=_node_settings(), inventory_path=inv, check=False, state_output_path=None, include_nodes=False
    )
    assert [r.node for r in state.node] == ["Ansible-Manager"]
    assert node_executor.commands == []


def test_remote_phase_limit_filters_hosts(tmp_path, monkeypatch):
    p = tmp_path / "hosts.ini"
    p.write_text("[remote_hosts]\nweb-01 ansible_host=10.0.0.1\nweb-02 ansible_host=10.0.0.2\n")

    ran: List[str] = []

    def _fake_remote_update(name, ex, settings, **kw):
        ran.append(name)
        from proxmox_fleet.flows.remote import RemoteFlowOutcome

        return RemoteFlowOutcome()

    monkeypatch.setattr(driver_mod, "run_remote_update", _fake_remote_update)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    driver_mod.run_remote_phase(
        settings=GlobalSettings(), inventory_path=str(p), state_output_path=None, limit={"web-02"}
    )
    assert ran == ["web-02"]


def test_vm_phase_limit_matches_name_or_vmid(tmp_path, monkeypatch):
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\n"
        "[proxmox_vms]\n"
        "media-vm ansible_host=10.0.1.1 vmid=200 pve_node=pve-01\n"
        "db-vm ansible_host=10.0.1.2 vmid=201 pve_node=pve-01\n"
        "game-vm ansible_host=10.0.1.3 vmid=202 pve_node=pve-01\n"
    )

    ran: List[str] = []

    def _fake_vm_update(node_name, vmid, name, vm_ex, node_ex, settings, **kw):
        ran.append(name)
        from proxmox_fleet.flows.vm import VmFlowOutcome

        return VmFlowOutcome()

    monkeypatch.setattr(driver_mod, "run_vm_update", _fake_vm_update)
    monkeypatch.setattr(driver_mod, "_discover_vm_locations", lambda *a, **kw: {})
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    # Limit by inventory name AND by vmid — both must match.
    driver_mod.run_vm_phase(
        settings=GlobalSettings(), inventory_path=str(p), state_output_path=None, limit={"media-vm", "201"}
    )
    assert sorted(ran) == ["db-vm", "media-vm"]


def test_vm_phase_alloy_only_honors_name_exclusions(tmp_path, monkeypatch):
    path = tmp_path / "hosts.ini"
    path.write_text(
        "[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\n"
        "[proxmox_vms]\n"
        "media-vm ansible_host=10.0.1.1 vmid=200 pve_node=pve-01\n"
        "loki-vm ansible_host=10.0.1.2 vmid=201 pve_node=pve-01\n",
        encoding="utf-8",
    )
    ran: List[str] = []

    def fake_update(node_name, vmid, name, vm_ex, node_ex, settings, **kwargs):
        ran.append(name)
        assert kwargs["alloy_only"] is True
        assert kwargs["alloy_config"] is desired
        return VmFlowOutcome()

    desired = object()
    monkeypatch.setattr(driver_mod, "run_vm_update", fake_update)
    monkeypatch.setattr(driver_mod, "_discover_vm_locations", lambda *args, **kwargs: {})
    monkeypatch.setattr(driver_mod, "RunnerExecutor", lambda *args, **kwargs: ScriptedExecutor())
    driver_mod.run_vm_phase(
        settings=GlobalSettings(vm_alloy_exclude_list=["loki-vm"]),
        inventory_path=str(path),
        state_output_path=None,
        alloy_only=True,
        alloy_config=desired,
    )
    assert ran == ["media-vm"]


def test_vm_phase_alloy_only_honors_maintenance_window_and_force(tmp_path, monkeypatch):
    path = tmp_path / "hosts.ini"
    path.write_text(
        "[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\n"
        "[proxmox_vms]\nmedia-vm ansible_host=10.0.1.1 vmid=200 pve_node=pve-01\n",
        encoding="utf-8",
    )
    host_vars = tmp_path / "host_vars"
    host_vars.mkdir()
    (host_vars / "media-vm.yml").write_text(
        "maintenance_window:\n  days: [Sat]\n  start: '02:00'\n  end: '04:00'\n  tz: UTC\n",
        encoding="utf-8",
    )
    ran: List[str] = []

    def fake_update(node_name, vmid, name, vm_ex, node_ex, settings, **kwargs):
        ran.append(name)
        return VmFlowOutcome()

    monkeypatch.setattr(driver_mod, "run_vm_update", fake_update)
    monkeypatch.setattr(driver_mod, "_discover_vm_locations", lambda *args, **kwargs: {})
    monkeypatch.setattr(driver_mod, "RunnerExecutor", lambda *args, **kwargs: ScriptedExecutor())
    monkeypatch.setattr(driver_mod.window, "in_window", lambda spec, *, force=False: force)

    settings = GlobalSettings(host_vars_dir=str(host_vars))
    driver_mod.run_vm_phase(
        settings=settings,
        inventory_path=str(path),
        state_output_path=None,
        alloy_only=True,
        alloy_config=object(),
    )
    assert ran == []
    driver_mod.run_vm_phase(
        settings=settings.model_copy(update={"force_window": True}),
        inventory_path=str(path),
        state_output_path=None,
        alloy_only=True,
        alloy_config=object(),
    )
    assert ran == ["media-vm"]


def test_lxc_phase_alloy_only_honors_qualified_and_bare_exclusions(tmp_path, monkeypatch):
    path = tmp_path / "hosts.ini"
    path.write_text(
        "[proxmox_nodes]\n"
        "alpha-node ansible_host=10.0.0.1 cluster=alpha\n"
        "beta-node ansible_host=10.0.0.2 cluster=beta\n",
        encoding="utf-8",
    )
    ran: List[str] = []

    def fake_executor(host, **kwargs):
        executor = ScriptedExecutor()
        executor.host = host
        return executor

    def fake_update(node_name, lxc_id, executor, settings, **kwargs):
        ran.append(f"{node_name}/{lxc_id}")
        assert kwargs["alloy_only"] is True
        return driver_mod.LxcFlowOutcome()

    monkeypatch.setattr(driver_mod, "_discover_lxcs", lambda *args, **kwargs: ["101", "102"])
    monkeypatch.setattr(driver_mod, "run_lxc_update", fake_update)
    monkeypatch.setattr(driver_mod, "RunnerExecutor", fake_executor)
    driver_mod.run_lxc_phase(
        settings=GlobalSettings(lxc_alloy_exclude_list=["alpha/101", "102"]),
        inventory_path=str(path),
        state_output_path=None,
        alloy_only=True,
        alloy_config=object(),
    )
    assert ran == ["beta-node/101"]


def test_lxc_phase_limit_node_name_keeps_all_ids(tmp_path, monkeypatch):
    p = tmp_path / "hosts.ini"
    p.write_text("[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\npve-02 ansible_host=10.0.0.2\n")

    discovered: List[str] = []
    ran: List[str] = []

    def _fake_discover(ex, settings, **kw):
        discovered.append(ex.host)
        return ["101", "102"]

    def _fake_lxc_update(node_name, lxc_id, ex, settings, **kw):
        ran.append(f"{node_name}/{lxc_id}")
        from proxmox_fleet.flows.lxc import LxcFlowOutcome

        return LxcFlowOutcome()

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr(driver_mod, "run_lxc_update", _fake_lxc_update)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    driver_mod.run_lxc_phase(settings=GlobalSettings(), inventory_path=str(p), state_output_path=None, limit={"pve-01"})

    # Only pve-01 was discovered (pve-02 skipped before SSH); all its ids ran.
    assert discovered == ["pve-01"]
    assert sorted(ran) == ["pve-01/101", "pve-01/102"]


def test_lxc_phase_limit_by_container_id(tmp_path, monkeypatch):
    p = tmp_path / "hosts.ini"
    p.write_text("[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\npve-02 ansible_host=10.0.0.2\n")

    per_node_ids = {"pve-01": ["101", "102"], "pve-02": ["201"]}
    ran: List[str] = []

    def _fake_discover(ex, settings, **kw):
        return per_node_ids[ex.host]

    def _fake_lxc_update(node_name, lxc_id, ex, settings, **kw):
        ran.append(f"{node_name}/{lxc_id}")
        from proxmox_fleet.flows.lxc import LxcFlowOutcome

        return LxcFlowOutcome()

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr(driver_mod, "run_lxc_update", _fake_lxc_update)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    # A bare id targets the container wherever it lives — both nodes get
    # discovered (we can't know which node holds 201 in advance).
    driver_mod.run_lxc_phase(settings=GlobalSettings(), inventory_path=str(p), state_output_path=None, limit={"201"})
    assert ran == ["pve-02/201"]


# ---------------------------------------------------------------------------
# Log catalogue load-once and guest-override preflight
# ---------------------------------------------------------------------------


def _log_phase_inventory(tmp_path: Path) -> str:
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\n"
        "alpha-01 ansible_host=10.0.0.1 cluster=alpha\n"
        "beta-01 ansible_host=10.0.0.2 cluster=beta\n",
        encoding="utf-8",
    )
    return str(p)


def _patch_log_discovery(monkeypatch, per_node=None) -> None:
    ids = per_node if per_node is not None else {"alpha-01": ["101"], "beta-01": ["101"]}

    def _fake_discover(ex, settings, **kw):
        return list(ids[ex.host])

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)


def _capture_lxc_updates(monkeypatch) -> List[Any]:
    calls: List[Any] = []

    def _fake_update(node_name, lxc_id, ex, settings, **kw):
        from proxmox_fleet.flows.lxc import LxcFlowOutcome

        calls.append((node_name, lxc_id, kw))
        return LxcFlowOutcome()

    monkeypatch.setattr(driver_mod, "run_lxc_update", _fake_update)
    return calls


def test_lxc_phase_loads_catalogue_once_and_threads_it_to_workers(tmp_path, monkeypatch):
    inv = _log_phase_inventory(tmp_path)
    _patch_log_discovery(monkeypatch)
    calls = _capture_lxc_updates(monkeypatch)
    catalogue = object()
    loads: List[Any] = []
    monkeypatch.setattr(
        driver_mod, "_load_log_catalogue", lambda settings: loads.append(settings) or catalogue
    )

    state = driver_mod.run_lxc_phase(
        settings=GlobalSettings(), inventory_path=inv, state_output_path=None
    )

    assert not state.failed
    assert len(loads) == 1  # once per run, never per guest
    assert len(calls) == 2
    assert {kw["catalogue"] for _, _, kw in calls} == {catalogue}


def test_lxc_phase_broken_catalogue_aborts_before_any_mutation_when_logging_requested(
    tmp_path, monkeypatch
):
    inv = _log_phase_inventory(tmp_path)
    discovered: List[str] = []
    monkeypatch.setattr(
        driver_mod,
        "_discover_lxcs",
        lambda ex, settings, **kw: discovered.append(ex.host) or ["101"],
    )
    calls = _capture_lxc_updates(monkeypatch)
    monkeypatch.setattr(driver_mod, "_load_alloy_config", lambda settings: (None, None))

    def _boom(settings):
        raise LogCatalogueError("malformed packaged manifest")

    monkeypatch.setattr(driver_mod, "_load_log_catalogue", _boom)

    with pytest.raises(SystemExit, match="log catalogue"):
        driver_mod.run_lxc_phase(
            settings=GlobalSettings(alloy_enabled=True),
            inventory_path=inv,
            state_output_path=None,
        )

    # Even discovery has not started, let alone a guest mutation.
    assert discovered == []
    assert calls == []


def test_lxc_phase_broken_catalogue_is_soft_when_logging_is_not_requested(
    tmp_path, monkeypatch
):
    inv = _log_phase_inventory(tmp_path)
    _patch_log_discovery(monkeypatch)
    calls = _capture_lxc_updates(monkeypatch)

    def _boom(settings):
        raise LogCatalogueError("unreadable local directory")

    monkeypatch.setattr(driver_mod, "_load_log_catalogue", _boom)

    state = driver_mod.run_lxc_phase(
        settings=GlobalSettings(), inventory_path=inv, state_output_path=None
    )

    # The unrelated OS/app update still ran, with no logging catalogue.
    assert not state.failed
    assert len(calls) == 2
    assert {kw["catalogue"] for _, _, kw in calls} == {None}


def test_lxc_phase_broken_catalogue_blocks_housekeeping_only(tmp_path, monkeypatch):
    inv = _log_phase_inventory(tmp_path)
    monkeypatch.setattr(driver_mod, "_load_alloy_config", lambda settings: (None, None))
    monkeypatch.setattr(
        driver_mod,
        "_load_log_catalogue",
        lambda settings: (_ for _ in ()).throw(LogCatalogueError("bad")),
    )

    with pytest.raises(SystemExit, match="log catalogue"):
        driver_mod.run_lxc_phase(
            settings=GlobalSettings(), inventory_path=inv, state_output_path=None,
            housekeeping_only=True,
        )


def test_lxc_phase_ambiguous_bare_override_rejected_before_limit_hides_collision(
    tmp_path, monkeypatch
):
    inv = _log_phase_inventory(tmp_path)
    _patch_log_discovery(monkeypatch)
    calls = _capture_lxc_updates(monkeypatch)
    monkeypatch.setattr(driver_mod, "_load_alloy_config", lambda settings: (None, None))
    settings = GlobalSettings(
        alloy_enabled=True,
        alloy_log_overrides={"101": GuestLogOverride(mode="disabled")},
    )

    with pytest.raises(SystemExit, match="ambiguous"):
        driver_mod.run_lxc_phase(
            settings=settings, inventory_path=inv, state_output_path=None,
            limit={"alpha/101"},
        )

    assert calls == []


def test_lxc_phase_bare_override_matching_no_discovered_guest_is_rejected(
    tmp_path, monkeypatch
):
    inv = _log_phase_inventory(tmp_path)
    _patch_log_discovery(monkeypatch, {"alpha-01": ["101"], "beta-01": ["201"]})
    calls = _capture_lxc_updates(monkeypatch)
    monkeypatch.setattr(driver_mod, "_load_alloy_config", lambda settings: (None, None))
    settings = GlobalSettings(
        alloy_enabled=True,
        alloy_log_overrides={"999": GuestLogOverride(mode="disabled")},
    )

    with pytest.raises(SystemExit, match="matches no discovered"):
        driver_mod.run_lxc_phase(
            settings=settings, inventory_path=inv, state_output_path=None,
            limit={"alpha-01"},
        )

    assert calls == []


def test_lxc_phase_bare_override_requires_complete_fleet_discovery(tmp_path, monkeypatch):
    from proxmox_fleet.runner import UnreachableHostError

    inv = _log_phase_inventory(tmp_path)
    calls = _capture_lxc_updates(monkeypatch)

    def _fake_discover(ex, settings, **kw):
        if ex.host == "alpha-01":
            raise UnreachableHostError("node unreachable: no route")
        return ["101"]

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)
    monkeypatch.setattr(driver_mod, "_load_alloy_config", lambda settings: (None, None))
    settings = GlobalSettings(
        alloy_enabled=True,
        alloy_log_overrides={"101": GuestLogOverride(mode="disabled")},
    )

    with pytest.raises(SystemExit, match="discovery is incomplete"):
        driver_mod.run_lxc_phase(
            settings=settings, inventory_path=inv, state_output_path=None
        )

    assert calls == []


def test_alloy_only_full_override_key_beats_bare_key_in_guest_config(tmp_path, monkeypatch):
    """A full cluster/node/id override wins over a bare id for the same guest:
    alpha-01/101 receives Sonarr's live reader even though the bare ``101`` rule
    is 'disabled', while beta-01/102 (an unrelated guest with no app override)
    still receives the normal journal base config, not Sonarr's reader."""
    inv = _log_phase_inventory(tmp_path)
    harness = _HousekeepingHarness(tmp_path)
    harness.add_node("alpha-01", ["101"])
    harness.add_node("beta-01", ["102"])
    harness.add_guest("alpha-01", "101", "sonarr")
    harness.add_guest("beta-01", "102", "other")
    alpha = harness.guest("alpha-01", "101")
    sonarr_logs = Path(alpha.guest_root) / "var/lib/sonarr/logs"
    sonarr_logs.mkdir(parents=True, exist_ok=True)
    (sonarr_logs / "sonarr.txt").write_text("sonarr log line\n")
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", harness.factory)
    base = _base("http://127.0.0.1:9")
    settings = GlobalSettings(alloy_log_overrides={
        "101": GuestLogOverride(mode="disabled"),
        # full keys are cluster/node/id (the node names differ from the clusters)
        "alpha/alpha-01/101": GuestLogOverride(mode="replace", plugins=["sonarr"]),
    })

    state = driver_mod.run_lxc_phase(
        settings=settings, inventory_path=inv, state_output_path=None,
        alloy_only=True, alloy_config=base,
    )

    assert state.failed is False
    deployed = Path(alpha.guest_root) / "etc/alloy/config.alloy"
    assert deployed.is_file()
    content = deployed.read_text()
    # The deployed guest config carries Sonarr's live reader, not the journal
    # base (which is what the bare 'disabled' rule alone would have produced).
    assert content.startswith(base.content)
    assert content != base.content
    assert "loki.source.file" in content
    assert "/var/lib/sonarr/logs/sonarr.txt" in content
    assert 'app = "sonarr"' in content
    # The real guest was configured (not merely a forwarded keyword check).
    assert any(
        call["configure"] and not call["validate_only"]
        for call in alpha.alloy_reconciles
    )
    # The colliding-but-unique other guest id still receives the managed
    # journal base config, with no Sonarr reader leaking from alpha.
    beta = harness.guest("beta-01", "102")
    beta_config = Path(beta.guest_root) / "etc/alloy/config.alloy"
    assert beta_config.is_file()
    assert beta_config.read_text() == base.content


def test_lxc_phase_unknown_override_plugin_rejected_before_workers(tmp_path, monkeypatch):
    inv = _log_phase_inventory(tmp_path)
    _patch_log_discovery(monkeypatch)
    calls = _capture_lxc_updates(monkeypatch)
    monkeypatch.setattr(driver_mod, "_load_alloy_config", lambda settings: (None, None))
    settings = GlobalSettings(
        alloy_enabled=True,
        alloy_log_overrides={
            "alpha/alpha-01/101": GuestLogOverride(
                mode="replace", plugins=["no-such-plugin"]
            )
        },
    )

    with pytest.raises(SystemExit, match="invalid alloy_log_overrides"):
        driver_mod.run_lxc_phase(
            settings=settings, inventory_path=inv, state_output_path=None
        )

    assert calls == []


def test_lxc_phase_housekeeping_exclusion_leaves_alloy_config_unmanaged(tmp_path, monkeypatch):
    """An excluded guest keeps its installed sources: no logging preparation or
    later base-config reconciliation; other guests still get the managed base."""
    inv = _log_phase_inventory(tmp_path)
    _patch_log_discovery(monkeypatch)
    calls = _capture_lxc_updates(monkeypatch)
    base = object()
    monkeypatch.setattr(driver_mod, "_load_alloy_config", lambda settings: (base, None))
    settings = GlobalSettings(
        alloy_enabled=True, lxc_housekeeping_exclude_list=["alpha/101"]
    )

    driver_mod.run_lxc_phase(
        settings=settings, inventory_path=inv, state_output_path=None
    )

    applied = {(node, lxc_id): kw["alloy_config"] for node, lxc_id, kw in calls}
    assert applied[("alpha-01", "101")] is None
    assert applied[("beta-01", "101")] is base


def test_lxc_phase_normal_logging_context_ignores_timer_scope(tmp_path, monkeypatch):
    """An Alloy-managed ordinary run prepares logging for every eligible guest:
    the paused/limited timer scope must not gate shared source preservation."""
    inv = _log_phase_inventory(tmp_path)
    _patch_log_discovery(monkeypatch)
    calls = _capture_lxc_updates(monkeypatch)
    base = object()
    monkeypatch.setattr(driver_mod, "_load_alloy_config", lambda settings: (base, None))
    settings = GlobalSettings(
        alloy_enabled=True,
        housekeeping_timer_enabled=True,
        housekeeping_timer_targets=["alpha/999"],  # neither guest is a target
        housekeeping_loki_url="http://127.0.0.1:9",
    )

    driver_mod.run_lxc_phase(
        settings=settings, inventory_path=inv, state_output_path=None
    )

    assert {kw["alloy_config"] for _, _, kw in calls} == {base}


def test_lxc_phase_guest_overrides_are_inert_when_logging_is_not_requested(
    tmp_path, monkeypatch
):
    """An invalid override cannot fail an unrelated OS-only update: overrides
    are resolved only when a logging/housekeeping pass will use them."""
    inv = _log_phase_inventory(tmp_path)
    _patch_log_discovery(monkeypatch)
    calls = _capture_lxc_updates(monkeypatch)
    settings = GlobalSettings(
        alloy_log_overrides={"101": GuestLogOverride(mode="disabled")}
    )

    state = driver_mod.run_lxc_phase(
        settings=settings, inventory_path=inv, state_output_path=None
    )

    assert not state.failed
    assert len(calls) == 2
    assert all(kw["log_override"] is None for _, _, kw in calls)


def test_run_fleet_loads_catalogue_once_and_threads_it_to_the_lxc_phase(monkeypatch):
    calls = _record_phases(monkeypatch)
    catalogue = object()
    loads: List[Any] = []
    monkeypatch.setattr(
        driver_mod, "_load_log_catalogue", lambda settings: loads.append(settings) or catalogue
    )

    rc = run_fleet(settings=GlobalSettings(apt_proxy_ip=""), inventory_path="x")

    assert rc == 0
    assert len(loads) == 1
    lxc_calls = [call for call in calls if call[0] == "lxc"]
    assert lxc_calls and lxc_calls[0][1]["catalogue"] is catalogue


def test_run_fleet_broken_catalogue_fails_before_phases_when_logging_requested(monkeypatch):
    calls = _record_phases(monkeypatch)
    monkeypatch.setattr(driver_mod, "_load_alloy_config", lambda settings: (None, None))
    monkeypatch.setattr(
        driver_mod,
        "_load_log_catalogue",
        lambda settings: (_ for _ in ()).throw(LogCatalogueError("bad manifest")),
    )

    with pytest.raises(SystemExit, match="log catalogue"):
        run_fleet(
            settings=GlobalSettings(apt_proxy_ip="", alloy_enabled=True),
            inventory_path="x",
        )

    assert calls == []


def test_run_fleet_broken_catalogue_is_soft_without_logging_request(monkeypatch):
    calls = _record_phases(monkeypatch)
    monkeypatch.setattr(
        driver_mod,
        "_load_log_catalogue",
        lambda settings: (_ for _ in ()).throw(LogCatalogueError("bad manifest")),
    )

    rc = run_fleet(settings=GlobalSettings(apt_proxy_ip=""), inventory_path="x")

    assert rc == 0
    lxc_calls = [call for call in calls if call[0] == "lxc"]
    assert lxc_calls and lxc_calls[0][1]["catalogue"] is None


# --- run_custom_phase — PVE snapshot wiring (v2) --------------------------------


def _pve_custom_inventory(tmp_path: Path) -> str:
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\npve-01 ansible_host=10.0.0.9\n"
        "[custom_hosts]\ngitea ansible_host=10.0.0.1 custom_config=gitea\n"
    )
    return str(p)


def test_custom_phase_passes_snapshot_wiring(tmp_path, monkeypatch):
    inv = _pve_custom_inventory(tmp_path)
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "update_steps": [{"name": "upgrade", "command": "do-upgrade"}],
            "health_check": {"type": "none"},
            "pve_vmid": 105,
            "pve_node": "pve-01",
        },
    )
    settings = _settings(
        tmp_path,
        pve_api_user="root@pam",
        pve_api_token_id="tk",
        pve_api_token_secret="sec",
        snapshot_retries=2,
        snapshot_retry_delay=1.5,
    )

    captured: Dict[str, Any] = {}

    def _fake_update(host, config, executor, **kw):
        captured.update(kw, host=host, config=config, executor=executor)
        from proxmox_fleet.flows.custom import CustomFlowOutcome

        return CustomFlowOutcome()

    executors: Dict[str, Any] = {}

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        executors[host] = ex
        return ex

    monkeypatch.setattr(driver_mod, "run_custom_update", _fake_update)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    run_custom_phase(settings=settings, inventory_path=inv, state_output_path=None)

    assert captured["api_params"] == {
        "api_host": "10.0.0.9",
        "api_user": "root@pam",
        "api_token_id": "tk",
        "api_token_secret": "sec",
        "timeout": 600,
        "api_timeout": 30,
    }
    assert captured["node_executor"] is executors["pve-01"]
    assert captured["snapshot_retries"] == 2
    assert captured["snapshot_retry_delay"] == 1.5


def _pve_custom_inventory_multi_cluster(tmp_path: Path) -> str:
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\n"
        "pve-01 ansible_host=10.0.0.9\n"
        "pve-02 ansible_host=10.0.0.10 cluster=beta\n"
        "[custom_hosts]\n"
        "gitea ansible_host=10.0.0.1 custom_config=gitea\n"
    )
    return str(p)


def test_custom_phase_uses_beta_cluster_creds(tmp_path, monkeypatch):
    """Task 3: a config pinned to a beta-cluster node picks up that
    cluster's pve_clusters override instead of the global pve_api_* creds."""
    inv = _pve_custom_inventory_multi_cluster(tmp_path)
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "update_steps": [{"name": "upgrade", "command": "do-upgrade"}],
            "health_check": {"type": "none"},
            "pve_vmid": 105,
            "pve_node": "pve-02",
        },
    )
    settings = _settings(
        tmp_path,
        pve_api_user="root@pam",
        pve_api_token_id="tk",
        pve_api_token_secret="sec",
        pve_clusters={
            "beta": {
                "pve_api_user": "beta-user@pve",
                "pve_api_token_id": "beta-tok",
                "pve_api_token_secret": "beta-sec",
            }
        },
    )

    captured: Dict[str, Any] = {}

    def _fake_update(host, config, executor, **kw):
        captured.update(kw, host=host, config=config, executor=executor)
        from proxmox_fleet.flows.custom import CustomFlowOutcome

        return CustomFlowOutcome()

    monkeypatch.setattr(driver_mod, "run_custom_update", _fake_update)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda host, **kw: ScriptedExecutor())

    run_custom_phase(settings=settings, inventory_path=inv, state_output_path=None)

    assert captured["api_params"] == {
        "api_host": "10.0.0.10",
        "api_user": "beta-user@pve",
        "api_token_id": "beta-tok",
        "api_token_secret": "beta-sec",
        "timeout": 600,
        "api_timeout": 30,
    }


def test_custom_phase_default_cluster_node_uses_globals_with_pve_clusters_set(tmp_path, monkeypatch):
    """A node with no cluster= (DEFAULT_CLUSTER) is unaffected by an unrelated
    beta override — back-compat within a mixed-cluster fleet."""
    inv = _pve_custom_inventory_multi_cluster(tmp_path)
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "update_steps": [{"name": "upgrade", "command": "do-upgrade"}],
            "health_check": {"type": "none"},
            "pve_vmid": 105,
            "pve_node": "pve-01",
        },
    )
    settings = _settings(
        tmp_path,
        pve_api_user="root@pam",
        pve_api_token_id="tk",
        pve_api_token_secret="sec",
        pve_clusters={
            "beta": {"pve_api_token_secret": "beta-sec"},
        },
    )

    captured: Dict[str, Any] = {}

    def _fake_update(host, config, executor, **kw):
        captured.update(kw, host=host, config=config, executor=executor)
        from proxmox_fleet.flows.custom import CustomFlowOutcome

        return CustomFlowOutcome()

    monkeypatch.setattr(driver_mod, "run_custom_update", _fake_update)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda host, **kw: ScriptedExecutor())

    run_custom_phase(settings=settings, inventory_path=inv, state_output_path=None)

    assert captured["api_params"] == {
        "api_host": "10.0.0.9",
        "api_user": "root@pam",
        "api_token_id": "tk",
        "api_token_secret": "sec",
        "timeout": 600,
        "api_timeout": 30,
    }


def test_custom_phase_no_snapshot_wiring_without_pve_vmid(tmp_path, monkeypatch):
    inv = _pve_custom_inventory(tmp_path)
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "update_steps": [{"name": "upgrade", "command": "do-upgrade"}],
            "health_check": {"type": "none"},
        },
    )
    captured: Dict[str, Any] = {}

    def _fake_update(host, config, executor, **kw):
        captured.update(kw)
        from proxmox_fleet.flows.custom import CustomFlowOutcome

        return CustomFlowOutcome()

    monkeypatch.setattr(driver_mod, "run_custom_update", _fake_update)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    run_custom_phase(settings=_settings(tmp_path), inventory_path=inv, state_output_path=None)

    assert captured["node_executor"] is None
    assert captured["api_params"] is None


def test_custom_phase_unknown_pve_node_fails_loud(tmp_path, monkeypatch):
    inv = _pve_custom_inventory(tmp_path)
    _write_config(
        tmp_path,
        "gitea",
        {
            "name": "Gitea",
            "update_steps": [{"name": "upgrade", "command": "do-upgrade"}],
            "health_check": {"type": "none"},
            "pve_vmid": "105",
            "pve_node": "pve-99",  # not in [proxmox_nodes]
        },
    )
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    with pytest.raises(SystemExit) as exc:
        run_custom_phase(settings=_settings(tmp_path), inventory_path=inv, state_output_path=None)
    assert exc.value.code == 1


# --- canary / staged rollout ----------------------------------------------------


def _remote_inventory(tmp_path: Path) -> str:
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[remote_hosts]\n"
        "canary-01 ansible_host=10.0.2.1 canary=true\n"
        "web-01 ansible_host=10.0.2.2\n"
        "web-02 ansible_host=10.0.2.3\n"
    )
    return str(p)


def _patch_remote_flow(monkeypatch, *, fail_hosts=()):
    """Stub run_remote_update, recording the order hosts ran in."""
    ran: List[str] = []

    def _fake(name, ex, settings, **kw):
        ran.append(name)
        from proxmox_fleet.flows.remote import RemoteFlowOutcome
        from proxmox_fleet.models.state import ErrorEntry, RemoteRecord

        if name in fail_hosts:
            return RemoteFlowOutcome(
                record=RemoteRecord(host=name, status="FAILED"),
                failed=True,
                error=ErrorEntry(host=name, task="upgrade", error="boom"),
            )
        return RemoteFlowOutcome(record=RemoteRecord(host=name, status="Updated"), changed=True)

    monkeypatch.setattr(driver_mod, "run_remote_update", _fake)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())
    return ran


def test_remote_canary_runs_first_then_rest(tmp_path, monkeypatch):
    ran = _patch_remote_flow(monkeypatch)
    soaked = {}
    monkeypatch.setattr(
        driver_mod, "_soak_canaries", lambda settings, kuma_map, tokens, **kw: soaked.setdefault("tokens", list(tokens))
    )
    monkeypatch.setattr(
        driver_mod,
        "_soak_canaries",
        lambda settings, kuma_map, tokens, **kw: soaked.update(tokens=list(tokens)) or None,
    )

    state = driver_mod.run_remote_phase(
        settings=GlobalSettings(), inventory_path=_remote_inventory(tmp_path), state_output_path=None
    )

    assert ran[0] == "canary-01"  # canary wave first
    assert set(ran[1:]) == {"web-01", "web-02"}
    assert soaked["tokens"] == ["canary-01"]
    assert state.failed is False


def test_remote_canary_failure_skips_rest(tmp_path, monkeypatch):
    ran = _patch_remote_flow(monkeypatch, fail_hosts={"canary-01"})

    state = driver_mod.run_remote_phase(
        settings=GlobalSettings(), inventory_path=_remote_inventory(tmp_path), state_output_path=None
    )

    assert ran == ["canary-01"]  # rest never ran
    skipped = [r for r in state.remote if r.status == "SKIPPED (canary failed)"]
    assert sorted(r.host for r in skipped) == ["web-01", "web-02"]
    assert state.failed is True


def test_remote_canary_soak_failure_skips_rest(tmp_path, monkeypatch):
    ran = _patch_remote_flow(monkeypatch)
    monkeypatch.setattr(driver_mod, "_soak_canaries", lambda *a, **kw: "canary canary-01 unhealthy after soak: down")

    state = driver_mod.run_remote_phase(
        settings=GlobalSettings(), inventory_path=_remote_inventory(tmp_path), state_output_path=None
    )

    assert ran == ["canary-01"]
    assert state.failed is True
    assert any("unhealthy after soak" in e.error for e in state.errors)
    assert sorted(r.host for r in state.remote if "SKIPPED" in r.status) == ["web-01", "web-02"]


def test_remote_no_canaries_single_wave(tmp_path, monkeypatch):
    p = tmp_path / "hosts.ini"
    p.write_text("[remote_hosts]\nweb-01 ansible_host=10.0.2.2\n")
    ran = _patch_remote_flow(monkeypatch)
    soak_called = {}
    monkeypatch.setattr(driver_mod, "_soak_canaries", lambda *a, **kw: soak_called.setdefault("yes", True))

    driver_mod.run_remote_phase(settings=GlobalSettings(), inventory_path=str(p), state_output_path=None)

    assert ran == ["web-01"]
    assert soak_called == {}  # no staging → no soak


def test_remote_canary_via_settings_list(tmp_path, monkeypatch):
    p = tmp_path / "hosts.ini"
    p.write_text("[remote_hosts]\nweb-01 ansible_host=1.1.1.1\nweb-02 ansible_host=1.1.1.2\n")
    ran = _patch_remote_flow(monkeypatch)
    monkeypatch.setattr(driver_mod, "_soak_canaries", lambda *a, **kw: None)

    driver_mod.run_remote_phase(
        settings=GlobalSettings(canary_hosts=["web-02"]), inventory_path=str(p), state_output_path=None
    )

    assert ran == ["web-02", "web-01"]


def test_remote_canary_dry_run_skips_soak(tmp_path, monkeypatch):
    ran = _patch_remote_flow(monkeypatch)
    monkeypatch.setattr(
        driver_mod, "_soak_canaries", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no soak in dry-run"))
    )

    state = driver_mod.run_remote_phase(
        settings=GlobalSettings(fleet_dry_run=True), inventory_path=_remote_inventory(tmp_path), state_output_path=None
    )

    assert len(ran) == 3  # both waves still ran
    assert state.failed is False


def test_vm_canary_failure_skips_rest_with_records(tmp_path, monkeypatch):
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\n"
        "[proxmox_vms]\n"
        "media-vm ansible_host=10.0.1.1 vmid=200 pve_node=pve-01 canary=true\n"
        "db-vm ansible_host=10.0.1.2 vmid=201 pve_node=pve-01\n"
    )
    ran: List[str] = []

    def _fake_vm_update(node_name, vmid, name, vm_ex, node_ex, settings, **kw):
        ran.append(name)
        from proxmox_fleet.flows.vm import VmFlowOutcome
        from proxmox_fleet.models.state import ErrorEntry, VmRecord

        return VmFlowOutcome(
            record=VmRecord(node=node_name, vmid=vmid, name=name, status="FAILED"),
            failed=True,
            error=ErrorEntry(host=name, task="upgrade", error="boom"),
        )

    monkeypatch.setattr(driver_mod, "run_vm_update", _fake_vm_update)
    monkeypatch.setattr(driver_mod, "_discover_vm_locations", lambda *a, **kw: {})
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    state = driver_mod.run_vm_phase(settings=GlobalSettings(), inventory_path=str(p), state_output_path=None)

    assert ran == ["media-vm"]
    skipped = [r for r in state.vm if r.status == "SKIPPED (canary failed)"]
    assert [r.name for r in skipped] == ["db-vm"]
    assert skipped[0].node == "pve-01"  # pve_node hint used for the record


def test_vm_qualified_canary_token_stages_only_its_cluster(tmp_path, monkeypatch):
    """canary_hosts=["alpha/200"] stages only alpha's vmid-200 VM as a canary;
    beta's same-vmid VM runs in the rest wave (never staged, never skipped)."""
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\n"
        "alpha-01 ansible_host=10.0.0.1 cluster=alpha\n"
        "beta-01 ansible_host=10.1.0.1 cluster=beta\n"
        "[proxmox_vms]\n"
        "alpha-vm ansible_host=10.0.1.1 vmid=200 pve_node=alpha-01\n"
        "beta-vm ansible_host=10.1.1.1 vmid=200 pve_node=beta-01\n"
    )
    ran: List[str] = []

    def _fake_vm_update(node_name, vmid, name, vm_ex, node_ex, settings, **kw):
        ran.append(name)
        from proxmox_fleet.flows.vm import VmFlowOutcome

        return VmFlowOutcome()

    monkeypatch.setattr(driver_mod, "run_vm_update", _fake_vm_update)
    monkeypatch.setattr(driver_mod, "_discover_vm_locations", lambda *a, **kw: {})
    monkeypatch.setattr(driver_mod, "_soak_canaries", lambda *a, **kw: None)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    state = driver_mod.run_vm_phase(
        settings=GlobalSettings(canary_hosts=["alpha/200"]), inventory_path=str(p), state_output_path=None
    )

    # alpha-vm is the (only) canary and runs first; beta-vm is the rest wave.
    assert ran == ["alpha-vm", "beta-vm"]
    assert not any("SKIPPED" in r.status for r in state.vm)
    assert state.failed is False


def test_vm_bare_canary_token_stages_vmid_in_every_cluster(tmp_path, monkeypatch):
    """A bare canary vmid keeps the historical behaviour: it stages that vmid
    in every cluster (back-compat)."""
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\n"
        "alpha-01 ansible_host=10.0.0.1 cluster=alpha\n"
        "beta-01 ansible_host=10.1.0.1 cluster=beta\n"
        "[proxmox_vms]\n"
        "alpha-vm ansible_host=10.0.1.1 vmid=200 pve_node=alpha-01\n"
        "beta-vm ansible_host=10.1.1.1 vmid=200 pve_node=beta-01\n"
        "other-vm ansible_host=10.1.1.2 vmid=201 pve_node=beta-01\n"
    )
    ran: List[str] = []

    def _fake_vm_update(node_name, vmid, name, vm_ex, node_ex, settings, **kw):
        ran.append(name)
        from proxmox_fleet.flows.vm import VmFlowOutcome

        return VmFlowOutcome()

    monkeypatch.setattr(driver_mod, "run_vm_update", _fake_vm_update)
    monkeypatch.setattr(driver_mod, "_discover_vm_locations", lambda *a, **kw: {})
    monkeypatch.setattr(driver_mod, "_soak_canaries", lambda *a, **kw: None)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    driver_mod.run_vm_phase(
        settings=GlobalSettings(canary_hosts=["200"], vm_forks=1), inventory_path=str(p), state_output_path=None
    )

    # Both vmid-200 VMs form the canary wave; other-vm is the rest wave.
    assert ran == ["alpha-vm", "beta-vm", "other-vm"]


def test_lxc_canary_id_failure_skips_rest_across_nodes(tmp_path, monkeypatch):
    p = tmp_path / "hosts.ini"
    p.write_text("[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\npve-02 ansible_host=10.0.0.2\n")
    per_node_ids = {"pve-01": ["101", "102"], "pve-02": ["201"]}
    ran: List[str] = []

    def _fake_discover(ex, settings, **kw):
        return per_node_ids[ex.host]

    def _fake_lxc_update(node_name, lxc_id, ex, settings, **kw):
        ran.append(lxc_id)
        from proxmox_fleet.flows.lxc import LxcFlowOutcome
        from proxmox_fleet.models.state import ErrorEntry, LxcRecord

        return LxcFlowOutcome(
            record=LxcRecord(node=node_name, name=f"ct{lxc_id}", id=lxc_id, app="FAILED"),
            failed=True,
            error=ErrorEntry(host=lxc_id, task="update", error="boom"),
        )

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr(driver_mod, "run_lxc_update", _fake_lxc_update)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    state = driver_mod.run_lxc_phase(
        settings=GlobalSettings(canary_hosts=["201"]), inventory_path=str(p), state_output_path=None
    )

    assert ran == ["201"]  # canary wave only
    skipped = [r for r in state.lxc if r.app == "SKIPPED (canary failed)"]
    assert sorted(r.id for r in skipped) == ["101", "102"]
    assert all(r.snap is False for r in skipped)


def test_lxc_canary_success_runs_rest(tmp_path, monkeypatch):
    p = tmp_path / "hosts.ini"
    p.write_text("[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\n")
    ran: List[str] = []

    def _fake_lxc_update(node_name, lxc_id, ex, settings, **kw):
        ran.append(lxc_id)
        from proxmox_fleet.flows.lxc import LxcFlowOutcome

        return LxcFlowOutcome()

    monkeypatch.setattr(driver_mod, "_discover_lxcs", lambda ex, s, **kw: ["101", "102", "103"])
    monkeypatch.setattr(driver_mod, "run_lxc_update", _fake_lxc_update)
    monkeypatch.setattr(driver_mod, "_soak_canaries", lambda *a, **kw: None)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    state = driver_mod.run_lxc_phase(
        settings=GlobalSettings(canary_hosts=["102"]), inventory_path=str(p), state_output_path=None
    )

    assert ran == ["102", "101", "103"]  # canary first, then the rest
    assert state.failed is False


def test_lxc_discovery_failure_does_not_trip_canary_gate(tmp_path, monkeypatch):
    """A discovery error on one node must not abort the canary waves."""
    p = tmp_path / "hosts.ini"
    p.write_text("[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\npve-bad ansible_host=10.0.0.9\n")
    ran: List[str] = []

    def _fake_discover(ex, settings, **kw):
        if ex.host == "pve-bad":
            raise RuntimeError("ssh down")
        return ["101", "102"]

    def _fake_lxc_update(node_name, lxc_id, ex, settings, **kw):
        ran.append(lxc_id)
        from proxmox_fleet.flows.lxc import LxcFlowOutcome

        return LxcFlowOutcome()

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr(driver_mod, "run_lxc_update", _fake_lxc_update)
    monkeypatch.setattr(driver_mod, "_soak_canaries", lambda *a, **kw: None)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    state = driver_mod.run_lxc_phase(
        settings=GlobalSettings(canary_hosts=["101"]), inventory_path=str(p), state_output_path=None
    )

    assert state.failed is True  # discovery error recorded
    assert sorted(ran) == ["101", "102"]  # both waves still ran
    assert not any("SKIPPED" in r.app for r in state.lxc)


# ---------------------------------------------------------------------------
# Multi-cluster qualified ids (Task 1) — --limit and canary staging
# ---------------------------------------------------------------------------


def _two_cluster_inventory(tmp_path) -> str:
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\nalpha-01 ansible_host=10.0.0.1 cluster=alpha\nbeta-01 ansible_host=10.1.0.1 cluster=beta\n"
    )
    return str(p)


def test_lxc_phase_qualified_limit_runs_only_that_cluster(tmp_path, monkeypatch):
    p = _two_cluster_inventory(tmp_path)
    ran: List[str] = []

    def _fake_discover(ex, settings, **kw):
        return ["101"]  # both clusters happen to have a container 101

    def _fake_lxc_update(node_name, lxc_id, ex, settings, **kw):
        ran.append(f"{node_name}/{lxc_id}")
        from proxmox_fleet.flows.lxc import LxcFlowOutcome

        return LxcFlowOutcome()

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr(driver_mod, "run_lxc_update", _fake_lxc_update)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    driver_mod.run_lxc_phase(settings=GlobalSettings(), inventory_path=p, state_output_path=None, limit={"alpha/101"})

    assert ran == ["alpha-01/101"]  # beta's container 101 never ran


def test_lxc_phase_bare_limit_runs_id_in_every_cluster(tmp_path, monkeypatch):
    p = _two_cluster_inventory(tmp_path)
    ran: List[str] = []

    def _fake_discover(ex, settings, **kw):
        return ["101"]

    def _fake_lxc_update(node_name, lxc_id, ex, settings, **kw):
        ran.append(f"{node_name}/{lxc_id}")
        from proxmox_fleet.flows.lxc import LxcFlowOutcome

        return LxcFlowOutcome()

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr(driver_mod, "run_lxc_update", _fake_lxc_update)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    driver_mod.run_lxc_phase(settings=GlobalSettings(), inventory_path=p, state_output_path=None, limit={"101"})

    assert sorted(ran) == ["alpha-01/101", "beta-01/101"]  # bare id → both clusters


def test_lxc_phase_qualified_canary_stages_only_its_cluster(tmp_path, monkeypatch):
    p = _two_cluster_inventory(tmp_path)
    ran: List[str] = []

    def _fake_discover(ex, settings, **kw):
        return ["101"]  # both clusters have a container 101

    def _fake_lxc_update(node_name, lxc_id, ex, settings, **kw):
        ran.append(f"{node_name}/{lxc_id}")
        from proxmox_fleet.flows.lxc import LxcFlowOutcome

        return LxcFlowOutcome()

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr(driver_mod, "run_lxc_update", _fake_lxc_update)
    monkeypatch.setattr(driver_mod, "_soak_canaries", lambda *a, **kw: None)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    state = driver_mod.run_lxc_phase(
        settings=GlobalSettings(canary_hosts=["alpha/101"]), inventory_path=p, state_output_path=None
    )

    # Only alpha's 101 is a canary — it runs first; beta's 101 runs in the
    # (single) rest wave, never marked SKIPPED.
    assert ran[0] == "alpha-01/101"
    assert sorted(ran) == ["alpha-01/101", "beta-01/101"]
    assert not any("SKIPPED" in r.app for r in state.lxc)


def test_lxc_phase_qualified_canary_failure_skips_only_its_cluster(tmp_path, monkeypatch):
    p = _two_cluster_inventory(tmp_path)
    ran: List[str] = []

    def _fake_discover(ex, settings, **kw):
        return ["101"]

    def _fake_lxc_update(node_name, lxc_id, ex, settings, **kw):
        ran.append(f"{node_name}/{lxc_id}")
        from proxmox_fleet.flows.lxc import LxcFlowOutcome
        from proxmox_fleet.models.state import ErrorEntry, LxcRecord

        if node_name == "alpha-01":
            return LxcFlowOutcome(
                record=LxcRecord(node=node_name, name="ct101", id=lxc_id, app="FAILED"),
                failed=True,
                error=ErrorEntry(host=lxc_id, task="update", error="boom"),
            )
        return LxcFlowOutcome()

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr(driver_mod, "run_lxc_update", _fake_lxc_update)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    state = driver_mod.run_lxc_phase(
        settings=GlobalSettings(canary_hosts=["alpha/101"]), inventory_path=p, state_output_path=None
    )

    # alpha's canary failed; beta was never staged as a canary at all, so its
    # container is skipped along with the rest of the (single) canary wave.
    assert ran == ["alpha-01/101"]
    skipped = [r for r in state.lxc if r.app == "SKIPPED (canary failed)"]
    assert [(r.node, r.id) for r in skipped] == [("beta-01", "101")]


# --- _soak_canaries --------------------------------------------------------------


def test_soak_sleeps_then_checks(monkeypatch):
    slept: List[float] = []
    polled: List[str] = []

    def _fake_poll(fetch, pred, **kw):
        polled.append("x")
        return {"heartbeatList": {}}

    monkeypatch.setattr(driver_mod.http, "poll_until", _fake_poll)
    settings = GlobalSettings(canary_soak_minutes=2, kuma_url="http://kuma", kuma_slug="fleet")
    err = driver_mod._soak_canaries(settings, {"101": "5"}, ["101", "102"], _sleep=slept.append)
    assert err is None
    assert slept == [120.0]
    assert len(polled) == 1  # only the mapped canary is polled


def test_soak_returns_error_on_unhealthy(monkeypatch):
    def _boom(fetch, pred, **kw):
        raise TimeoutError("monitor down")

    monkeypatch.setattr(driver_mod.http, "poll_until", _boom)
    settings = GlobalSettings(kuma_url="http://kuma", kuma_slug="fleet")
    err = driver_mod._soak_canaries(settings, {"101": "5"}, ["101"], _sleep=lambda s: None)
    assert err is not None and "101" in err


def test_soak_no_kuma_url_is_noop():
    err = driver_mod._soak_canaries(GlobalSettings(), {"101": "5"}, ["101"], _sleep=lambda s: None)
    assert err is None


# ---------------------------------------------------------------------------
# _discover_vm_locations — multi-node fallback
# ---------------------------------------------------------------------------

_DISC_NODES = [
    {"name": "pve-01", "ansible_host": "10.0.0.1"},
    {"name": "pve-02", "ansible_host": "10.0.0.2"},
]
_DISC_RESOURCES = [{"vmid": 200, "node": "pve-02"}, {"vmid": 201, "node": "pve-03"}]


def _disc_executor(responses: Dict[str, PrimitiveResult], calls: List[str]):
    """Factory monkeypatched over driver.RunnerExecutor for discovery tests."""

    class _Exec:
        def __init__(self, host, **kw):
            calls.append(host)
            self._res = responses[host]

        def run_shell(self, cmd, **kw):
            return self._res

    return _Exec


def test_discover_vm_locations_falls_back_to_next_node(monkeypatch, capsys):
    calls: List[str] = []
    monkeypatch.setattr(
        "proxmox_fleet.driver.RunnerExecutor",
        _disc_executor(
            {
                "pve-01": PrimitiveResult(rc=4, failed=True, stderr="no route to host"),
                "pve-02": PrimitiveResult(rc=0, stdout=json.dumps(_DISC_RESOURCES)),
            },
            calls,
        ),
    )

    got = driver_mod._discover_vm_locations(_DISC_NODES, inventory_path="hosts.ini")

    assert got == {("default", "200"): ("pve-02", "10.0.0.2"), ("default", "201"): ("pve-03", "pve-03")}
    assert calls == ["pve-01", "pve-02"]
    assert "via pve-01 failed" in capsys.readouterr().err


def test_discover_vm_locations_first_node_ok_asks_no_others(monkeypatch):
    calls: List[str] = []
    monkeypatch.setattr(
        "proxmox_fleet.driver.RunnerExecutor",
        _disc_executor(
            {
                "pve-01": PrimitiveResult(rc=0, stdout=json.dumps(_DISC_RESOURCES)),
                "pve-02": PrimitiveResult(rc=0, stdout="[]"),
            },
            calls,
        ),
    )

    got = driver_mod._discover_vm_locations(_DISC_NODES, inventory_path="hosts.ini")

    assert got[("default", "200")] == ("pve-02", "10.0.0.2")
    assert calls == ["pve-01"]


def test_discover_vm_locations_all_nodes_down_returns_empty(monkeypatch, capsys):
    calls: List[str] = []
    monkeypatch.setattr(
        "proxmox_fleet.driver.RunnerExecutor",
        _disc_executor(
            {
                "pve-01": PrimitiveResult(rc=4, failed=True, stderr="no route to host"),
                "pve-02": PrimitiveResult(rc=0, stdout="not json"),
            },
            calls,
        ),
    )

    got = driver_mod._discover_vm_locations(_DISC_NODES, inventory_path="hosts.ini")

    assert got == {}
    assert calls == ["pve-01", "pve-02"]
    err = capsys.readouterr().err
    assert "via pve-01 failed" in err and "via pve-02 failed" in err


# ---------------------------------------------------------------------------
# Unreachable-node tolerance (quorum-gated skip instead of run failure)
# ---------------------------------------------------------------------------


def _two_node_inventory(tmp_path) -> str:
    p = tmp_path / "hosts.ini"
    p.write_text("[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\npve-02 ansible_host=10.0.0.2\n")
    return str(p)


def test_cluster_quorate_asks_first_answering_node(monkeypatch):
    class _Exec:
        def __init__(self, host, **kw):
            self.host = host

        def run_shell(self, cmd, **kw):
            if self.host == "pve-01":
                return PrimitiveResult(rc=4, failed=True, unreachable=True)
            return PrimitiveResult(
                rc=0,
                stdout=json.dumps([{"type": "cluster", "quorate": 1}, {"type": "node", "name": "pve-02"}]),
            )

    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _Exec)
    nodes = [{"name": "pve-01", "ansible_host": "10.0.0.1"}, {"name": "pve-02", "ansible_host": "10.0.0.2"}]
    assert driver_mod._cluster_quorate(nodes, inventory_path="hosts.ini", skip={"pve-01"}) is True
    # Not-quorate cluster reports 0
    monkeypatch.setattr(
        "proxmox_fleet.driver.RunnerExecutor",
        lambda *a, **kw: type(
            "E",
            (),
            {
                "run_shell": lambda self, cmd, **kw2: PrimitiveResult(
                    rc=0, stdout=json.dumps([{"type": "cluster", "quorate": 0}])
                )
            },
        )(),
    )
    assert driver_mod._cluster_quorate(nodes, inventory_path="hosts.ini", skip=set()) is False


def test_cluster_quorate_standalone_and_silent(monkeypatch):
    # Standalone node: no cluster entry → quorum doesn't apply → True.
    monkeypatch.setattr(
        "proxmox_fleet.driver.RunnerExecutor",
        lambda *a, **kw: type(
            "E",
            (),
            {
                "run_shell": lambda self, cmd, **kw2: PrimitiveResult(
                    rc=0, stdout=json.dumps([{"type": "node", "name": "pve-01"}])
                )
            },
        )(),
    )
    nodes = [{"name": "pve-01", "ansible_host": "10.0.0.1"}]
    assert driver_mod._cluster_quorate(nodes, inventory_path="hosts.ini", skip=set()) is True
    # Nobody answers → None.
    monkeypatch.setattr(
        "proxmox_fleet.driver.RunnerExecutor",
        lambda *a, **kw: type(
            "E", (), {"run_shell": lambda self, cmd, **kw2: PrimitiveResult(rc=4, failed=True, unreachable=True)}
        )(),
    )
    assert driver_mod._cluster_quorate(nodes, inventory_path="hosts.ini", skip=set()) is None


def test_lxc_phase_unreachable_node_warns_when_quorate(tmp_path, monkeypatch):
    from proxmox_fleet.flows.lxc import LxcFlowOutcome
    from proxmox_fleet.runner import UnreachableHostError

    inv = _two_node_inventory(tmp_path)
    ran: List[str] = []

    def _fake_discover(ex, settings, **kw):
        if ex.host == "pve-01":
            raise UnreachableHostError("node unreachable: No route to host")
        return ["201"]

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr(driver_mod, "_cluster_quorate", lambda *a, **kw: True)
    monkeypatch.setattr(
        driver_mod,
        "run_lxc_update",
        lambda node, lxc_id, ex, settings, **kw: ran.append(f"{node}/{lxc_id}") or LxcFlowOutcome(),
    )
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    state = driver_mod.run_lxc_phase(settings=GlobalSettings(), inventory_path=inv, state_output_path=None)

    assert not state.failed
    assert state.errors == []
    assert len(state.warnings) == 1
    assert state.warnings[0].host == "pve-01"
    assert "unreachable" in state.warnings[0].warning
    assert ran == ["pve-02/201"]


def test_lxc_phase_unreachable_node_fails_without_quorum(tmp_path, monkeypatch):
    from proxmox_fleet.runner import UnreachableHostError

    inv = _two_node_inventory(tmp_path)

    def _fake_discover(ex, settings, **kw):
        if ex.host == "pve-01":
            raise UnreachableHostError("node unreachable: No route to host")
        return []

    def _fake_executor(host, **kw):
        ex = ScriptedExecutor()
        ex.host = host
        return ex

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr(driver_mod, "_cluster_quorate", lambda *a, **kw: False)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _fake_executor)

    state = driver_mod.run_lxc_phase(settings=GlobalSettings(), inventory_path=inv, state_output_path=None)

    assert state.failed
    assert state.warnings == []
    assert len(state.errors) == 1
    assert "NOT quorate" in state.errors[0].error


def test_node_phase_skips_unreachable_node_and_continues(tmp_path, monkeypatch):
    from proxmox_fleet.flows.node import NodeFlowOutcome
    from proxmox_fleet.models.state import ErrorEntry, NodeRecord as NR

    inv = _two_node_inventory(tmp_path)

    def _fake_node_update(node_name, executor, settings, **kw):
        if node_name == "pve-01":
            return NodeFlowOutcome(
                record=NR(node=node_name, status="FAILED"),
                failed=True,
                error=ErrorEntry(
                    host=node_name,
                    task="apt dist-upgrade",
                    error='Data could not be sent to remote host "10.0.0.1": No route to host',
                ),
            )
        return NodeFlowOutcome(record=NR(node=node_name, status="UPDATED"), changed=True)

    monkeypatch.setattr(driver_mod, "run_node_update", _fake_node_update)
    monkeypatch.setattr(driver_mod, "_cluster_quorate", lambda *a, **kw: True)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    state = driver_mod.run_node_phase(
        settings=GlobalSettings(), inventory_path=inv, state_output_path=None, include_manager=False
    )

    assert not state.failed
    assert [(r.node, r.status) for r in state.node] == [("pve-01", "SKIPPED (unreachable)"), ("pve-02", "UPDATED")]
    assert len(state.warnings) == 1
    assert state.warnings[0].host == "pve-01"
    assert state.errors == []


def test_node_phase_unreachable_without_quorum_still_aborts(tmp_path, monkeypatch):
    from proxmox_fleet.flows.node import NodeFlowOutcome
    from proxmox_fleet.models.state import ErrorEntry, NodeRecord as NR

    inv = _two_node_inventory(tmp_path)
    ran: List[str] = []

    def _fake_node_update(node_name, executor, settings, **kw):
        ran.append(node_name)
        return NodeFlowOutcome(
            record=NR(node=node_name, status="FAILED"),
            failed=True,
            error=ErrorEntry(host=node_name, task="apt dist-upgrade", error="No route to host"),
        )

    monkeypatch.setattr(driver_mod, "run_node_update", _fake_node_update)
    monkeypatch.setattr(driver_mod, "_cluster_quorate", lambda *a, **kw: False)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    state = driver_mod.run_node_phase(
        settings=GlobalSettings(), inventory_path=inv, state_output_path=None, include_manager=False
    )

    assert state.failed
    assert ran == ["pve-01"]  # aborted on first failure as before


def test_node_phase_real_failure_still_aborts(tmp_path, monkeypatch):
    from proxmox_fleet.flows.node import NodeFlowOutcome
    from proxmox_fleet.models.state import ErrorEntry, NodeRecord as NR

    inv = _two_node_inventory(tmp_path)
    ran: List[str] = []

    def _fake_node_update(node_name, executor, settings, **kw):
        ran.append(node_name)
        return NodeFlowOutcome(
            record=NR(node=node_name, status="FAILED"),
            failed=True,
            error=ErrorEntry(host=node_name, task="apt dist-upgrade", error="dpkg was interrupted"),
        )

    quorum_calls: List[str] = []
    monkeypatch.setattr(driver_mod, "run_node_update", _fake_node_update)
    monkeypatch.setattr(driver_mod, "_cluster_quorate", lambda *a, **kw: quorum_calls.append("x") or True)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    state = driver_mod.run_node_phase(
        settings=GlobalSettings(), inventory_path=inv, state_output_path=None, include_manager=False
    )

    assert state.failed
    assert ran == ["pve-01"]
    assert quorum_calls == []  # non-unreachable failures never probe quorum


# ---------------------------------------------------------------------------
# Quorum checks must stay inside the unreachable node's own cluster (Task 4)
# ---------------------------------------------------------------------------


def test_cluster_quorate_scopes_to_given_cluster(monkeypatch):
    """A sibling cluster's quorate answer must not leak into another cluster's verdict."""

    class _Exec:
        def __init__(self, host, **kw):
            self.host = host

        def run_shell(self, cmd, **kw):
            if self.host == "beta-01":
                return PrimitiveResult(rc=0, stdout=json.dumps([{"type": "cluster", "quorate": 1}]))
            # alpha nodes never answer.
            return PrimitiveResult(rc=4, failed=True, unreachable=True)

    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _Exec)
    nodes = [
        {"name": "beta-01", "ansible_host": "10.1.0.1", "cluster": "beta"},
        {"name": "alpha-01", "ansible_host": "10.0.0.1", "cluster": "alpha"},
        {"name": "alpha-02", "ansible_host": "10.0.0.2", "cluster": "alpha"},
    ]
    # Back-compat: cluster=None (default) considers every node in inventory
    # order — beta-01 answers first, so the (meaningless, cross-cluster) True
    # is what the old code returned.
    assert driver_mod._cluster_quorate(nodes, inventory_path="hosts.ini", skip=set()) is True
    # With cluster="alpha", beta-01 must be excluded from consideration — no
    # alpha node ever answers, so the verdict is None, not beta's True.
    assert driver_mod._cluster_quorate(nodes, inventory_path="hosts.ini", skip=set(), cluster="alpha") is None


def _mc_quorum_inventory(tmp_path: Path) -> str:
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\n"
        "beta-01 ansible_host=10.1.0.1 cluster=beta\n"
        "alpha-01 ansible_host=10.0.0.1 cluster=alpha\n"
        "alpha-02 ansible_host=10.0.0.2 cluster=alpha\n"
        "alpha-03 ansible_host=10.0.0.3 cluster=alpha\n"
    )
    return str(p)


def test_lxc_phase_cross_cluster_unreachable_not_tolerated_by_other_cluster_quorum(tmp_path, monkeypatch):
    """alpha-01/alpha-02 unreachable; beta-01 quorate; alpha-03 (still up) reports
    NOT quorate. Beta's healthy answer must never rescue alpha's nodes — this is
    the exact bug: with unscoped quorum, beta-01 (first in inventory order)
    answering quorate=True previously made alpha's unreachable nodes tolerated.
    """
    from proxmox_fleet.runner import UnreachableHostError

    inv = _mc_quorum_inventory(tmp_path)

    def _fake_discover(ex, settings, **kw):
        if ex.host in ("alpha-01", "alpha-02"):
            raise UnreachableHostError("node unreachable: No route to host")
        return []

    quorum_responses = {
        "beta-01": PrimitiveResult(rc=0, stdout=json.dumps([{"type": "cluster", "quorate": 1}])),
        "alpha-03": PrimitiveResult(rc=0, stdout=json.dumps([{"type": "cluster", "quorate": 0}])),
    }

    class _McExec:
        def __init__(self, host, **kw):
            self.host = host

        def run_shell(self, cmd, **kw):
            return quorum_responses.get(self.host, PrimitiveResult(rc=4, failed=True, unreachable=True))

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _McExec)

    state = driver_mod.run_lxc_phase(settings=GlobalSettings(), inventory_path=inv, state_output_path=None)

    assert state.failed
    assert state.warnings == []  # never tolerated on the strength of beta's quorum
    alpha_hosts = {e.host for e in state.errors}
    assert alpha_hosts == {"alpha-01", "alpha-02"}
    for e in state.errors:
        assert "NOT quorate" in e.error


def test_lxc_phase_single_cluster_unreachable_still_tolerated_when_quorate(tmp_path, monkeypatch):
    """Regression: an inventory with no cluster= vars (everything DEFAULT_CLUSTER)
    must behave exactly as before — unreachable node tolerated-as-skipped when
    the (whole, single) cluster is still quorate. Exercises the real
    (unmocked) _cluster_quorate to prove the cluster filter is a no-op here.
    """
    from proxmox_fleet.runner import UnreachableHostError

    inv = _two_node_inventory(tmp_path)  # pve-01, pve-02 — no cluster= vars

    def _fake_discover(ex, settings, **kw):
        if ex.host == "pve-01":
            raise UnreachableHostError("node unreachable: No route to host")
        return []

    class _Exec:
        def __init__(self, host, **kw):
            self.host = host

        def run_shell(self, cmd, **kw):
            if self.host == "pve-02":
                return PrimitiveResult(rc=0, stdout=json.dumps([{"type": "cluster", "quorate": 1}]))
            return PrimitiveResult(rc=4, failed=True, unreachable=True)

    monkeypatch.setattr(driver_mod, "_discover_lxcs", _fake_discover)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", _Exec)

    state = driver_mod.run_lxc_phase(settings=GlobalSettings(), inventory_path=inv, state_output_path=None)

    assert not state.failed
    assert state.errors == []
    assert len(state.warnings) == 1
    assert state.warnings[0].host == "pve-01"
    assert "unreachable" in state.warnings[0].warning


def test_node_phase_quorum_check_scoped_to_failing_node_cluster(tmp_path, monkeypatch):
    """The node-phase serial-loop _cluster_quorate call must pass the failing
    node's own cluster, not fall back to the whole inventory."""
    from proxmox_fleet.flows.node import NodeFlowOutcome
    from proxmox_fleet.models.state import ErrorEntry, NodeRecord as NR

    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\nalpha-01 ansible_host=10.0.0.1 cluster=alpha\nbeta-01 ansible_host=10.1.0.1 cluster=beta\n"
    )
    inv = str(p)

    def _fake_node_update(node_name, executor, settings, **kw):
        return NodeFlowOutcome(
            record=NR(node=node_name, status="FAILED"),
            failed=True,
            error=ErrorEntry(host=node_name, task="apt dist-upgrade", error="No route to host"),
        )

    calls: List[Any] = []

    def _fake_quorate(nodes, *, inventory_path, skip, cluster=None):
        calls.append((skip, cluster))
        return True

    monkeypatch.setattr(driver_mod, "run_node_update", _fake_node_update)
    monkeypatch.setattr(driver_mod, "_cluster_quorate", _fake_quorate)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    state = driver_mod.run_node_phase(
        settings=GlobalSettings(), inventory_path=inv, state_output_path=None, include_manager=False
    )

    assert not state.failed  # both tolerated as skipped (quorate stubbed True)
    assert calls == [({"alpha-01"}, "alpha"), ({"beta-01"}, "beta")]


# ---------------------------------------------------------------------------
# _discover_vm_locations — multi-cluster
# ---------------------------------------------------------------------------

_MC_NODES = [
    {"name": "alpha-01", "ansible_host": "10.0.0.1", "cluster": "alpha"},
    {"name": "alpha-02", "ansible_host": "10.0.0.2", "cluster": "alpha"},
    {"name": "beta-01", "ansible_host": "10.1.0.1", "cluster": "beta"},
]


def test_discover_vm_locations_queries_each_cluster(monkeypatch):
    """One pvesh walk per cluster; a shared vmid keeps both entries."""
    calls: List[str] = []
    monkeypatch.setattr(
        "proxmox_fleet.driver.RunnerExecutor",
        _disc_executor(
            {
                "alpha-01": PrimitiveResult(rc=0, stdout=json.dumps([{"vmid": 101, "node": "alpha-01"}])),
                "beta-01": PrimitiveResult(
                    rc=0, stdout=json.dumps([{"vmid": 101, "node": "beta-01"}, {"vmid": 300, "node": "beta-01"}])
                ),
            },
            calls,
        ),
    )

    got = driver_mod._discover_vm_locations(_MC_NODES, inventory_path="hosts.ini")

    assert calls == ["alpha-01", "beta-01"]  # one query per cluster
    assert got == {
        ("alpha", "101"): ("alpha-01", "10.0.0.1"),
        ("beta", "101"): ("beta-01", "10.1.0.1"),
        ("beta", "300"): ("beta-01", "10.1.0.1"),
    }


def test_discover_vm_locations_per_cluster_fallthrough(monkeypatch, capsys):
    """A dead first node blinds only its own cluster's first attempt."""
    calls: List[str] = []
    monkeypatch.setattr(
        "proxmox_fleet.driver.RunnerExecutor",
        _disc_executor(
            {
                "alpha-01": PrimitiveResult(rc=4, failed=True, stderr="no route to host"),
                "alpha-02": PrimitiveResult(rc=0, stdout=json.dumps([{"vmid": 200, "node": "alpha-02"}])),
                "beta-01": PrimitiveResult(rc=0, stdout=json.dumps([{"vmid": 200, "node": "beta-01"}])),
            },
            calls,
        ),
    )

    got = driver_mod._discover_vm_locations(_MC_NODES, inventory_path="hosts.ini")

    assert calls == ["alpha-01", "alpha-02", "beta-01"]
    assert got[("alpha", "200")] == ("alpha-02", "10.0.0.2")
    assert got[("beta", "200")] == ("beta-01", "10.1.0.1")
    assert "cluster 'alpha' via alpha-01 failed" in capsys.readouterr().err


def test_discover_vm_locations_one_cluster_down_other_survives(monkeypatch):
    calls: List[str] = []
    monkeypatch.setattr(
        "proxmox_fleet.driver.RunnerExecutor",
        _disc_executor(
            {
                "alpha-01": PrimitiveResult(rc=4, failed=True, stderr="down"),
                "alpha-02": PrimitiveResult(rc=4, failed=True, stderr="down"),
                "beta-01": PrimitiveResult(rc=0, stdout=json.dumps([{"vmid": 300, "node": "beta-01"}])),
            },
            calls,
        ),
    )

    got = driver_mod._discover_vm_locations(_MC_NODES, inventory_path="hosts.ini")

    assert got == {("beta", "300"): ("beta-01", "10.1.0.1")}


# ---------------------------------------------------------------------------
# _resolve_vm_cluster
# ---------------------------------------------------------------------------

_MC_NODE_CLUSTERS = {"alpha-01": "alpha", "alpha-02": "alpha", "beta-01": "beta"}


def _vm_spec(**kw):
    defaults: Dict[str, Any] = dict(
        name="vm-x", ansible_host="10.0.1.1", vmid="101", pve_node=""
    )
    defaults.update(kw)
    return VmSpec(**defaults)


def test_resolve_vm_cluster_explicit_var_wins():
    locations = {("alpha", "101"): ("alpha-01", "10.0.0.1")}
    spec = _vm_spec(cluster="beta", pve_node="alpha-01")
    assert driver_mod._resolve_vm_cluster(spec, _MC_NODE_CLUSTERS, locations) == "beta"


def test_resolve_vm_cluster_from_pve_node():
    spec = _vm_spec(pve_node="beta-01")
    assert driver_mod._resolve_vm_cluster(spec, _MC_NODE_CLUSTERS, {}) == "beta"


def test_resolve_vm_cluster_single_discovery_hit():
    locations = {("alpha", "101"): ("alpha-01", "10.0.0.1"), ("beta", "300"): ("beta-01", "10.1.0.1")}
    assert driver_mod._resolve_vm_cluster(_vm_spec(), _MC_NODE_CLUSTERS, locations) == "alpha"


def test_resolve_vm_cluster_ambiguous_raises():
    locations = {("alpha", "101"): ("alpha-01", "10.0.0.1"), ("beta", "101"): ("beta-01", "10.1.0.1")}
    with pytest.raises(RuntimeError, match="alpha, beta"):
        driver_mod._resolve_vm_cluster(_vm_spec(), _MC_NODE_CLUSTERS, locations)


def test_resolve_vm_cluster_undiscovered_defaults():
    assert driver_mod._resolve_vm_cluster(_vm_spec(), _MC_NODE_CLUSTERS, {}) == "default"


def test_vm_phase_ambiguous_vmid_becomes_failed_record(tmp_path, monkeypatch):
    """An ambiguous shared vmid fails that VM loudly instead of guessing a node."""
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\n"
        "alpha-01 ansible_host=10.0.0.1 cluster=alpha\n"
        "beta-01 ansible_host=10.1.0.1 cluster=beta\n"
        "[proxmox_vms]\n"
        "mystery-vm ansible_host=10.0.1.1 vmid=101\n"
    )
    monkeypatch.setattr(
        driver_mod,
        "_discover_vm_locations",
        lambda *a, **kw: {
            ("alpha", "101"): ("alpha-01", "10.0.0.1"),
            ("beta", "101"): ("beta-01", "10.1.0.1"),
        },
    )
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    state = driver_mod.run_vm_phase(settings=GlobalSettings(), inventory_path=str(p), state_output_path=None)

    assert state.failed is True
    assert any("set cluster= or pve_node=" in e.error for e in state.errors)


def test_vm_phase_shared_vmid_targets_own_cluster_node(tmp_path, monkeypatch):
    """Two clusters' vmid 101 must each be driven against their own node."""
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\n"
        "alpha-01 ansible_host=10.0.0.1 cluster=alpha\n"
        "beta-01 ansible_host=10.1.0.1 cluster=beta\n"
        "[proxmox_vms]\n"
        "vm-a ansible_host=10.0.1.1 vmid=101 cluster=alpha\n"
        "vm-b ansible_host=10.1.1.1 vmid=101 cluster=beta\n"
    )
    monkeypatch.setattr(
        driver_mod,
        "_discover_vm_locations",
        lambda *a, **kw: {
            ("alpha", "101"): ("alpha-01", "10.0.0.1"),
            ("beta", "101"): ("beta-01", "10.1.0.1"),
        },
    )
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", lambda *a, **kw: ScriptedExecutor())

    targeted: List[tuple] = []

    def _fake_vm_update(node_name, vmid, name, vm_ex, node_ex, settings, **kw):
        targeted.append((name, node_name, kw.get("api_host"), kw.get("cluster")))
        return VmFlowOutcome()

    monkeypatch.setattr(driver_mod, "run_vm_update", _fake_vm_update)

    state = driver_mod.run_vm_phase(settings=GlobalSettings(), inventory_path=str(p), state_output_path=None)

    assert state.failed is False
    assert sorted(targeted) == [
        ("vm-a", "alpha-01", "10.0.0.1", "alpha"),
        ("vm-b", "beta-01", "10.1.0.1", "beta"),
    ]


# --------------------------------------------------------------------------- #
# housekeeping-only mode — driver orchestration (behavioural)
# --------------------------------------------------------------------------- #
#
# These tests drive the real ``run_lxc_phase(housekeeping_only=True)`` path:
# node discovery runs through the executor's ``run_shell`` transport (never a
# patched ``_discover_lxcs``), and each container is maintained by the real
# ``proxmox_fleet.housekeeping`` policy against the temporary cache roots and
# SQLite checkpoint it reports.  Update/snapshot/reboot primitives fail at the
# execution layer, so a maintenance run that strayed into the update flow breaks
# the test instead of passing over a mocked producer.


def _two_cluster_inventory_hk(tmp_path) -> str:
    p = tmp_path / "hosts.ini"
    p.write_text(
        "[proxmox_nodes]\nalpha-01 ansible_host=10.0.0.1 cluster=alpha\n"
        "beta-01 ansible_host=10.1.0.1 cluster=beta\n",
        encoding="utf-8",
    )
    return str(p)


class _ForbiddenNode:
    """Executor for a host that housekeeping-only mode must never touch."""

    def __init__(self, host: str, harness: "_HousekeepingHarness") -> None:
        self.host = host
        self._harness = harness

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)

        def _refuse(*args: Any, **kw: Any) -> Any:
            self._harness.forbidden.append(f"{self.host}:{name}")
            pytest.fail(f"{self.host}.{name} reached the execution layer in housekeeping-only mode")

        return _refuse


class _HousekeepingNode:
    """Node executor whose per-guest adapters run the real housekeeping helper."""

    def __init__(self, harness: "_HousekeepingHarness", node: str, ids: List[str]) -> None:
        self.harness = harness
        self.host = node
        self.node = node
        self.ids = list(ids)
        self.guests: Dict[str, Guest] = {}

    # -- discovery: native `pct list` stdout through the shell transport ------ #

    def run_shell(self, command: str, **opts: Any) -> PrimitiveResult:
        if "pct list" in command:
            self.harness.discovery_commands.append(command)
            return PrimitiveResult(rc=0, changed=False, stdout="\n".join(self.ids), facts={})
        self.harness.forbidden.append(f"{self.node}:run_shell")
        return PrimitiveResult(rc=1, failed=True, stderr="unexpected node command", facts={})

    # -- read-only introspection -------------------------------------------- #

    def introspect(self, lxc_id: str) -> PrimitiveResult:
        guest = self.guests[lxc_id]
        running = guest.running and not guest.template
        return PrimitiveResult(
            rc=0,
            facts={
                "config_stdout": (
                    f"hostname: {guest.name}\nostype: {guest.os_type}\n"
                    + ("template: 1\n" if guest.template else "")
                ),
                "status_stdout": "status: running" if running else "status: stopped",
                "df_stdout": "",
                "boot_df_stdout": "",
                "pull_rc": 1,
                "script_stdout": "",
            },
        )

    # -- maintenance primitives delegated to the real per-guest adapter ------ #

    def housekeeping_probe(self, lxc_id: str, *, logging_request=None) -> PrimitiveResult:
        self.harness.probe_enter()
        try:
            return self.guests[lxc_id].housekeeping_probe(
                lxc_id, logging_request=logging_request
            )
        finally:
            self.harness.probe_exit()

    def housekeeping_capture(self, lxc_id: str, *, files: Any, capture_id: str) -> PrimitiveResult:
        return self.guests[lxc_id].housekeeping_capture(lxc_id, files=files, capture_id=capture_id)

    def housekeeping_snapshot(self, lxc_id: str, *, files: Any, destination: str) -> PrimitiveResult:
        return self.guests[lxc_id].housekeeping_snapshot(lxc_id, files=files, destination=destination)

    def housekeeping_prune(self, lxc_id: str, *, files: Any) -> PrimitiveResult:
        return self.guests[lxc_id].housekeeping_prune(lxc_id, files=files)

    def housekeeping_apply(self, lxc_id: str, *, command: str) -> PrimitiveResult:
        return self.guests[lxc_id].housekeeping_apply(lxc_id, command=command)

    def housekeeping_log_acl(
        self,
        lxc_id: str,
        *,
        roots: Sequence[str] = (),
        exact_files: Sequence[str] = (),
    ) -> PrimitiveResult:
        return self.guests[lxc_id].housekeeping_log_acl(
            lxc_id, roots=roots, exact_files=exact_files
        )

    def alloy_probe(self, *, lxc_id: Optional[str] = None) -> PrimitiveResult:
        return self.guests[lxc_id].alloy_probe(lxc_id=lxc_id)

    def alloy_reconcile(self, *, lxc_id: Optional[str] = None, **kw: Any) -> PrimitiveResult:
        result = self.guests[lxc_id].alloy_reconcile(lxc_id=lxc_id, **kw)
        if result.ok and kw.get("configure"):
            # Mirror the real primitive: a configured deployment leaves the
            # exact desired content in the guest, so tests can assert bytes.
            deployed = (
                Path(self.guests[lxc_id].guest_root)
                / "etc/alloy/config.alloy"
            )
            deployed.parent.mkdir(parents=True, exist_ok=True)
            deployed.write_text(kw["desired_content"])
        return result

    # -- update-loop primitives that maintenance mode never reaches ---------- #

    def reboot(self, **kw: Any) -> Any:
        pytest.fail(f"[{self.node}] reboot reached the execution layer in housekeeping-only mode")

    def node_post_upgrade(self, **kw: Any) -> Any:
        pytest.fail(f"[{self.node}] node_post_upgrade reached the execution layer in housekeeping-only mode")

    def snapshot(self, *args: Any, **kw: Any) -> Any:
        pytest.fail(f"[{self.node}] snapshot reached the execution layer in housekeeping-only mode")


class _HousekeepingHarness:
    """Executor factory plus observations for one maintenance orchestration test."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        (tmp_path / "history").mkdir()
        self.constructed: List[str] = []
        self.discovery_commands: List[str] = []
        self.forbidden: List[str] = []
        self.nodes: Dict[str, _HousekeepingNode] = {}
        self._active = 0
        self.peak = 0

    def add_node(self, node: str, ids: List[str]) -> None:
        self.nodes[node] = _HousekeepingNode(self, node, ids)

    def add_guest(self, node: str, lxc_id: str, name: str, *, size: int = 8192) -> Path:
        root = self.tmp_path / f"guest-{node}-{lxc_id}"
        (root / "data" / "logs").mkdir(parents=True, exist_ok=True)
        guest = Guest(root, self.tmp_path / f"spool-{node}-{lxc_id}")
        guest.name = name
        yarn = _cache_dir(self.tmp_path, f"yarn-{node}-{lxc_id}", size=size)
        guest.cache_specs["yarn"] = CacheSpec("/usr/local/share/.cache/yarn/v6", yarn, "1.22.19")
        self.nodes[node].guests[lxc_id] = guest
        return yarn

    def guest(self, node: str, lxc_id: str) -> Guest:
        return self.nodes[node].guests[lxc_id]

    def factory(self, host: str, **kw: Any) -> Any:
        self.constructed.append(host)
        if host in self.nodes:
            return self.nodes[host]
        return _ForbiddenNode(host, self)

    def probe_enter(self) -> None:
        self._active += 1
        self.peak = max(self.peak, self._active)

    def probe_exit(self) -> None:
        self._active -= 1


def test_run_lxc_phase_housekeeping_only_reclaims_real_caches_without_updates(tmp_path, monkeypatch):
    inv = tmp_path / "hosts.ini"
    inv.write_text("[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\n", encoding="utf-8")

    harness = _HousekeepingHarness(tmp_path)
    harness.add_node("pve-01", ["101", "102"])
    yarn101 = harness.add_guest("pve-01", "101", "npm")
    yarn102 = harness.add_guest("pve-01", "102", "pbs")
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", harness.factory)

    settings = GlobalSettings(fleet_history_dir=str(tmp_path / "history"))
    state = driver_mod.run_lxc_phase(
        settings=settings, inventory_path=str(inv), state_output_path=None,
        housekeeping_only=True, alloy_config=_base("http://127.0.0.1:9"),
    )

    # Both containers' independent cache roots were really reclaimed.
    assert _measure(yarn101) == 0
    assert _measure(yarn102) == 0
    assert len(state.lxc) == 2
    for rec in state.lxc:
        assert rec.app == "" and rec.os == "" and rec.snap is False
        assert rec.housekeeping is not None
        assert rec.housekeeping.status == "Blocked"  # no Loki URL => logging blocked
        assert rec.housekeeping.bytes_reclaimed > 0
    # A blocked standalone maintenance run fails the phase and checkpoints durably.
    assert state.failed is True
    assert state.changed is True
    assert state.housekeeping_attempted is True
    assert "housekeeping_attempted" not in state.model_dump()
    assert (tmp_path / "history" / "housekeeping.sqlite3").exists()
    # No update/snapshot/reboot/package surface was touched, and the one-worker
    # maintenance pool serialised the two containers.
    assert harness.forbidden == []
    assert harness.peak == 1


@pytest.mark.parametrize("eligible", [False, True])
def test_housekeeping_idle_attempt_propagates_through_phase_and_fleet_without_export(
    tmp_path, monkeypatch, eligible,
):
    inv = tmp_path / "hosts.ini"
    inv.write_text("[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\n", encoding="utf-8")
    harness = _HousekeepingHarness(tmp_path)
    harness.add_node("pve-01", ["101"])
    harness.add_guest("pve-01", "101", "npm")
    guest = harness.guest("pve-01", "101")
    guest.cache_specs.clear()
    guest.running = eligible
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", harness.factory)
    exported = tmp_path / "phase-state.json"
    assert FleetState().housekeeping_attempted is False
    counter = tmp_path / "history" / "housekeeping-alert-state.json"
    counter.write_text(json.dumps({"version": 1, "consecutive_failures": 11}))

    with LokiStub() as stub:
        settings = GlobalSettings(
            fleet_history_dir=str(tmp_path / "history"),
            housekeeping_enabled=True,
            housekeeping_loki_url=stub.url,
        )
        base = _base(stub.url)
        _compliant(guest, settings, base)
        state = driver_mod.run_lxc_phase(
            settings=settings, inventory_path=str(inv), state_output_path=str(exported),
            housekeeping_only=True, alloy_config=base,
        )
        base_path = tmp_path / "guest.alloy"
        base_path.write_text(base.content, encoding="utf-8")
        settings.alloy_config_path = str(base_path)
        assert run_fleet(
            settings=settings, inventory_path=str(inv), housekeeping_only=True,
        ) == 0

    assert state.lxc == []
    assert state.failed is False
    assert state.housekeeping_attempted is eligible
    assert (guest.probe_calls > 0) is eligible
    assert "housekeeping_attempted" not in state.model_dump()
    assert "housekeeping_attempted" not in json.loads(exported.read_text())
    # The fleet must merge a successful idle attempt even though no guest record
    # exists; a stopped-only run must not falsely clear the outage streak.
    assert json.loads(counter.read_text()) == {
        "version": 1, "consecutive_failures": 0 if eligible else 11,
    }


def test_run_lxc_phase_housekeeping_qualified_exclusion_leaves_other_cluster_untouched(tmp_path, monkeypatch):
    inv = _two_cluster_inventory_hk(tmp_path)
    harness = _HousekeepingHarness(tmp_path)
    harness.add_node("alpha-01", ["101"])
    harness.add_node("beta-01", ["101"])
    alpha_yarn = harness.add_guest("alpha-01", "101", "npm")
    beta_yarn = harness.add_guest("beta-01", "101", "npm")
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", harness.factory)

    settings = GlobalSettings(
        fleet_history_dir=str(tmp_path / "history"),
        lxc_housekeeping_exclude_list=["alpha/101"],
    )
    state = driver_mod.run_lxc_phase(
        settings=settings, inventory_path=inv, state_output_path=None,
        housekeeping_only=True, alloy_config=_base("http://127.0.0.1:9"),
    )

    # Only the qualified-excluded cluster is left untouched.
    assert harness.guest("alpha-01", "101").probe_calls == 0
    assert _measure(alpha_yarn) > 0
    assert harness.guest("beta-01", "101").probe_calls > 0
    assert _measure(beta_yarn) == 0
    assert [rec.node for rec in state.lxc] == ["beta-01"]
    assert state.lxc[0].housekeeping.status == "Blocked"


def test_run_lxc_phase_housekeeping_targeted_alloy_excluded_guest_warns_without_reclaim(tmp_path, monkeypatch):
    inv = _two_cluster_inventory_hk(tmp_path)
    harness = _HousekeepingHarness(tmp_path)
    harness.add_node("alpha-01", ["101"])
    harness.add_node("beta-01", ["101"])
    alpha_yarn = harness.add_guest("alpha-01", "101", "npm")
    beta_yarn = harness.add_guest("beta-01", "101", "npm")
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", harness.factory)

    settings = GlobalSettings(
        fleet_history_dir=str(tmp_path / "history"),
        lxc_alloy_exclude_list=["101"],
    )
    state = driver_mod.run_lxc_phase(
        settings=settings, inventory_path=inv, state_output_path=None,
        housekeeping_only=True, limit={"alpha/101"},
        alloy_config=_base("http://127.0.0.1:9"),
    )

    # The explicitly targeted, Alloy-excluded guest is kept so the policy can
    # report why; no cache, retention or pruning action happens anywhere and no
    # checkpoint is opened.
    assert state.lxc == []
    assert state.failed is False and state.changed is False
    assert any("excluded from Alloy" in w.warning for w in state.warnings)
    assert _measure(alpha_yarn) > 0
    assert _measure(beta_yarn) > 0
    assert harness.guest("alpha-01", "101").probe_calls == 0
    assert harness.guest("beta-01", "101").probe_calls == 0
    assert not (tmp_path / "history" / "housekeeping.sqlite3").exists()


def test_run_lxc_phase_housekeeping_bare_id_targets_id_on_every_node(tmp_path, monkeypatch):
    inv = _two_cluster_inventory_hk(tmp_path)
    harness = _HousekeepingHarness(tmp_path)
    harness.add_node("alpha-01", ["101"])
    harness.add_node("beta-01", ["101"])
    alpha_yarn = harness.add_guest("alpha-01", "101", "npm")
    beta_yarn = harness.add_guest("beta-01", "101", "npm")
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", harness.factory)

    state = driver_mod.run_lxc_phase(
        settings=GlobalSettings(fleet_history_dir=str(tmp_path / "history")),
        inventory_path=inv, state_output_path=None,
        housekeeping_only=True, limit={"101"},
        alloy_config=_base("http://127.0.0.1:9"),
    )

    # A bare id targets that container in every cluster, each reclaiming only
    # its own node's cache root.
    assert _measure(alpha_yarn) == 0
    assert _measure(beta_yarn) == 0
    assert sorted(rec.node for rec in state.lxc) == ["alpha-01", "beta-01"]


def test_run_lxc_phase_housekeeping_qualified_id_targets_only_that_node(tmp_path, monkeypatch):
    inv = _two_cluster_inventory_hk(tmp_path)
    harness = _HousekeepingHarness(tmp_path)
    harness.add_node("alpha-01", ["101"])
    harness.add_node("beta-01", ["101"])
    alpha_yarn = harness.add_guest("alpha-01", "101", "npm")
    beta_yarn = harness.add_guest("beta-01", "101", "npm")
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", harness.factory)

    state = driver_mod.run_lxc_phase(
        settings=GlobalSettings(fleet_history_dir=str(tmp_path / "history")),
        inventory_path=inv, state_output_path=None,
        housekeeping_only=True, limit={"alpha/101"},
        alloy_config=_base("http://127.0.0.1:9"),
    )

    # A cluster-qualified id leaves the colliding id in the other cluster alone.
    assert _measure(alpha_yarn) == 0
    assert _measure(beta_yarn) > 0
    assert [rec.node for rec in state.lxc] == ["alpha-01"]


def _ct135_harness(tmp_path: Path, monkeypatch) -> Any:
    """Three discoverable managed guests with 135's real pnpm cache root."""
    inv = tmp_path / "hosts.ini"
    inv.write_text(
        "[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\n", encoding="utf-8"
    )
    harness = _HousekeepingHarness(tmp_path)
    harness.add_node("pve-01", ["120", "123", "135"])
    yarn120 = harness.add_guest("pve-01", "120", "nginxproxymanager")
    yarn123 = harness.add_guest("pve-01", "123", "proxmox-backup-server")
    harness.add_guest("pve-01", "135", "homepage")
    pnpm = _cache_dir(tmp_path, "pnpm-135")
    guest135 = harness.guest("pve-01", "135")
    guest135.cache_specs["pnpm"] = CacheSpec(
        "/root/.local/share/pnpm/store/v11", pnpm, "10.0.0", "tool"
    )
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", harness.factory)
    return inv, harness, yarn120, yarn123, pnpm


def test_scheduled_housekeeping_gap_leaves_135_untouched_then_prunes_when_enrolled(
    tmp_path, monkeypatch
):
    """Reproduces the CT135 gap at the driver seam: discovery is not enrolment.
    The timer-shaped limit skips 135 until it is added to targets/limit."""
    inv, _harness, yarn120, yarn123, pnpm = _ct135_harness(tmp_path, monkeypatch)
    base = _base("http://127.0.0.1:9")
    settings = GlobalSettings(
        fleet_history_dir=str(tmp_path / "history"),
        housekeeping_enabled=False,
        housekeeping_timer_enabled=True,
        housekeeping_timer_targets=["default/120", "default/123"],
        housekeeping_loki_url="http://127.0.0.1:9",
    )

    driver_mod.run_lxc_phase(
        settings=settings, inventory_path=inv, state_output_path=None,
        limit={"default/120", "default/123"}, housekeeping_only=True,
        alloy_config=base,
    )

    assert _measure(yarn120) == 0
    assert _measure(yarn123) == 0
    assert _measure(pnpm) > 0  # CT135 was discovered but never selected
    with CheckpointStore.for_history_dir(
        tmp_path / "history", read_only=True
    ) as store:
        assert store.last_cache_clean(GuestKey("default", "pve-01", "135"), "pnpm") is None

    enrolled = settings.model_copy(update={
        "housekeeping_timer_targets": ["default/120", "default/123", "default/135"],
    })
    driver_mod.run_lxc_phase(
        settings=enrolled, inventory_path=inv, state_output_path=None,
        limit={"default/120", "default/123", "default/135"}, housekeeping_only=True,
        alloy_config=base,
    )

    assert _measure(pnpm) == 0  # the due unreferenced store was pruned
    with CheckpointStore.for_history_dir(
        tmp_path / "history", read_only=True
    ) as store:
        assert store.last_cache_clean(GuestKey("default", "pve-01", "135"), "pnpm") is not None


@pytest.mark.parametrize("failure", ["busy", "native-failure"])
def test_scheduled_housekeeping_135_unsuccessful_pass_records_no_clean(
    tmp_path, monkeypatch, failure
):
    """A selected-but-unavailable 135 cache is attempted (or refused) but never
    falsely recorded as a successful cleanup."""
    inv, harness, _yarn120, _yarn123, pnpm = _ct135_harness(tmp_path, monkeypatch)
    guest = harness.guest("pve-01", "135")
    if failure == "busy":
        guest.busy_tools = ["pnpm"]
    else:
        guest.cache_specs["pnpm"].rc = 1
    before = _measure(pnpm)
    assert before > 0

    settings = GlobalSettings(
        fleet_history_dir=str(tmp_path / "history"),
        housekeeping_enabled=False,
        housekeeping_timer_enabled=True,
        housekeeping_timer_targets=["default/135"],
        housekeeping_loki_url="http://127.0.0.1:9",
    )
    driver_mod.run_lxc_phase(
        settings=settings, inventory_path=inv, state_output_path=None,
        limit={"default/135"}, housekeeping_only=True,
        alloy_config=_base("http://127.0.0.1:9"),
    )

    assert _measure(pnpm) == before  # preserved, not pruned
    if failure == "busy":
        assert not any("pnpm" in command for command in guest.applied)
    with CheckpointStore.for_history_dir(
        tmp_path / "history", read_only=True
    ) as store:
        assert store.last_cache_clean(GuestKey("default", "pve-01", "135"), "pnpm") is None


class _FakeClock:
    """Deterministic monotonic source the maintenance transport can advance."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _burn_probe_time(harness: "_HousekeepingHarness", node: str, lxc_id: str,
                     clock: _FakeClock, seconds: float) -> None:
    """Give one guest's real probe a deterministic, expensive duration."""
    guest = harness.guest(node, lxc_id)
    original = guest.housekeeping_probe

    def probe(lxc_id: str, *, logging_request=None):
        result = original(lxc_id, logging_request=logging_request)
        clock.advance(seconds)
        return result

    guest.housekeeping_probe = probe


def test_housekeeping_budget_shares_time_across_nodes_after_a_heavy_guest(
    tmp_path, monkeypatch
):
    """A PBS backlog that consumes its slice must not starve a later NPM node:
    the next guest's deadline is recomputed from the time still left and the
    guests not yet visited, so real cache reclamation still happens there."""
    inv = tmp_path / "hosts.ini"
    inv.write_text(
        "[proxmox_nodes]\n"
        "alpha-01 ansible_host=10.0.0.1 cluster=alpha\n"
        "beta-01 ansible_host=10.1.0.1 cluster=beta\n",
        encoding="utf-8",
    )
    harness = _HousekeepingHarness(tmp_path)
    harness.add_node("alpha-01", ["101"])
    harness.add_node("beta-01", ["120"])
    heavy_yarn = harness.add_guest("alpha-01", "101", "proxmox-backup-server")
    target_yarn = harness.add_guest("beta-01", "120", "nginxproxymanager")
    clock = _FakeClock()
    _burn_probe_time(harness, "alpha-01", "101", clock, 70.0)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", harness.factory)

    with LokiStub() as stub:
        settings = GlobalSettings(
            fleet_history_dir=str(tmp_path / "history"),
            housekeeping_run_budget_seconds=120,
            housekeeping_loki_url=stub.url,
        )
        state = driver_mod.run_lxc_phase(
            settings=settings, inventory_path=str(inv), state_output_path=None,
            housekeeping_only=True, alloy_config=_base(stub.url),
            monotonic=clock,
        )

    by_id = {rec.id: rec for rec in state.lxc}
    assert by_id["101"].housekeeping is not None
    assert by_id["101"].housekeeping.status == "Backfill pending"
    assert by_id["101"].housekeeping.bytes_reclaimed == 0
    assert by_id["120"].housekeeping is not None
    assert by_id["120"].housekeeping.status == "Cleaned"
    assert by_id["120"].housekeeping.bytes_reclaimed > 0
    # The heavy guest was stopped before its cache; the later node still ran.
    assert _measure(heavy_yarn) > 0
    assert _measure(target_yarn) == 0
    assert state.failed is False
    assert state.housekeeping_attempted is True


def test_run_fleet_housekeeping_budget_deferral_still_writes_history(
    tmp_path, monkeypatch
):
    """Expiry is a non-failure: the phase finishes, history is written and the
    deferred guest is recorded as pending rather than as a failed/successful
    update."""
    inv = tmp_path / "hosts.ini"
    inv.write_text(
        "[proxmox_nodes]\n"
        "alpha-01 ansible_host=10.0.0.1 cluster=alpha\n"
        "beta-01 ansible_host=10.1.0.1 cluster=beta\n",
        encoding="utf-8",
    )
    harness = _HousekeepingHarness(tmp_path)
    harness.add_node("alpha-01", ["101"])
    harness.add_node("beta-01", ["120"])
    heavy_yarn = harness.add_guest("alpha-01", "101", "proxmox-backup-server")
    target_yarn = harness.add_guest("beta-01", "120", "nginxproxymanager")
    clock = _FakeClock()
    _burn_probe_time(harness, "alpha-01", "101", clock, 70.0)
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", harness.factory)

    with LokiStub() as stub:
        base_path = tmp_path / "guest.alloy"
        base_path.write_text(_base(stub.url).content, encoding="utf-8")
        settings = GlobalSettings(
            fleet_history_dir=str(tmp_path / "history"),
            alloy_config_path=str(base_path),
            housekeeping_run_budget_seconds=120,
            housekeeping_loki_url=stub.url,
        )
        rc = run_fleet(
            settings=settings, inventory_path=str(inv), housekeeping_only=True,
            monotonic=clock,
        )

    # Deferral is not a fleet failure, and both maintenance records survive.
    assert rc == 0
    assert _measure(heavy_yarn) > 0
    assert _measure(target_yarn) == 0
    latest = json.loads(
        (tmp_path / "history" / "housekeeping" / "latest.json").read_text(
            encoding="utf-8"
        )
    )
    by_id = {rec["id"]: rec for rec in latest["lxc"]}
    assert by_id["101"]["housekeeping"]["status"] == "Backfill pending"
    assert by_id["120"]["housekeeping"]["status"] == "Cleaned"
    assert latest["vm"] == [] and latest["node"] == [] and latest["custom"] == []


def test_run_lxc_phase_housekeeping_only_rejects_alloy_only_combination(tmp_path):
    with pytest.raises(SystemExit, match="cannot be combined"):
        driver_mod.run_lxc_phase(
            settings=GlobalSettings(), inventory_path="x", state_output_path=None,
            housekeeping_only=True, alloy_only=True,
        )


# --------------------------------------------------------------------------- #
# run_fleet — housekeeping-only selection
# --------------------------------------------------------------------------- #


def test_run_fleet_housekeeping_only_skips_update_surfaces_and_persists_maintenance_history(tmp_path, monkeypatch):
    inv = tmp_path / "hosts.ini"
    inv.write_text(
        "[proxmox_nodes]\npve-01 ansible_host=10.0.0.1\n"
        "[proxmox_vms]\nvm-a ansible_host=10.0.0.2 vmid=900\n",
        encoding="utf-8",
    )

    harness = _HousekeepingHarness(tmp_path)
    harness.add_node("pve-01", ["101"])
    yarn = harness.add_guest("pve-01", "101", "npm")
    monkeypatch.setattr("proxmox_fleet.driver.RunnerExecutor", harness.factory)

    base_path = tmp_path / "guest.alloy"
    base_path.write_text(_base("http://127.0.0.1:9").content, encoding="utf-8")

    settings = GlobalSettings(
        fleet_history_dir=str(tmp_path / "history"),
        alloy_config_path=str(base_path),
        # A configured-but-dead proxy aborts an ordinary run before any phase;
        # maintenance mode must never perform the pre-flight.
        apt_proxy_ip="127.0.0.1",
        apt_proxy_port=1,
        notifiers=[{"type": "webhook", "enabled": False, "url": ""}],
    )
    rc = run_fleet(settings=settings, inventory_path=str(inv), housekeeping_only=True)

    # Logging is Blocked without a Loki base, but the maintenance pass really ran.
    assert rc == 1
    assert _measure(yarn) == 0
    # Only the maintenance node executor was constructed at all: no VM, remote,
    # custom, node or manager update transport, and no forbidden primitive
    # reached the execution layer.
    assert set(harness.constructed) == {"pve-01"}
    assert harness.forbidden == []
    # Maintenance history is isolated from the update-history root.
    root = tmp_path / "history"
    assert not (root / "latest.json").exists()
    child = root / "housekeeping"
    latest = json.loads((child / "latest.json").read_text(encoding="utf-8"))
    assert [rec["id"] for rec in latest["lxc"]] == ["101"]
    assert latest["lxc"][0]["housekeeping"]["status"] == "Blocked"
    assert latest["vm"] == [] and latest["node"] == [] and latest["custom"] == []
    # The explicit notifier list (not the discord_webhook shim) is what the
    # maintenance dispatch resolves.
    from proxmox_fleet import notifiers as notifiers_mod

    assert notifiers_mod.resolve_notifiers(settings) == settings.notifiers


def test_run_fleet_housekeeping_only_rejects_phases_and_alloy_only():
    settings = GlobalSettings(apt_proxy_ip="", housekeeping_loki_url="http://loki:3100")
    with pytest.raises(SystemExit, match="cannot be combined"):
        run_fleet(settings=settings, inventory_path="x", housekeeping_only=True, phases={"lxc"})
    with pytest.raises(SystemExit, match="cannot be combined"):
        run_fleet(settings=settings, inventory_path="x", housekeeping_only=True, alloy_only=True)


# --------------------------------------------------------------------------- #
# run_notify_phase — maintenance history isolation
# --------------------------------------------------------------------------- #


def test_notify_phase_housekeeping_writes_isolated_history_and_skips_deadman(tmp_path, monkeypatch):
    calls = _patch_notifiers(monkeypatch)
    settings = GlobalSettings(
        discord_webhook="https://d/hook",
        fleet_history_dir=str(tmp_path),
        fleet_deadmans_url="https://hc.io/abc",
    )
    state = _notify_state(
        fleet_changed=True,
        fleet_lxc_data=[{
            "node": "pve-01", "name": "npm", "id": "123",
            "app": "", "os": "", "snap": False,
            "housekeeping": {"status": "Cleaned", "bytes_reclaimed": 4096},
        }],
    )
    body = run_notify_phase(settings=settings, state=state, housekeeping_only=True)

    assert not (tmp_path / "latest.json").exists()          # update history untouched
    assert not list(tmp_path.glob("run-*.json"))
    child = tmp_path / "housekeeping"
    assert (child / "latest.json").exists()
    latest = json.loads((child / "latest.json").read_text())
    assert latest["briefing"] == body
    assert calls["ping"] == []                              # never clears the update dead-man
    # A routine changed maintenance tick (reclaimed bytes) is quiet.
    assert calls["dispatch"] == []


def test_maintenance_history_cannot_disturb_update_history(tmp_path, monkeypatch):
    calls = _patch_notifiers(monkeypatch)
    settings = GlobalSettings(
        discord_webhook="https://d/hook",
        fleet_history_dir=str(tmp_path),
        fleet_deadmans_url="https://hc.io/abc",
        fleet_package_detail_keep=7,
    )
    normal = _notify_state(
        fleet_changed=True,
        fleet_failed=True,
        fleet_lxc_data=[{
            "node": "pve-01", "name": "npm", "id": "123",
            "app": "FAILED", "os": "Updated (4 upgraded)", "snap": True,
            "packages": [{"name": "libx", "from": "1", "to": "2"}],
        }],
    )
    run_notify_phase(settings=settings, state=normal)

    root_latest = (tmp_path / "latest.json").read_bytes()
    root_totals = (tmp_path / "totals.json").read_bytes()
    root_runs = sorted(p.name for p in tmp_path.glob("run-*.json"))
    assert json.loads(root_latest)["failed"] is True
    assert len(calls["ping"]) == 1

    for _ in range(31):   # more than the 30-run keep window
        run_notify_phase(settings=settings, state=_notify_state(), housekeeping_only=True)

    # The update history, totals and dead-man signal are all untouched.
    assert (tmp_path / "latest.json").read_bytes() == root_latest
    assert (tmp_path / "totals.json").read_bytes() == root_totals
    assert sorted(p.name for p in tmp_path.glob("run-*.json")) == root_runs
    assert len(calls["ping"]) == 1
    # Package detail in the update record survives.
    assert json.loads(root_latest)["lxc"][0]["packages"] == [{"name": "libx", "from": "1", "to": "2"}]
    # Maintenance history keeps only its own newest `keep` runs.
    child = tmp_path / "housekeeping"
    assert len(list(child.glob("run-*.json"))) == settings.fleet_history_keep
    assert (child / "latest.json").exists()
    # Maintenance runs contribute no OS/app update or package totals.
    from proxmox_fleet import history as history_mod

    child_latest = json.loads((child / "latest.json").read_text())
    assert history_mod.count_updates(child_latest) == {"os": 0, "app": 0}
    assert history_mod.count_packages(child_latest) == 0


# --------------------------------------------------------------------------- #
# run_notify_phase — quiet maintenance policy against a real HTTP receiver
# --------------------------------------------------------------------------- #


class _RecordingHTTP:
    """A real local HTTP endpoint that records every request the driver makes.

    It backs both the notifier URL and the dead-man URL so these tests assert on
    actual outbound requests (and real persisted history) instead of forwarding
    mock kwargs.
    """

    def __init__(self) -> None:
        recorder = self
        self.requests: List[Dict[str, Any]] = []

        class _Handler(BaseHTTPRequestHandler):
            def _reply(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def do_GET(self) -> None:  # noqa: N802 - http.server API
                recorder.requests.append({"method": "GET", "path": self.path, "body": b""})
                self._reply()

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length") or 0)
                recorder.requests.append(
                    {"method": "POST", "path": self.path, "body": self.rfile.read(length)}
                )
                self._reply()

            def log_message(self, *args: Any) -> None:  # noqa: D401 - silence
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    def notifier(self) -> Dict[str, Any]:
        return {"type": "webhook", "enabled": True, "url": f"{self.base}/notify"}

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def recording_http():
    server = _RecordingHTTP()
    try:
        yield server
    finally:
        server.close()


def _http_settings(server: "_RecordingHTTP", tmp_path: Path, **kw: Any) -> GlobalSettings:
    return GlobalSettings(
        notifiers=[server.notifier()],
        fleet_history_dir=str(tmp_path),
        fleet_deadmans_url=f"{server.base}/deadman",
        **kw,
    )


def _posts(server: "_RecordingHTTP") -> List[Dict[str, Any]]:
    return [r for r in server.requests if r["method"] == "POST"]


def _gets(server: "_RecordingHTTP") -> List[Dict[str, Any]]:
    return [r for r in server.requests if r["method"] == "GET"]


def _maintenance_failure_state(*, attempted: bool = True) -> FleetState:
    state = _notify_state(
        fleet_failed=True,
        fleet_lxc_data=[
            {
                "node": "pve-01", "name": f"guest-{guest_id}", "id": str(guest_id),
                "app": "", "os": "", "snap": False,
                "housekeeping": {"status": "Blocked", "bytes_archived": 0},
            }
            for guest_id in (120, 121, 122)
        ],
        fleet_warning_log=[
            {
                "host": f"pve-01/{guest_id}",
                "task": task,
                "warning": "Loki /ready returned HTTP 503; file pruning paused",
                "notifying": True,
            }
            for guest_id, task in zip((120, 121, 122), ("Housekeeping", "housekeeping", "HOUSEKEEPING"))
        ],
        fleet_error_log=[{
            "host": "pve-01/120", "task": "Housekeeping", "error": "Archive unavailable",
        }],
    )
    state.housekeeping_attempted = attempted
    return state


def _maintenance_recovery_state(*, notifying: bool = True) -> FleetState:
    state = _notify_state(
        fleet_lxc_data=[{
            "node": "pve-01", "name": "nginx", "id": "120",
            "app": "", "os": "", "snap": False,
            "housekeeping": {"status": "Cleaned", "bytes_reclaimed": 4096},
        }],
        fleet_warning_log=[{
            "host": "pve-01/120",
            "task": "Housekeeping",
            "warning": (
                "recovered a completed prune after inode reuse; the new log "
                "imports from offset zero under a fresh source"
            ),
            "notifying": notifying,
            "guest": {"node": "pve-01", "guest_id": "120", "name": "nginx"},
        }],
    )
    state.housekeeping_attempted = True
    return state


def test_maintenance_successful_recovery_warning_notifies_once(recording_http, tmp_path):
    """A requested recovery notice must notify even though the run succeeded."""
    run_notify_phase(
        settings=_http_settings(recording_http, tmp_path),
        state=_maintenance_recovery_state(),
        housekeeping_only=True,
    )

    posts = _posts(recording_http)
    assert len(posts) == 1
    assert posts[0]["path"] == "/notify"
    payload = json.loads(posts[0]["body"])
    assert payload["failed"] is False
    assert "Attention Required" in payload["title"]
    assert "pve-01/120 (nginx)" in payload["body"]
    assert "completed prune after inode reuse" in payload["body"]
    assert _gets(recording_http) == []           # never touches the dead-man
    assert json.loads(
        (tmp_path / "housekeeping-alert-state.json").read_text()
    ) == {"version": 1, "consecutive_failures": 0}


def test_maintenance_successful_diagnostics_stay_quiet_with_attempted_run(
    recording_http, tmp_path,
):
    """Only typed notifying warnings escape; routine success stays silent."""
    run_notify_phase(
        settings=_http_settings(recording_http, tmp_path),
        state=_maintenance_recovery_state(notifying=False),
        housekeeping_only=True,
    )

    assert recording_http.requests == []


@pytest.mark.parametrize("dry_mode", ["check", "fleet_dry_run", "lxc_dry_run"])
def test_maintenance_recovery_warning_stays_quiet_on_dry_runs(
    recording_http, tmp_path, dry_mode,
):
    overrides = {dry_mode: True} if dry_mode != "check" else {}
    run_notify_phase(
        settings=_http_settings(recording_http, tmp_path, **overrides),
        state=_maintenance_recovery_state(),
        check=dry_mode == "check",
        housekeeping_only=True,
    )

    assert recording_http.requests == []


def test_maintenance_recovery_gate_does_not_bypass_failure_suppression(
    recording_http, tmp_path,
):
    """Failures 1-11 keep their existing suppression; recovery is success-only."""
    run_notify_phase(
        settings=_http_settings(recording_http, tmp_path),
        state=_maintenance_failure_state(),
        housekeeping_only=True,
    )

    assert recording_http.requests == []
    assert json.loads(
        (tmp_path / "housekeeping-alert-state.json").read_text()
    )["consecutive_failures"] == 1


@pytest.mark.parametrize("dry_run", [False, True])
def test_maintenance_success_is_quiet_but_persisted(recording_http, tmp_path, dry_run):
    """Successful maintenance and audits stay visible without routine notifications."""
    settings = _http_settings(recording_http, tmp_path, fleet_dry_run=dry_run)
    state = _notify_state(
        fleet_changed=True,
        fleet_lxc_data=[{
            "node": "pve-01", "name": "npm", "id": "123",
            "app": "", "os": "", "snap": False,
            "housekeeping": {"status": "Cleaned", "bytes_reclaimed": 4096},
        }],
    )

    body = run_notify_phase(settings=settings, state=state, housekeeping_only=True)

    assert recording_http.requests == []        # no notifier request, no dead-man ping
    latest = json.loads((tmp_path / "housekeeping" / "latest.json").read_text())
    assert latest["briefing"] == body
    assert latest["changed"] is True             # changed, yet deliberately quiet
    assert not (tmp_path / "latest.json").exists()


def test_maintenance_non_housekeeping_warning_still_notifies(recording_http, tmp_path):
    settings = _http_settings(recording_http, tmp_path)
    state = _notify_state(fleet_warning_log=[{
        "host": "pve-01/123",
        "task": "Alloy compliance",
        "warning": "Alloy service is not active",
        "notifying": True,
    }])

    run_notify_phase(settings=settings, state=state, housekeeping_only=True)

    posts = _posts(recording_http)
    assert len(posts) == 1
    assert posts[0]["path"] == "/notify"
    assert b"Attention Required" in posts[0]["body"]
    assert _gets(recording_http) == []           # still never touches the dead-man
    assert (tmp_path / "housekeeping" / "latest.json").exists()


@pytest.mark.parametrize("history_enabled", [False, True])
def test_maintenance_failure_alerts_after_twelve_runs_and_attempted_success_resets(
    recording_http, tmp_path, history_enabled,
):
    counter = tmp_path / "housekeeping-alert-state.json"
    for run_number in range(1, 14):
        # Fresh settings and state model a new process each hour. Three failed
        # guests still count as one run; even a pre-attempt failure must count.
        state = _maintenance_failure_state(attempted=run_number != 7)
        settings = _http_settings(recording_http, tmp_path, fleet_history_enabled=history_enabled)
        body = run_notify_phase(settings=settings, state=state, housekeeping_only=True)

        assert len(_posts(recording_http)) == max(0, run_number - 11)
        assert _gets(recording_http) == []
        assert state.failed is True
        assert len(state.errors) == 1 and len(state.warnings) == 3
        assert all(w.notifying for w in state.warnings)
        assert "HTTP 503" in body
        assert json.loads(counter.read_text()) == {
            "version": 1, "consecutive_failures": run_number,
        }
        if history_enabled:
            latest = json.loads((tmp_path / "housekeeping" / "latest.json").read_text())
            assert latest["failed"] is True
            assert len(latest["warnings"]) == 3
            assert latest["briefing"] == body
            assert "housekeeping_attempted" not in latest

    for post in _posts(recording_http):
        payload = json.loads(post["body"])
        assert payload["failed"] is True
        assert "Failures Detected" in payload["title"]
        assert "HTTP 503" in payload["body"]

    recovered = FleetState(housekeeping_attempted=True)
    run_notify_phase(
        settings=_http_settings(recording_http, tmp_path, fleet_history_enabled=history_enabled),
        state=recovered, housekeeping_only=True,
    )
    assert json.loads(counter.read_text()) == {"version": 1, "consecutive_failures": 0}
    run_notify_phase(
        settings=_http_settings(recording_http, tmp_path, fleet_history_enabled=history_enabled),
        state=_maintenance_failure_state(), housekeeping_only=True,
    )
    assert json.loads(counter.read_text()) == {"version": 1, "consecutive_failures": 1}
    assert len(_posts(recording_http)) == 2
    assert _gets(recording_http) == []
    assert (tmp_path / "housekeeping" / "latest.json").exists() is history_enabled


@pytest.mark.parametrize("dry_mode", ["check", "fleet_dry_run", "lxc_dry_run"])
def test_maintenance_skips_and_dry_runs_do_not_advance_or_clear_failure_streak(
    recording_http, tmp_path, dry_mode,
):
    counter = tmp_path / "housekeeping-alert-state.json"
    counter.write_text(json.dumps({"version": 1, "consecutive_failures": 11}))
    original = counter.read_bytes()
    for dry_run, state in [
        (False, FleetState()),
        (False, _notify_state(fleet_lxc_data=[{
            "node": "pve-01", "name": "stopped", "id": "120", "app": "", "os": "", "snap": False,
        }])),
        (True, FleetState(housekeeping_attempted=True)),
        (True, _maintenance_failure_state()),
    ]:
        overrides = {dry_mode: dry_run} if dry_mode != "check" else {}
        run_notify_phase(
            settings=_http_settings(recording_http, tmp_path, **overrides),
            state=state, check=dry_run if dry_mode == "check" else False, housekeeping_only=True,
        )
        assert counter.read_bytes() == original
        assert recording_http.requests == []

    run_notify_phase(
        settings=_http_settings(recording_http, tmp_path),
        state=_maintenance_failure_state(), housekeeping_only=True,
    )
    assert json.loads(counter.read_text()) == {"version": 1, "consecutive_failures": 12}
    assert len(_posts(recording_http)) == 1
    assert _gets(recording_http) == []


def test_maintenance_unrelated_notifying_warning_bypasses_failure_streak(recording_http, tmp_path):
    state = _maintenance_failure_state()
    state.warnings.append(WarningEntry(
        host="pve-01", task="disk space", warning="Root filesystem almost full", notifying=True,
    ))
    run_notify_phase(
        settings=_http_settings(recording_http, tmp_path), state=state, housekeeping_only=True,
    )

    posts = _posts(recording_http)
    assert len(posts) == 1
    payload = json.loads(posts[0]["body"])
    assert payload["failed"] is True
    assert "Root filesystem almost full" in payload["body"]
    assert _gets(recording_http) == []


@pytest.mark.parametrize("failed", [False, True])
def test_maintenance_force_notify_bypasses_failure_streak(recording_http, tmp_path, failed):
    settings = _http_settings(recording_http, tmp_path, force_notify=True)

    state = _maintenance_failure_state() if failed else _notify_state()
    run_notify_phase(settings=settings, state=state, housekeeping_only=True)

    assert len(_posts(recording_http)) == 1
    assert _gets(recording_http) == []
    assert json.loads(_posts(recording_http)[0]["body"])["failed"] is failed


def test_ordinary_failure_notifies_immediately_without_changing_maintenance_streak(recording_http, tmp_path):
    counter = tmp_path / "housekeeping-alert-state.json"
    counter.write_text(json.dumps({"version": 1, "consecutive_failures": 5}))
    original = counter.read_bytes()

    run_notify_phase(
        settings=_http_settings(recording_http, tmp_path), state=_notify_state(fleet_failed=True),
    )

    posts = _posts(recording_http)
    assert len(posts) == 1
    assert json.loads(posts[0]["body"])["failed"] is True
    assert b"Failures Detected" in posts[0]["body"]
    assert len(_gets(recording_http)) == 1
    assert counter.read_bytes() == original


def test_ordinary_changed_fleet_still_notifies_and_pings_deadman(recording_http, tmp_path):
    """The changed-triggers-notification behavior is preserved for update runs."""
    settings = _http_settings(recording_http, tmp_path)

    run_notify_phase(settings=settings, state=_notify_state(fleet_changed=True))

    assert len(_posts(recording_http)) == 1
    gets = _gets(recording_http)
    assert len(gets) == 1 and gets[0]["path"] == "/deadman"
    assert (tmp_path / "latest.json").exists()
    assert not (tmp_path / "housekeeping").exists()


def test_maintenance_does_not_consume_manual_reminders(recording_http, tmp_path):
    settings = _http_settings(recording_http, tmp_path)
    scan_notif.record_manual_results(
        [{
            "host": "firewall",
            "adapter": "opnsense",
            "current": "24.1",
            "latest": "24.7",
            "update_available": True,
            "reboot_required": False,
            "unreachable": False,
            "error": "",
        }],
        history_dir=tmp_path,
    )

    # The maintenance tick must not dispatch the reminder nor advance its state.
    run_notify_phase(settings=settings, state=_notify_state(), housekeeping_only=True)
    assert recording_http.requests == []
    assert "notified_fingerprint" not in scan_notif.load_state(tmp_path)["firewall"]

    # The next ordinary run still announces it and only then advances the state.
    run_notify_phase(settings=settings, state=_notify_state())
    posts = _posts(recording_http)
    assert len(posts) == 1
    assert b"Manual Attention Required" in posts[0]["body"]
    assert "notified_fingerprint" in scan_notif.load_state(tmp_path)["firewall"]
