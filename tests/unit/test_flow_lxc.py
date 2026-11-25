"""Tests for proxmox_fleet.flows.lxc — the lxc_update control flow.

Uses a ScriptedLxcExecutor (no real Ansible) and monkeypatches http for
GitHub/Kuma calls. Asserts control flow: rescue/rollback, snapshot gating,
health check, dry-run, was_stopped handling, resource scaling, and status strings.
"""
import importlib
import time
import hashlib
from pathlib import Path
from typing import Any, Sequence, cast

import pytest

from proxmox_fleet import housekeeping_import as hi
from proxmox_fleet import housekeeping_native as native
from proxmox_fleet import http as http_mod
from proxmox_fleet.flows.lxc import (
    _discover_lxcs,
    _os_update_cmd,
    disk_warning,
    run_lxc_update,
)
from proxmox_fleet.models.log_plugins import GuestLogOverride
from proxmox_fleet.models.settings import GlobalSettings
from proxmox_fleet.models.state import HousekeepingSummary
from proxmox_fleet.runner import PrimitiveResult
from tests.unit.test_housekeeping import (
    CacheSpec,
    Guest,
    LokiStub,
    _base,
    _cache_dir,
    _compliant,
    _measure,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ok(stdout="", changed=True, rc=0):
    return PrimitiveResult(rc=rc, changed=changed, stdout=stdout, failed=False)


def _fail(rc=1, stderr="boom"):
    return PrimitiveResult(rc=rc, failed=True, stderr=stderr)


PCT_CONFIG_RUNNING = "hostname: sonarr\nostype: debian\n"
PCT_CONFIG_TEMPLATE = "hostname: sonarr\nostype: debian\ntemplate: 1\n"
PCT_CONFIG_ALPINE = "hostname: sonarr\nostype: alpine\n"
PCT_STATUS_RUNNING = "status: running"
PCT_STATUS_STOPPED = "status: stopped"

_INTROSPECT_WITH_SCRIPT = {
    "config_stdout": PCT_CONFIG_RUNNING,
    "status_stdout": PCT_STATUS_RUNNING,
    "pull_rc": 0,
    "script_stdout": "source ct/sonarr.sh",
}
_INTROSPECT_NO_SCRIPT = {
    "config_stdout": PCT_CONFIG_RUNNING,
    "status_stdout": PCT_STATUS_RUNNING,
    "pull_rc": 1,
    "script_stdout": "",
}
# The maintenance/logging fixtures use NPM's real community-script identity so
# catalogue selection is exercised end-to-end (its /data/logs root exists in
# the temporary guest root); the flow no longer selects by hostname.
_INTROSPECT_NPM = dict(
    _INTROSPECT_WITH_SCRIPT, script_stdout="source ct/nginxproxymanager.sh"
)


class ScriptedLxcExecutor:
    """Fake executor for lxc flow tests.

    run_shell() responses are keyed by command substring; first match wins.
    New executor methods (introspect, lxc_os_update, etc.) have dedicated
    configuration parameters and track calls in self.commands.
    snapshot() scripting is separate.
    """

    host = "pve-01"

    def __init__(
        self,
        script=None,
        default=None,
        snap_changed=True,
        introspect_facts=None,
        lxc_os_result=None,
        lxc_app_result=None,
        post_update_facts=None,
    ):
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.default = default if default is not None else _ok()
        self.commands: list = []
        self.snap_changed = snap_changed
        self.snapshots_created: list = []
        self.snapshots_deleted: list = []
        self.rollback_called = False
        self.app_update_kwargs: dict = {}
        self.snapshot_api_params: list = []
        self.disk_usage_calls: list = []
        # Default: diagnostics unavailable. Tests that assert a rendered
        # breakdown replace this with a helper-shaped fact snapshot.
        self._disk_usage_result = PrimitiveResult(
            rc=1, changed=False, stdout="", stderr="disk usage unavailable", failed=True,
            facts={},
        )

        self._introspect_facts = introspect_facts if introspect_facts is not None else dict(_INTROSPECT_NO_SCRIPT)
        self._lxc_os_result = lxc_os_result
        self._lxc_app_result = lxc_app_result if lxc_app_result is not None else _ok()
        self._post_update_facts = post_update_facts if post_update_facts is not None else {
            "dpkg_hash_after": "",
            "version_after": "",
        }

    def _resp(self, command):
        for key, queue in self.script.items():
            if key in command and queue:
                return queue.pop(0)
        return self.default

    def run_shell(self, command, **opts):
        self.commands.append(command)
        return self._resp(command)

    def run_local(self, command):
        return self._resp(command)

    def reboot(self, *, timeout=600):
        return _ok()

    def node_post_upgrade(self, *, nvidia_host=False, after_reboot=False):
        return _ok()

    def snapshot(
        self, vmid, *, snap_state, api_host, api_user, api_token_id,
        api_token_secret, timeout=600, api_timeout=30,
    ):
        self.snapshot_api_params.append({
            "api_host": api_host,
            "api_user": api_user,
            "api_token_id": api_token_id,
            "api_token_secret": api_token_secret,
            "timeout": timeout,
            "api_timeout": api_timeout,
        })
        if snap_state == "present":
            self.snapshots_created.append(vmid)
        else:
            self.snapshots_deleted.append(vmid)
        return _ok(changed=self.snap_changed)

    def introspect(self, lxc_id):
        self.commands.append(f"introspect:{lxc_id}")
        return PrimitiveResult(
            rc=0, stdout="", stderr="", changed=False, failed=False,
            facts=dict(self._introspect_facts),
        )

    def vzdump(self, lxc_id, *, backup_storage, lxc_name):
        self.commands.append(f"vzdump {lxc_id}")
        return _ok()

    def lxc_os_update(self, lxc_id, *, os_update_cmd):
        self.commands.append(os_update_cmd)  # preserves LC_ALL=C assertions
        if self._lxc_os_result is not None:
            return self._lxc_os_result
        return self._resp(os_update_cmd)

    def lxc_app_update(
        self, lxc_id, *, lxc_shell="bash", lxc_unattended=True,
        lxc_needs_scale=False, lxc_build_cpu="", lxc_build_ram="",
        lxc_run_cpu="", lxc_run_ram="", lxc_bypass_storage_guard=False,
    ):
        self.commands.append(f"lxc_app_update:{lxc_id}")
        self.app_update_kwargs = {
            "lxc_needs_scale": lxc_needs_scale,
            "lxc_build_cpu": lxc_build_cpu, "lxc_build_ram": lxc_build_ram,
            "lxc_run_cpu": lxc_run_cpu, "lxc_run_ram": lxc_run_ram,
            "lxc_bypass_storage_guard": lxc_bypass_storage_guard,
        }
        return self._lxc_app_result

    def post_update(self, lxc_id, *, lxc_shell="bash", dpkg_hash_cmd="", lxc_script_name=""):
        self.commands.append(f"post_update:{lxc_id}")
        return PrimitiveResult(
            rc=0, stdout="", stderr="", changed=False, failed=False,
            facts=dict(self._post_update_facts),
        )

    def pct_rollback(self, lxc_id):
        self.commands.append(f"pct rollback {lxc_id}")
        self.rollback_called = True
        return _ok()

    def pct_start(self, lxc_id):
        self.commands.append(f"pct start {lxc_id}")
        return _ok()

    def pct_stop(self, lxc_id):
        self.commands.append(f"pct stop {lxc_id}")
        return _ok()

    def alloy_probe(self, *, lxc_id=None):
        self.commands.append(f"alloy_probe:{lxc_id}")
        return self.default

    def alloy_reconcile(self, **kwargs):
        self.commands.append(f"alloy_reconcile:{kwargs.get('lxc_id')}")
        return self.default

    def lxc_disk_usage(self, lxc_id, *, extra_paths=()):
        # Records the manager-resolved deep counters, not a command string:
        # the real coordinator/filter consumes the returned helper facts.
        self.disk_usage_calls.append((lxc_id, tuple(extra_paths)))
        return self._disk_usage_result


def _settings(**overrides):
    """Build a minimal GlobalSettings for tests."""
    base = {
        "lxc_backup_strategy": "snapshot",
        "lxc_backup_storage": "local",
        "lxc_auto_reboot": False,
        "lxc_unattended": True,
        "pve_api_user": "root@pam",
        "pve_api_token_id": "tok",
        "pve_api_token_secret": "secret",
    }
    base.update(overrides)
    return GlobalSettings.model_validate(base)


def _exec_normal(ver_before="1.0", ver_after="1.1", os_stdout="2 upgraded, 0 newly installed"):
    """Executor that simulates a happy-path update with version change."""
    return ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_WITH_SCRIPT,
        script={
            # ver_before: still run_shell via _read_version()
            "cat ~/.sonarr": [_ok(stdout=ver_before)],
            # dpkg_before: still run_shell
            "dpkg-query": [_ok(stdout="hash_before  -\n", changed=False)],
            # reboot check — no reboot needed
            "test -f /var/run/reboot-required": [_fail(rc=1)],
        },
        lxc_os_result=_ok(stdout=os_stdout, changed=True),
        post_update_facts={
            "dpkg_hash_after": "hash_before  -\n",  # same hash → no package change
            "version_after": ver_after,
        },
    )


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


def test_alloy_reconciliation_runs_after_snapshot_before_packages(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    alloy_mod = importlib.import_module("proxmox_fleet.alloy")
    hk_mod = importlib.import_module("proxmox_fleet.housekeeping")
    catalogue = importlib.import_module("proxmox_fleet.log_plugins").load_log_catalogue()
    desired = alloy_mod.DesiredAlloyConfig(content="config\n", sha256="hash")
    ex = _exec_normal()
    prepared_with: dict = {}

    def prepare(executor, settings, **kwargs):
        prepared_with.update(kwargs)
        # A verified, unchanged selection: the exact desired object must be the
        # one later enforced, never a re-render from a later probe.
        return hk_mod.HousekeepingResult(effective_alloy=desired)

    monkeypatch.setattr(hk_mod, "prepare_lxc_logging", prepare)

    def reconcile(executor, config, **kwargs):
        assert config is desired
        assert ex.snapshots_created == ["101"]
        assert not any("dist-upgrade" in command for command in ex.commands)
        ex.commands.append("alloy-reconcile")
        return alloy_mod.AlloyResult(status="Configured", changed=True)

    monkeypatch.setattr(alloy_mod, "reconcile_alloy", reconcile)
    out = run_lxc_update(
        "pve-01", "101", ex, _settings(), api_host="192.168.1.10",
        alloy_config=desired, catalogue=catalogue,
    )
    # The identity was extracted once from introspection and handed to the
    # shared selection; no hostname/service inference happened.
    assert prepared_with["script_id"] == "sonarr"
    assert prepared_with["catalogue"] is catalogue
    assert prepared_with["log_override"] is None
    assert out.record is not None
    assert out.record.alloy == "Configured"
    alloy_index = ex.commands.index("alloy-reconcile")
    os_index = next(i for i, command in enumerate(ex.commands) if "dist-upgrade" in command)
    assert alloy_index < os_index


def test_alloy_only_uses_logging_preparation_and_skips_update_work(monkeypatch):
    """--alloy-only runs logging-only preparation (install-capable) and never
    touches packages, snapshots, reboots or the full maintenance policy."""
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    alloy_mod = importlib.import_module("proxmox_fleet.alloy")
    hk_mod = importlib.import_module("proxmox_fleet.housekeeping")
    catalogue = importlib.import_module("proxmox_fleet.log_plugins").load_log_catalogue()
    desired = alloy_mod.DesiredAlloyConfig(content="config\n", sha256="hash")
    override = GuestLogOverride(mode="disabled")
    captured: dict = {}

    def fake_prepare(executor, settings, **kwargs):
        captured.update(kwargs)
        return hk_mod.HousekeepingResult(
            summary=HousekeepingSummary(status="Configured"), changed=True
        )

    monkeypatch.setattr(hk_mod, "prepare_lxc_logging", fake_prepare)
    monkeypatch.setattr(
        hk_mod, "run_housekeeping",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("alloy-only must not run the full policy")),
    )
    ex = ScriptedLxcExecutor(introspect_facts=_INTROSPECT_NO_SCRIPT)
    out = run_lxc_update(
        "pve-01",
        "101",
        ex,
        _settings(),
        api_host="192.168.1.10",
        alloy_config=desired,
        alloy_only=True,
        catalogue=catalogue,
        log_override=override,
    )
    # allow_install=True preserves the mode's existing installer behaviour.
    assert captured["allow_install"] is True
    assert captured["base"] is desired
    assert captured["dry_run"] is False
    assert captured["catalogue"] is catalogue
    assert captured["script_id"] is None  # no update script -> no identity guess
    assert captured["log_override"] is override
    assert out.changed is True
    assert out.record is not None and out.record.housekeeping.status == "Configured"
    assert ex.snapshots_created == []
    assert not any(
        marker in command
        for command in ex.commands
        for marker in ("dist-upgrade", "lxc_app_update", "post_update", "reboot-required")
    )


@pytest.mark.parametrize("dry_run", [False, True])
def test_alloy_only_stopped_guest_returns_before_pct_start(monkeypatch, dry_run):
    """A stopped guest is never started for a logging-only audit."""
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    alloy_mod = importlib.import_module("proxmox_fleet.alloy")
    hk_mod = importlib.import_module("proxmox_fleet.housekeeping")
    desired = alloy_mod.DesiredAlloyConfig(content="config\n", sha256="hash")

    def _forbidden(*args, **kwargs):  # pragma: no cover - would fail the test
        raise AssertionError("logging preparation must not run for a stopped guest")

    monkeypatch.setattr(hk_mod, "prepare_lxc_logging", _forbidden)
    ex = ScriptedLxcExecutor(introspect_facts={
        "config_stdout": PCT_CONFIG_RUNNING,
        "status_stdout": PCT_STATUS_STOPPED,
        "pull_rc": 0,
        "script_stdout": "source ct/sonarr.sh",
    })

    out = run_lxc_update(
        "pve-01", "101", ex, _settings(), dry_run=dry_run,
        api_host="192.168.1.10", alloy_config=desired, alloy_only=True,
    )

    assert out.record is None
    assert out.changed is False and out.failed is False
    assert not any(command.startswith("pct start") for command in ex.commands)
    assert ex.snapshots_created == []
    assert not any(command.startswith("alloy_") for command in ex.commands)


def test_alloy_only_template_guest_returns_before_any_guest_work(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    alloy_mod = importlib.import_module("proxmox_fleet.alloy")
    hk_mod = importlib.import_module("proxmox_fleet.housekeeping")
    desired = alloy_mod.DesiredAlloyConfig(content="config\n", sha256="hash")

    def _forbidden(*args, **kwargs):  # pragma: no cover - would fail the test
        raise AssertionError("logging preparation must not run for a template")

    monkeypatch.setattr(hk_mod, "prepare_lxc_logging", _forbidden)
    facts = dict(_INTROSPECT_WITH_SCRIPT, config_stdout=PCT_CONFIG_TEMPLATE)
    out = run_lxc_update(
        "pve-01", "101", ScriptedLxcExecutor(introspect_facts=facts), _settings(),
        alloy_config=desired, alloy_only=True,
    )

    assert out.record is None
    assert out.changed is False and out.failed is False


def test_alloy_status_is_cleared_after_later_snapshot_rollback(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    alloy_mod = importlib.import_module("proxmox_fleet.alloy")
    hk_mod = importlib.import_module("proxmox_fleet.housekeeping")
    desired = alloy_mod.DesiredAlloyConfig(content="config\n", sha256="hash")
    monkeypatch.setattr(
        alloy_mod,
        "reconcile_alloy",
        lambda *args, **kwargs: alloy_mod.AlloyResult(status="Configured", changed=True),
    )
    monkeypatch.setattr(
        hk_mod,
        "prepare_lxc_logging",
        lambda *args, **kwargs: hk_mod.HousekeepingResult(effective_alloy=desired),
    )
    ex = _exec_normal()

    def fail_os(*args, **kwargs):
        raise RuntimeError("hard package failure")

    ex.lxc_os_update = fail_os
    out = run_lxc_update(
        "pve-01", "101", ex, _settings(), api_host="192.168.1.10",
        alloy_config=desired, catalogue=_log_catalogue(),
    )
    assert out.failed is True
    assert ex.rollback_called is True
    assert out.record is not None and out.record.alloy is None


def test_housekeeping_exclusion_preserves_installed_alloy_config(monkeypatch):
    """A housekeeping-excluded guest is neither prepared nor reconciled from the
    journal-only base; its installed managed readers are left untouched."""
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    alloy_mod = importlib.import_module("proxmox_fleet.alloy")
    hk_mod = importlib.import_module("proxmox_fleet.housekeeping")
    desired = alloy_mod.DesiredAlloyConfig(content="config\n", sha256="hash")

    def _forbidden(*args, **kwargs):  # pragma: no cover - would fail the test
        raise AssertionError("excluded guest must not enter logging/alloy mutation")

    monkeypatch.setattr(hk_mod, "prepare_lxc_logging", _forbidden)
    monkeypatch.setattr(hk_mod, "run_housekeeping", _forbidden)
    monkeypatch.setattr(alloy_mod, "reconcile_alloy", _forbidden)
    ex = _exec_normal()

    out = run_lxc_update(
        "pve-01", "101", ex, _settings(lxc_housekeeping_exclude_list=["101"]),
        api_host="192.168.1.10", alloy_config=desired, catalogue=_log_catalogue(),
    )

    assert out.failed is False
    assert not any(command.startswith("alloy_") for command in ex.commands)
    assert out.record is not None and out.record.alloy is None


def test_version_updated(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = _exec_normal(ver_before="1.0", ver_after="1.1")
    out = run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert out.failed is False
    assert out.changed is True
    assert out.record is not None
    assert out.record.app == "Updated: 1.0 → 1.1"
    assert out.record.node == "pve-01"
    assert out.record.id == "101"


APT_REAL_DETAIL = (
    "Unpacking libssl3:amd64 (3.0.13-1~deb12u1) over (3.0.11-1~deb12u2) ...\n"
    "Unpacking curl (8.5.0-2) over (8.5.0-1) ...\n"
    "2 upgraded, 0 newly installed, 0 to remove.\n"
)


def test_successful_run_captures_os_packages(monkeypatch):
    """PR1: a real-run success record carries the exact OS packages (debian → apt)."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = _exec_normal(os_stdout=APT_REAL_DETAIL)
    out = run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert out.failed is False
    assert out.record is not None
    assert out.record.packages == [
        {"name": "libssl3", "from": "3.0.11-1~deb12u2", "to": "3.0.13-1~deb12u1"},
        {"name": "curl", "from": "8.5.0-1", "to": "8.5.0-2"},
    ]


def test_alpine_os_packages_parsed_as_apk(monkeypatch):
    """PR1: alpine containers route their OS stdout through the apk parser."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = ScriptedLxcExecutor(
        introspect_facts={
            "config_stdout": PCT_CONFIG_ALPINE,
            "status_stdout": PCT_STATUS_RUNNING,
            "pull_rc": 1,
            "script_stdout": "",
        },
        script={"reboot-required": [_fail(rc=1)]},
        lxc_os_result=_ok(
            stdout="(1/2) Upgrading musl (1.2.4-r0 -> 1.2.5-r0)\n"
                   "(2/2) Upgrading busybox (1.36.1-r0 -> 1.36.1-r1)\n",
            changed=True,
        ),
    )
    settings = _settings(os_only_lxc_list=["101"], lxc_backup_strategy="none")
    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")
    assert out.record is not None
    assert out.record.packages == [
        {"name": "musl", "from": "1.2.4-r0", "to": "1.2.5-r0"},
        {"name": "busybox", "from": "1.36.1-r0", "to": "1.36.1-r1"},
    ]


def test_no_packages_on_os_failure(monkeypatch):
    """PR1: an OS step that failed carries no packages — success records only."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_NO_SCRIPT,
        script={"reboot-required": [_fail(rc=1)]},
        lxc_os_result=PrimitiveResult(rc=1, failed=True, stderr="E: dpkg was interrupted"),
    )
    settings = _settings(os_only_lxc_list=["101"], lxc_backup_strategy="none")
    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")
    assert out.record is not None
    assert out.record.packages is None


def test_version_unchanged_noop(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = _exec_normal(ver_before="1.0", ver_after="1.0", os_stdout="0 upgraded, 0 newly installed")
    out = run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert out.record is None  # idle OK is suppressed
    assert out.changed is False
    assert out.failed is False


# ---------------------------------------------------------------------------
# Task 3: per-cluster API credentials reach the snapshot call
# ---------------------------------------------------------------------------


def test_snapshot_uses_global_creds_for_default_cluster(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = _exec_normal()
    run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert ex.snapshot_api_params  # at least one snapshot call happened
    for params in ex.snapshot_api_params:
        assert params == {
            "api_host": "192.168.1.10",
            "api_user": "root@pam",
            "api_token_id": "tok",
            "api_token_secret": "secret",
            "timeout": 600,
            "api_timeout": 30,
        }


def test_snapshot_uses_beta_cluster_override(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = _exec_normal()
    settings = _settings(pve_clusters={
        "beta": {
            "pve_api_user": "beta-user@pve",
            "pve_api_token_id": "beta-tok",
            "pve_api_token_secret": "beta-secret",
        }
    })
    run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10", cluster="beta")
    assert ex.snapshot_api_params
    for params in ex.snapshot_api_params:
        assert params == {
            "api_host": "192.168.1.10",
            "api_user": "beta-user@pve",
            "api_token_id": "beta-tok",
            "api_token_secret": "beta-secret",
            "timeout": 600,
            "api_timeout": 30,
        }


def test_snapshot_uses_globals_for_unconfigured_cluster(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = _exec_normal()
    settings = _settings(pve_clusters={
        "beta": {"pve_api_token_secret": "beta-secret"},
    })
    # cluster="alpha" has no override — falls back to globals, same as default.
    run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10", cluster="alpha")
    assert ex.snapshot_api_params
    for params in ex.snapshot_api_params:
        assert params["api_user"] == "root@pam"
        assert params["api_token_id"] == "tok"
        assert params["api_token_secret"] == "secret"


CT_SCRIPT_WITH_REPO = (
    '#!/usr/bin/env bash\nAPP="sonarr"\n'
    'check_for_gh_release "Sonarr/Sonarr" "Sonarr/Sonarr"\n'
    'var_cpu="2"\npct set $CTID -cores 2\n'
)


def test_dry_run(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(
        http_mod, "request",
        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_WITH_REPO),
    )
    monkeypatch.setattr(http_mod, "get_json", lambda url, **kw: {"tag_name": "v1.5"})
    ex = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_WITH_SCRIPT,
        script={"cat ~/.sonarr": [_ok(stdout="1.4")]},
    )
    out = run_lxc_update("pve-01", "101", ex, _settings(), dry_run=True, api_host="192.168.1.10")
    assert out.record is not None
    assert "→" in out.record.app
    assert out.changed is False
    # PR1 roadmap: LXC dry-run does NOT retain package detail — the record is
    # a version-compare only, no OS stdout was even collected.
    assert out.record.packages is None
    assert out.record.model_dump().get("packages") is None  # key omitted when None
    # No OS update or app update ran
    assert not any("apt-get" in c for c in ex.commands)
    assert not any("lxc_app_update" in c for c in ex.commands)
    assert ex.snapshots_created == []


def test_no_update_script_os_only_idle_suppressed(monkeypatch):
    # os_only_lxc_list container (script expected to be missing) + idle OS → no record
    monkeypatch.setattr(time, "sleep", lambda s: None)
    ex = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_NO_SCRIPT,
        script={"reboot-required": [_fail(rc=1)]},
        lxc_os_result=_ok(stdout="0 upgraded, 0 newly installed"),
    )
    settings = _settings(os_only_lxc_list=["101"])
    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")
    assert out.record is None
    assert out.failed is False


def test_no_update_script_unexpected_is_reported(monkeypatch):
    # Tagged container whose script pull failed unexpectedly → anomaly, record emitted
    monkeypatch.setattr(time, "sleep", lambda s: None)
    ex = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_NO_SCRIPT,
        script={"reboot-required": [_fail(rc=1)]},
        lxc_os_result=_ok(stdout="0 upgraded, 0 newly installed"),
    )
    out = run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert out.record is not None
    assert out.record.app == "NO SCRIPT"
    assert out.failed is False


def test_no_update_script_os_updated(monkeypatch):
    # NO SCRIPT + OS changed → record emitted even for os_only containers
    monkeypatch.setattr(time, "sleep", lambda s: None)
    ex = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_NO_SCRIPT,
        script={"reboot-required": [_fail(rc=1)]},
        lxc_os_result=_ok(stdout="1 upgraded, 0 newly installed, 0 to remove and 0 not upgraded."),
    )
    settings = _settings(os_only_lxc_list=["101"])
    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")
    assert out.record is not None
    assert out.record.app == "NO SCRIPT"
    assert out.failed is False


def test_no_update_script_os_only_reboots_after_kernel_update(monkeypatch):
    # The reboot-required check must run even without an update script —
    # os_only_lxc_list containers still get kernel updates.
    monkeypatch.setattr(time, "sleep", lambda s: None)
    ex = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_NO_SCRIPT,
        script={
            "reboot-required": [_ok(rc=0, changed=False)],
            "pct reboot": [_ok(changed=True)],
        },
        lxc_os_result=_ok(stdout="5 upgraded, 0 newly installed", changed=True),
    )
    settings = _settings(os_only_lxc_list=["101"], lxc_auto_reboot=True,
                         lxc_backup_strategy="none")
    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")
    assert out.record is not None
    assert "Rebooted" in out.record.os
    assert any("pct reboot" in c for c in ex.commands)


def test_template_skipped(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    ex = ScriptedLxcExecutor(
        introspect_facts={
            "config_stdout": PCT_CONFIG_TEMPLATE,
            "status_stdout": PCT_STATUS_RUNNING,
            "pull_rc": 1,
            "script_stdout": "",
        },
    )
    out = run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert out.record is None
    assert out.failed is False
    # Only introspect was called; no mutations
    assert len(ex.commands) == 1
    assert "introspect" in ex.commands[0]
    assert ex.snapshots_created == []


# ---------------------------------------------------------------------------
# Snapshot / rollback
# ---------------------------------------------------------------------------


def test_snapshot_rollback_on_failure(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))

    class FailingExecutor(ScriptedLxcExecutor):
        def lxc_os_update(self, lxc_id, *, os_update_cmd):
            self.commands.append(os_update_cmd)
            raise RuntimeError("apt-get failed")

        def run_shell(self, command, **opts):
            self.commands.append(command)
            # Return running status once rollback is done (for the polling loop)
            if "pct status" in command and self.rollback_called:
                return _ok(stdout=PCT_STATUS_RUNNING)
            return self._resp(command)

    ex = FailingExecutor(
        introspect_facts=_INTROSPECT_WITH_SCRIPT,
        script={"cat ~/.sonarr": [_ok(stdout="1.0")]},
        snap_changed=True,
    )

    out = run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert out.failed is True
    assert out.record is not None
    assert out.record.app == "FAILED + ROLLED BACK"
    assert ex.rollback_called is True
    assert ex.snapshots_created == ["101"]
    assert ex.snapshots_deleted == ["101"]  # always block cleans up


def test_no_rollback_without_snapshot(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))

    class FailingExecutor(ScriptedLxcExecutor):
        def lxc_os_update(self, lxc_id, *, os_update_cmd):
            self.commands.append(os_update_cmd)
            raise RuntimeError("apt-get failed")

    ex = FailingExecutor(
        introspect_facts=_INTROSPECT_WITH_SCRIPT,
        script={"cat ~/.sonarr": [_ok(stdout="1.0")]},
    )
    settings = _settings(lxc_backup_strategy="none")

    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")
    assert out.failed is True
    # strategy=none → no snapshot attempted → plain "FAILED"
    assert out.record is not None
    assert out.record.app == "FAILED"
    assert ex.rollback_called is False
    assert ex.snapshots_created == []


def test_snapshot_failure_warning(monkeypatch):
    """Snapshot module errors are reported while the update continues."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))

    class TimedOutSnapshotExecutor(ScriptedLxcExecutor):
        def snapshot(
            self, vmid, *, snap_state, api_host, api_user, api_token_id,
            api_token_secret, timeout=600, api_timeout=30,
        ):
            if snap_state == "present":
                return _fail(stderr="Reached timeout while waiting for creating VM snapshot")
            return _ok()

    ex = TimedOutSnapshotExecutor(
        introspect_facts=_INTROSPECT_NO_SCRIPT,
        script={"reboot-required": [_fail(rc=1)]},
        lxc_os_result=_ok(stdout="0 upgraded, 0 newly installed"),
    )

    out = run_lxc_update(
        "pve-01",
        "101",
        ex,
        _settings(snapshot_retries=0),
        api_host="192.168.1.10",
    )
    assert any("Reached timeout" in w.warning for w in out.warnings)
    assert out.failed is False


def test_vzdump_failure_triggers_rescue(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))

    class VzdumpFailExecutor(ScriptedLxcExecutor):
        def vzdump(self, lxc_id, *, backup_storage, lxc_name):
            self.commands.append(f"vzdump {lxc_id}")
            raise RuntimeError("vzdump failed")

    ex = VzdumpFailExecutor(introspect_facts=_INTROSPECT_WITH_SCRIPT)
    settings = _settings(lxc_backup_strategy="vzdump")

    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")
    assert out.failed is True
    # vzdump runs BEFORE snapshot; no snapshot taken (snap_taken=False,
    # snapshot_failed=False) → plain "FAILED"
    assert out.record is not None
    assert out.record.app == "FAILED"


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


def test_health_check_failure_triggers_rescue(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    monkeypatch.setattr(
        http_mod, "get_json",
        lambda url, **kw: {"heartbeatList": {"5": [{"status": 0}]}},
    )
    ex = _exec_normal(ver_before="1.0", ver_after="1.1")
    settings = _settings(
        lxc_kuma_map={"101": 5},
        kuma_url="http://kuma",
        kuma_slug="fleet",
        kuma_health_check_retries=1,
        kuma_health_check_delay=0,
    )
    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")
    assert out.failed is True
    assert out.record is not None
    assert "FAILED" in out.record.app


# ---------------------------------------------------------------------------
# was_stopped — container starts then stops in finally
# ---------------------------------------------------------------------------


def test_was_stopped_start_and_stop(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = ScriptedLxcExecutor(
        introspect_facts={
            "config_stdout": PCT_CONFIG_RUNNING,
            "status_stdout": PCT_STATUS_STOPPED,
            "pull_rc": 1,
            "script_stdout": "",
        },
        script={
            # re-check status after pct_start (still run_shell)
            "pct status": [_ok(stdout=PCT_STATUS_RUNNING)],
            "reboot-required": [_fail(rc=1)],
        },
        lxc_os_result=_ok(stdout="0 upgraded, 0 newly installed"),
    )
    run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert any("pct start" in c for c in ex.commands)
    assert any("pct stop" in c for c in ex.commands)


# ---------------------------------------------------------------------------
# OS update excluded
# ---------------------------------------------------------------------------


def test_os_excluded(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_NO_SCRIPT,
        script={"reboot-required": [_fail(rc=1)]},
    )
    settings = _settings(os_update_exclude_list=["101"])
    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")
    assert not any("apt-get" in c for c in ex.commands)
    if out.record:
        assert out.record.os == "SKIPPED"


# ---------------------------------------------------------------------------
# App update excluded
# ---------------------------------------------------------------------------


def test_app_excluded(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_WITH_SCRIPT,
        script={"reboot-required": [_fail(rc=1)]},
        lxc_os_result=_ok(stdout="2 upgraded, 0 newly installed", changed=True),
    )
    settings = _settings(app_update_exclude_list=["101"])
    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")
    assert any("apt-get" in c for c in ex.commands)
    assert not any(c.startswith("lxc_app_update:") for c in ex.commands)
    assert not any(c.startswith("post_update:") for c in ex.commands)
    assert out.record is not None
    assert out.record.app == "SKIPPED"
    assert out.record.os.startswith("Updated")


# ---------------------------------------------------------------------------
# dpkg hash detects change when versions match
# ---------------------------------------------------------------------------


def test_dpkg_hash_detects_change(monkeypatch):
    """dpkg hash kicks in when there is no version file (empty cat output).

    Version file has priority: if both before/after are non-empty, version wins.
    dpkg hash is the fallback for containers without a version file.
    """
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_WITH_SCRIPT,
        script={
            # No version file → empty ver_before
            "cat ~/.sonarr": [_ok(stdout="")],
            # dpkg_before hash
            "dpkg-query": [_ok(stdout="hash_before  -\n", changed=False)],
            "reboot-required": [_fail(rc=1)],
        },
        lxc_os_result=_ok(stdout="2 upgraded, 0 newly installed", changed=True),
        post_update_facts={
            "dpkg_hash_after": "hash_after   -\n",  # DIFFERENT → UPDATED
            "version_after": "",
        },
    )
    out = run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert out.record is not None
    assert out.record.app == "UPDATED"


# ---------------------------------------------------------------------------
# A1 — Alpine containers read versions with ash, not bash
# ---------------------------------------------------------------------------


def test_alpine_version_read_uses_ash(monkeypatch):
    """Regression: ~/.scriptname must be read with `ash` on Alpine (no bash)."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = ScriptedLxcExecutor(
        introspect_facts={
            "config_stdout": PCT_CONFIG_ALPINE,
            "status_stdout": PCT_STATUS_RUNNING,
            "pull_rc": 0,
            "script_stdout": "source ct/sonarr.sh",
        },
        script={
            "cat ~/.sonarr": [_ok(stdout="1.0")],  # ver_before only
            "reboot-required": [_fail(rc=1)],
        },
        lxc_os_result=_ok(stdout="OK: upgraded", changed=True),
        post_update_facts={
            "dpkg_hash_after": "",
            "version_after": "1.1",
        },
    )
    out = run_lxc_update("pve-01", "101", ex, _settings(lxc_backup_strategy="none"),
                         api_host="192.168.1.10")
    # ver_before is still read via run_shell with _read_version() → check ash is used
    version_reads = [c for c in ex.commands if "cat ~/.sonarr" in c]
    assert version_reads, "expected at least one version read"
    assert all("-- ash -c" in c for c in version_reads), \
        f"Alpine version reads must use ash, got: {version_reads}"
    assert all("-- bash -c" not in c for c in version_reads)
    assert out.record is not None


# ---------------------------------------------------------------------------
# A2 — OS update / dpkg-hash commands pin LC_ALL=C (locale-independent parsing)
# ---------------------------------------------------------------------------


def test_os_and_dpkg_commands_pin_locale(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = _exec_normal(ver_before="1.0", ver_after="1.1")
    run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    apt_cmds = [c for c in ex.commands if "apt-get" in c]
    dpkg_cmds = [c for c in ex.commands if "dpkg-query" in c]
    assert apt_cmds and all("LC_ALL=C" in c for c in apt_cmds)
    assert dpkg_cmds and all("LC_ALL=C" in c for c in dpkg_cmds)


# ---------------------------------------------------------------------------
# Reboot suffix in OS status
# ---------------------------------------------------------------------------


def test_reboot_suffix_in_os_status(monkeypatch):
    """A reboot-required file plus lxc_auto_reboot yields the '& Rebooted' suffix."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_WITH_SCRIPT,
        script={
            "cat ~/.sonarr": [_ok(stdout="1.0")],
            "dpkg-query": [_ok(stdout="hash  -\n", changed=False)],
            # reboot-required file present → rc=0
            "reboot-required": [_ok(rc=0, changed=False)],
            "pct reboot": [_ok(changed=True)],
        },
        lxc_os_result=_ok(stdout="2 upgraded, 0 newly installed", changed=True),
        post_update_facts={
            "dpkg_hash_after": "hash  -\n",
            "version_after": "1.1",
        },
    )
    settings = _settings(lxc_auto_reboot=True, lxc_backup_strategy="none")
    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")
    assert out.record is not None
    assert "Rebooted" in out.record.os


# ---------------------------------------------------------------------------
# snapshot_with_retry
# ---------------------------------------------------------------------------

_API: dict[str, Any] = {
    "api_host": "1.2.3.4",
    "api_user": "root@pam",
    "api_token_id": "tok",
    "api_token_secret": "sec",
}


class _QueueSnapshotEx:
    """Minimal executor whose snapshot() dequeues pre-scripted results."""
    host = "pve-01"

    def __init__(self, results):
        self._queue = list(results)
        self.calls: list = []

    def snapshot(self, vmid, *, snap_state, **kw):
        self.calls.append(snap_state)
        return self._queue.pop(0)


def test_snapshot_with_retry_succeeds_after_two_failures():
    from proxmox_fleet.executor import snapshot_with_retry
    ex = _QueueSnapshotEx([
        PrimitiveResult(rc=1, failed=True, changed=False, stdout="CT is locked"),
        PrimitiveResult(rc=1, failed=True, changed=False, stdout="CT is locked"),
        _ok(changed=True),
    ])
    result = snapshot_with_retry(cast(Any, ex), "101", snap_state="present", **_API,
                                 retries=3, _sleep=lambda s: None)
    assert result.changed is True
    assert len(ex.calls) == 3


def test_snapshot_with_retry_returns_failed_after_exhaustion():
    from proxmox_fleet.executor import snapshot_with_retry
    ex = _QueueSnapshotEx([
        PrimitiveResult(rc=1, failed=True, changed=False, stdout="CT is locked"),
        PrimitiveResult(rc=1, failed=True, changed=False, stdout="CT is locked"),
        PrimitiveResult(rc=1, failed=True, changed=False, stdout="CT is locked"),
    ])
    result = snapshot_with_retry(cast(Any, ex), "101", snap_state="present", **_API,
                                 retries=2, _sleep=lambda s: None)
    assert result.failed is True
    assert result.changed is False
    assert len(ex.calls) == 3  # initial + 2 retries


def test_snapshot_with_retry_returns_failed_when_snapshot_raises():
    # Contract: a failed snapshot is a warning, never a raise — even when the
    # primitive invocation itself throws instead of returning failed=True.
    from proxmox_fleet.executor import snapshot_with_retry

    class _RaisingEx:
        host = "pve-01"

        def snapshot(self, vmid, *, snap_state, **kw):
            raise OSError("ansible-runner exploded")

    result = snapshot_with_retry(cast(Any, _RaisingEx()), "101", snap_state="present", **_API,
                                 retries=2, _sleep=lambda s: None)
    assert result.failed is True
    assert result.changed is False


# ---------------------------------------------------------------------------
# _discover_lxcs — os_only_lxc_list union
# ---------------------------------------------------------------------------


def test_discover_lxcs_includes_os_only_ids():
    ex = ScriptedLxcExecutor(default=_ok(stdout="101\n105\n"))
    settings = _settings(os_only_lxc_list=["105"])
    ids = _discover_lxcs(ex, settings)
    assert "grep -qxE '(105)'" in ex.commands[0]
    assert ids == ["101", "105"]


def test_discover_lxcs_no_os_only_list_keeps_command_unchanged():
    ex = ScriptedLxcExecutor(default=_ok(stdout="101\n"))
    settings = _settings()
    _discover_lxcs(ex, settings)
    assert "grep -qxE" not in ex.commands[0]


def test_discover_lxcs_exclude_list_wins_over_os_only_list():
    ex = ScriptedLxcExecutor(default=_ok(stdout="101\n105\n"))
    settings = _settings(os_only_lxc_list=["105"], exclude_list=["105"])
    ids = _discover_lxcs(ex, settings)
    assert ids == ["101"]


def test_discover_lxcs_unreachable_raises_typed_error():
    import pytest
    from proxmox_fleet.runner import PrimitiveResult, UnreachableHostError

    ex = ScriptedLxcExecutor(default=PrimitiveResult(
        rc=4, failed=True, unreachable=True, stderr="ssh: No route to host"))
    with pytest.raises(UnreachableHostError, match="No route to host"):
        _discover_lxcs(ex, _settings())


def test_discover_lxcs_plain_failure_raises_runtime_error():
    import pytest
    from proxmox_fleet.runner import PrimitiveResult, UnreachableHostError

    ex = ScriptedLxcExecutor(default=PrimitiveResult(
        rc=1, failed=True, stderr="pct: command not found"))
    with pytest.raises(RuntimeError) as exc_info:
        _discover_lxcs(ex, _settings())
    assert not isinstance(exc_info.value, UnreachableHostError)


# ---------------------------------------------------------------------------
# Non-raising update failures — captured output + failed run
# ---------------------------------------------------------------------------


def test_app_update_failure_records_error_and_fails_run(monkeypatch):
    """A non-zero /usr/bin/update must carry its output out, not just a boolean."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = _exec_normal()
    ex._lxc_app_result = _fail(rc=1, stderr="npm: migration failed, aborting")
    out = run_lxc_update("pve-01", "123", ex, _settings(), api_host="192.168.1.10")

    assert out.failed is True
    assert out.record is not None and out.record.app == "FAILED"
    assert len(out.errors) == 1
    assert out.errors[0].host == "pve-01/123"
    assert out.errors[0].task == "app update"
    assert "migration failed" in out.errors[0].error


def test_os_update_failure_records_error_and_fails_run(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = _exec_normal()
    ex._lxc_os_result = _fail(rc=100, stderr="E: You don't have enough free space in /var/cache/apt")
    out = run_lxc_update("pve-01", "130", ex, _settings(), api_host="192.168.1.10")

    assert out.failed is True
    assert out.record is not None and out.record.os == "FAILED"
    assert [e.task for e in out.errors] == ["OS update"]
    assert "enough free space" in out.errors[0].error


def test_both_updates_failing_record_one_error_each(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = _exec_normal()
    ex._lxc_os_result = _fail(rc=100, stderr="E: no space left on device")
    ex._lxc_app_result = _fail(rc=1, stderr="build step exited 1")
    out = run_lxc_update("pve-01", "130", ex, _settings(), api_host="192.168.1.10")

    assert out.failed is True
    assert [e.task for e in out.errors] == ["OS update", "app update"]


def test_failure_detail_falls_back_to_stdout_then_rc(monkeypatch):
    from proxmox_fleet.flows.lxc import _failure_detail

    assert _failure_detail(PrimitiveResult(rc=1, failed=True, stderr="  boom  ")) == "boom"
    # stdout is used when stderr is empty, and newlines are collapsed for the
    # briefing's inline-code rendering
    assert _failure_detail(
        PrimitiveResult(rc=1, failed=True, stdout="line one\nline two")
    ) == "line one line two"
    assert "rc=7" in _failure_detail(PrimitiveResult(rc=7, failed=True))


def test_failure_detail_keeps_the_tail_of_long_output():
    from proxmox_fleet.flows.lxc import _FAILURE_DETAIL_MAX, _failure_detail

    long = "x" * 500 + " E: the actual complaint"
    detail = _failure_detail(PrimitiveResult(rc=1, failed=True, stderr=long))
    assert detail.startswith("...")
    assert detail.endswith("E: the actual complaint")
    assert len(detail) == _FAILURE_DETAIL_MAX + 3


def test_successful_run_records_no_errors(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    ex = _exec_normal(ver_before="1.0", ver_after="1.1")
    out = run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert out.failed is False
    assert out.errors == []


def test_failure_detail_strips_ansi_and_keeps_the_real_cause():
    """Verbatim stderr from a live exit-203 run of ct/nginxproxymanager.sh.

    The last line is the misleading fallthrough into build_container; the actual
    cause is two lines above it, so both must survive stripping + truncation.
    """
    from proxmox_fleet.flows.lxc import _failure_detail

    stderr = (
        "\x1b[K  ✖️  \x1b[01;31mContainer OS debian 12 does not match the "
        "recommended debian 13 — skipping update.\x1b[m\n"
        "\x1b[K  ✖️  \x1b[01;31mUpgrade the container OS to debian 13 first, then "
        "run this update again — or bypass this check (may break, no support) with: "
        'echo "debian 13" > /usr/local/community-scripts/ignore-os-mismatch\x1b[m\n'
        "\x1b[K  ✖️  \x1b[01;31mYou need to set 'CTID' variable.\x1b[m\n"
    )
    detail = _failure_detail(PrimitiveResult(rc=203, failed=True, stderr=stderr))

    assert "\x1b" not in detail
    assert "[K" not in detail
    assert "Container OS debian 12 does not match the recommended debian 13" in detail
    assert "You need to set 'CTID' variable." in detail


def test_failure_detail_prefers_stderr_over_banner_stdout():
    """The community scripts put their banner on stdout and the error on stderr."""
    from proxmox_fleet.flows.lxc import _failure_detail

    detail = _failure_detail(PrimitiveResult(
        rc=203, failed=True,
        stdout="   ____  _   _ ___ \n  |  _ \\| \\ | |  _ \\ \n",
        stderr="\x1b[01;31mContainer OS debian 12 does not match\x1b[m",
    ))
    assert detail == "Container OS debian 12 does not match"


# ---------------------------------------------------------------------------
# Package cleanup and pre-emptive health warnings
# ---------------------------------------------------------------------------


def test_lxc_real_apt_upgrade_cleans_archives_only_after_success():
    cmd = _os_update_cmd("101", "debian")
    assert "dist-upgrade" in cmd
    assert cmd.endswith(
        "&& LC_ALL=C DEBIAN_FRONTEND=noninteractive apt-get clean'"
    )


# ---------------------------------------------------------------------------
# Pre-emptive health warnings (low disk / OS behind the ct script's target)
# ---------------------------------------------------------------------------

# Verbatim `df -P /` from CT 130 (grafana) the morning its update failed.
DF_90_PERCENT = (
    "Filesystem     1024-blocks    Used Available Capacity Mounted on\n"
    "/dev/rbd17         4046560 3416796    403668      90% /\n"
)
DF_52_PERCENT = (
    "Filesystem     1024-blocks    Used Available Capacity Mounted on\n"
    "/dev/rbd7         17369872 8440172   8022028      52% /\n"
)
DF_90_PERCENT_20_GIB_FREE = (
    "Filesystem     1024-blocks      Used Available Capacity Mounted on\n"
    "/dev/rbd20        209715200 188743680  20971520      90% /\n"
)
_GIB = 1024 ** 3
# 20 GiB used on a 26 GiB rootfs: 77% used with 5 GiB free — the existing
# low-space warning fires (>=75% and <10 GiB free).
DIAG_DF_20GIB_USED = (
    "Filesystem     1024-blocks      Used Available Capacity Mounted on\n"
    "/dev/rbd17        27262976  20971520   5242880      77% /\n"
)


def _disk_usage_facts(directories, *, used_bytes=20 * _GIB, status="complete",
                      reason=""):
    """Raw helper snapshot: exactly what Executor.lxc_disk_usage returns."""
    return {
        "status": status,
        "root_used_bytes": used_bytes,
        "root_device": 64769,
        "directories": [
            {
                "path": path,
                "depth": depth,
                "allocated_bytes": allocated,
                "direct_bytes": direct,
            }
            for path, depth, allocated, direct in directories
        ],
        "visited_entries": 2048,
        "excluded_mounts": 2,
        "error_count": 0,
        "reason": reason,
    }


def _disk_directories_with_deep_store():
    """20 GiB used: /var/log 70%, a deep pnpm store 21%, /usr under its cap."""
    mib = 1024 * 1024
    return [
        ("/", 0, 20480 * mib, 922 * mib),
        ("/var", 1, 14438 * mib, 102 * mib),
        ("/var/log", 2, 14336 * mib, 14336 * mib),
        ("/usr", 1, 614 * mib, 614 * mib),
        ("/root", 1, 4506 * mib, 205 * mib),
        ("/root/.local", 2, 4301 * mib, 0),
        ("/root/.local/share", 3, 4301 * mib, 0),
        ("/root/.local/share/pnpm/store", 5, 4301 * mib, 4301 * mib),
    ]


def _disk_directories_generic():
    """The same denominator with only depth<=3 aggregates (no extra_paths)."""
    mib = 1024 * 1024
    return [
        # Root direct files stay under the generic 20% share (no root-files
        # bucket); the denominator comes from root_used_bytes, not this row.
        ("/", 0, 16076 * mib, 1024 * mib),
        ("/var", 1, 14438 * mib, 102 * mib),
        ("/var/log", 2, 14336 * mib, 14336 * mib),
        ("/usr", 1, 614 * mib, 614 * mib),
    ]


# Verbatim /etc/os-release from CT 123 (nginxproxymanager).
OS_RELEASE_BOOKWORM = (
    'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\n'
    'NAME="Debian GNU/Linux"\n'
    'VERSION_ID="12"\n'
    'VERSION="12 (bookworm)"\n'
    "VERSION_CODENAME=bookworm\n"
    "ID=debian\n"
)
OS_RELEASE_TRIXIE = (
    'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n'
    'VERSION_ID="13"\n'
    "ID=debian\n"
)
# Verbatim var_* block from the current ct/nginxproxymanager.sh.
CT_SCRIPT_TRIXIE = (
    'var_cpu="${var_cpu:-2}"\n'
    'var_ram="${var_ram:-2048}"\n'
    'var_disk="${var_disk:-12}"\n'
    'var_os="${var_os:-debian}"\n'
    'var_version="${var_version:-13}"\n'
)


def _exec_with_health(df="", os_release=""):
    """Happy-path executor whose introspect also returns the two health facts.

    The ct script body itself comes from the monkeypatched http_mod.request.
    """
    ex = _exec_normal()
    ex._introspect_facts = dict(
        _INTROSPECT_WITH_SCRIPT, df_stdout=df, os_release_stdout=os_release)
    return ex


def test_disk_warning_fires_at_threshold(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DF_90_PERCENT, os_release=OS_RELEASE_TRIXIE)
    out = run_lxc_update("pve-01", "130", ex, _settings(), api_host="192.168.1.10")

    disk = [w for w in out.warnings if w.task == "disk space"]
    assert len(disk) == 1
    assert disk[0].host == "pve-01/130"
    assert "90% full" in disk[0].warning


def test_large_rootfs_uses_absolute_free_space_and_bypasses_upstream_guard(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(
                            200, CT_SCRIPT_TRIXIE + "check_container_storage\n"))
    ex = _exec_with_health(df=DF_90_PERCENT_20_GIB_FREE, os_release=OS_RELEASE_TRIXIE)
    ex._introspect_facts["boot_df_stdout"] = DF_90_PERCENT_20_GIB_FREE
    settings = _settings(lxc_disk_min_free_gb=10)

    out = run_lxc_update("pve-01", "130", ex, settings, api_host="192.168.1.10")

    assert [w for w in out.warnings if w.task == "disk space"] == []
    assert ex.disk_usage_calls == []  # high percent + ample free: no scan
    assert ex.app_update_kwargs["lxc_bypass_storage_guard"] is True


def test_current_update_wrapper_resolves_script_before_storage_bypass(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    requested_urls = []

    def request(url, **kwargs):
        requested_urls.append(url)
        return http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE + "check_container_storage\n")

    monkeypatch.setattr(http_mod, "request", request)
    ex = _exec_with_health(df=DF_90_PERCENT_20_GIB_FREE, os_release=OS_RELEASE_TRIXIE)
    ex._introspect_facts["boot_df_stdout"] = DF_90_PERCENT_20_GIB_FREE
    ex._introspect_facts["script_stdout"] = """\
export UPDATE_SCRIPT_NAME="debian"
export COMMUNITY_SCRIPTS_URL="https://raw.githubusercontent.com/community-scripts/ProxmoxVE/main"
bash -c "$(curl -fsSL "${COMMUNITY_SCRIPTS_URL}/ct/${UPDATE_SCRIPT_NAME}.sh")"
"""

    run_lxc_update(
        "pve-01", "101", ex, _settings(lxc_disk_min_free_gb=10),
        api_host="192.168.1.10",
    )

    assert requested_urls == [
        "https://raw.githubusercontent.com/community-scripts/ProxmoxVE/main/ct/debian.sh"
    ]
    assert ex.app_update_kwargs["lxc_bypass_storage_guard"] is True


def test_high_percentage_with_little_free_space_keeps_guard(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(
                            200, CT_SCRIPT_TRIXIE + "check_container_storage\n"))
    ex = _exec_with_health(df=DF_90_PERCENT, os_release=OS_RELEASE_TRIXIE)
    ex._introspect_facts["boot_df_stdout"] = DF_90_PERCENT
    settings = _settings(lxc_disk_min_free_gb=10)

    out = run_lxc_update("pve-01", "130", ex, settings, api_host="192.168.1.10")

    assert [w.task for w in out.warnings if w.task == "disk space"] == ["disk space"]
    assert ex.app_update_kwargs["lxc_bypass_storage_guard"] is False


def test_large_rootfs_without_upstream_guard_needs_no_bypass(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DF_90_PERCENT_20_GIB_FREE, os_release=OS_RELEASE_TRIXIE)
    ex._introspect_facts["boot_df_stdout"] = DF_90_PERCENT_20_GIB_FREE

    run_lxc_update("pve-01", "130", ex, _settings(), api_host="192.168.1.10")

    assert ex.app_update_kwargs["lxc_bypass_storage_guard"] is False


def test_disk_warning_silent_below_threshold(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DF_52_PERCENT, os_release=OS_RELEASE_TRIXIE)
    out = run_lxc_update("pve-01", "105", ex, _settings(), api_host="192.168.1.10")
    assert [w for w in out.warnings if w.task == "disk space"] == []
    assert ex.disk_usage_calls == []


def test_disk_threshold_is_configurable(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DF_52_PERCENT, os_release=OS_RELEASE_TRIXIE)
    settings = _settings(lxc_disk_warn_percent=50)
    out = run_lxc_update("pve-01", "105", ex, settings, api_host="192.168.1.10")
    assert [w.task for w in out.warnings if w.task == "disk space"] == ["disk space"]


def test_idle_lxc_warning_carries_guest_identity_without_a_record(monkeypatch):
    """Idle records are suppressed, so the warning must carry the hostname."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    ex = ScriptedLxcExecutor(
        introspect_facts={
            **_INTROSPECT_NO_SCRIPT,
            "df_stdout": DF_90_PERCENT,
            "os_release_stdout": OS_RELEASE_TRIXIE,
        },
        lxc_os_result=_ok(stdout="", changed=False),
    )
    out = run_lxc_update(
        "pve-01", "105", ex,
        _settings(os_only_lxc_list=["105"]), api_host="192.168.1.10",
    )

    assert out.record is None  # idle LXC records stay intentionally suppressed
    disk = next(w for w in out.warnings if w.task == "disk space")
    # Stable machine identity is untouched; naming is display-only metadata.
    assert disk.host == "pve-01/105"
    assert disk.guest is not None
    assert (disk.guest.node, disk.guest.guest_id, disk.guest.name) == (
        "pve-01", "105", "sonarr",
    )


def test_os_mismatch_warning_fires_for_bookworm_on_a_trixie_script(monkeypatch):
    """CT 123's exact situation: debian 12 container, ct script targeting 13."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DF_52_PERCENT, os_release=OS_RELEASE_BOOKWORM)
    out = run_lxc_update("pve-01", "123", ex, _settings(), api_host="192.168.1.10")

    osw = [w for w in out.warnings if w.task == "container OS"]
    assert len(osw) == 1
    assert "debian 12" in osw[0].warning and "debian 13" in osw[0].warning
    assert "203" in osw[0].warning


def test_os_mismatch_silent_when_versions_agree(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DF_52_PERCENT, os_release=OS_RELEASE_TRIXIE)
    out = run_lxc_update("pve-01", "125", ex, _settings(), api_host="192.168.1.10")
    assert [w for w in out.warnings if w.task == "container OS"] == []


def test_health_warnings_are_emitted_on_the_dry_run_path(monkeypatch):
    """The point of the warnings: arrive before the window, not with the failure."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    monkeypatch.setattr(http_mod, "get_json", lambda url, **kw: {"tag_name": "1.1"})
    ex = _exec_with_health(df=DF_90_PERCENT, os_release=OS_RELEASE_BOOKWORM)
    out = run_lxc_update("pve-01", "123", ex, _settings(), dry_run=True,
                         api_host="192.168.1.10")

    assert sorted(w.task for w in out.warnings) == ["container OS", "disk space"]
    disk = next(w for w in out.warnings if w.task == "disk space")
    # Read-only dry-run may enrich an already-existing warning, once.
    assert ex.disk_usage_calls == [("123", ())]
    assert disk.disk_usage is not None
    assert ex.snapshots_created == []  # still a dry run


def test_health_warnings_survive_a_failing_update(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DF_90_PERCENT, os_release=OS_RELEASE_TRIXIE)
    ex._lxc_app_result = _fail(rc=114, stderr="Storage too low")
    out = run_lxc_update("pve-01", "130", ex, _settings(), api_host="192.168.1.10")

    assert out.failed is True
    assert [w.task for w in out.warnings] == ["disk space"]


def test_disk_warning_gets_one_bounded_breakdown_from_the_resolved_policy(monkeypatch):
    """The existing low-space warning carries one real helper-derived breakdown.

    The fake executor returns a raw helper snapshot; the real coordinator and
    ratio filter (not an echo/string fixture) turn it into the consumer list,
    and the deep pnpm-store counter requested comes from the homepage policy.
    """
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DIAG_DF_20GIB_USED, os_release=OS_RELEASE_TRIXIE)
    ex._introspect_facts["script_stdout"] = "source ct/homepage.sh"
    ex._disk_usage_result = PrimitiveResult(
        rc=0, stdout="", stderr="", changed=False, failed=False,
        facts=_disk_usage_facts(_disk_directories_with_deep_store()),
    )

    out = run_lxc_update(
        "pve-01", "135", ex, _settings(), api_host="192.168.1.10",
        catalogue=_log_catalogue(),
    )

    # Exactly one measurement, with the deep audited cache prefix resolved.
    assert ex.disk_usage_calls == [("135", ("/root/.local/share/pnpm/store",))]
    disk = [w for w in out.warnings if w.task == "disk space"]
    assert len(disk) == 1
    entry = disk[0]
    assert entry.notifying is None  # diagnostics never create a notification
    assert entry.disk_usage is not None
    assert entry.disk_usage.status == "complete"
    assert entry.disk_usage.used_bytes == 20 * _GIB
    # /var collapses into its qualifying child, /usr is under its cap, and the
    # deep store is reported instead of its overlapping ancestor.
    assert [e.path for e in entry.disk_usage.entries] == [
        "/var/log",
        "/root/.local/share/pnpm/store",
    ]
    # The requested deep cache is the culprit itself, not an "other contents"
    # residual of one of its ancestors.
    assert [e.kind for e in entry.disk_usage.entries] == ["directory", "directory"]
    assert entry.warning.startswith(
        disk_warning(ex._introspect_facts, 75, 10) or ""
    )
    assert entry.warning.count("/var/log") == 1
    assert "70% of used" in entry.warning
    assert "/root/.local/share/pnpm/store" in entry.warning
    assert "21% of used" in entry.warning
    assert "/usr" not in entry.warning
    assert len(entry.warning) <= 512
    assert out.failed is False


def test_disk_warning_without_identity_uses_generic_policy(monkeypatch):
    """No recognized community-script identity: generic thresholds still apply."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DIAG_DF_20GIB_USED, os_release=OS_RELEASE_TRIXIE)
    ex._introspect_facts["pull_rc"] = 1
    ex._introspect_facts["script_stdout"] = ""
    ex._disk_usage_result = PrimitiveResult(
        rc=0, stdout="", stderr="", changed=False, failed=False,
        facts=_disk_usage_facts(_disk_directories_generic()),
    )

    out = run_lxc_update(
        "pve-01", "105", ex, _settings(), api_host="192.168.1.10",
        catalogue=_log_catalogue(),
    )

    assert ex.disk_usage_calls == [("105", ())]  # no service-specific prefixes
    entry = next(w for w in out.warnings if w.task == "disk space")
    assert entry.disk_usage is not None
    assert [e.path for e in entry.disk_usage.entries] == ["/var/log"]
    assert "no recognized service profile" in entry.disk_usage.detail
    assert entry.warning.startswith("rootfs 77% full")
    assert "/var/log" in entry.warning and "70% of used" in entry.warning
    assert "no recognized service profile" in entry.warning
    assert len(entry.warning) <= 512
    assert out.failed is False


def test_disk_warning_with_auto_selection_off_uses_generic_policy(monkeypatch):
    """Disk diagnostics reuse plugin selection independently of Alloy output."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DIAG_DF_20GIB_USED, os_release=OS_RELEASE_TRIXIE)
    ex._introspect_facts["script_stdout"] = "source ct/homepage.sh"
    ex._disk_usage_result = PrimitiveResult(
        rc=0, stdout="", stderr="", changed=False, failed=False,
        facts=_disk_usage_facts(_disk_directories_generic()),
    )

    out = run_lxc_update(
        "pve-01", "135", ex,
        _settings(alloy_log_plugins_auto=False),
        api_host="192.168.1.10", catalogue=_log_catalogue(),
    )

    assert ex.disk_usage_calls == [("135", ())]  # no auto-resolved deep caps
    entry = next(w for w in out.warnings if w.task == "disk space")
    assert entry.disk_usage is not None
    assert [e.path for e in entry.disk_usage.entries] == ["/var/log"]
    # An intentional empty selection is not a policy error/finding.
    assert "generic thresholds" not in entry.disk_usage.detail
    assert out.failed is False


def test_disk_diagnostic_failure_keeps_the_original_warning_and_update(monkeypatch):
    """An unavailable helper preserves the original warning and never fails."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DIAG_DF_20GIB_USED, os_release=OS_RELEASE_TRIXIE)

    out = run_lxc_update(
        "pve-01", "105", ex, _settings(), api_host="192.168.1.10",
        catalogue=_log_catalogue(),
    )

    assert ex.disk_usage_calls == [("105", ())]
    entry = next(w for w in out.warnings if w.task == "disk space")
    assert entry.warning.startswith(
        disk_warning(ex._introspect_facts, 75, 10) or ""
    )
    assert entry.disk_usage is not None
    assert entry.disk_usage.status == "unavailable"
    assert out.failed is False


def test_disk_policy_failure_keeps_the_original_warning_and_update(monkeypatch):
    """A broken optional diagnostics path is fail-open, not a failed update."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df=DIAG_DF_20GIB_USED, os_release=OS_RELEASE_TRIXIE)

    out = run_lxc_update(
        "pve-01", "105", ex, _settings(), api_host="192.168.1.10",
        catalogue=cast(Any, object()),  # unusable optional catalogue
    )

    assert ex.disk_usage_calls == []  # policy resolution failed before measuring
    entry = next(w for w in out.warnings if w.task == "disk space")
    assert entry.warning == disk_warning(ex._introspect_facts, 75, 10)
    assert entry.disk_usage is None
    assert out.failed is False


def test_no_warnings_when_container_was_not_running_at_introspect(monkeypatch):
    """df/os-release come back empty for a stopped CT — must not false-positive."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_TRIXIE))
    ex = _exec_with_health(df="", os_release="")
    out = run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert out.warnings == []


# ---------------------------------------------------------------------------
# Resource scaling — plan always computed, execution opt-in
# ---------------------------------------------------------------------------

PCT_CONFIG_SMALL = "hostname: sonarr\nostype: debian\ncores: 2\nmemory: 2048\n"
CT_SCRIPT_HUNGRY = 'var_cpu="${var_cpu:-4}"\nvar_ram="${var_ram:-6144}"\n'


def _exec_under_provisioned():
    ex = _exec_normal()
    ex._introspect_facts = dict(_INTROSPECT_WITH_SCRIPT, config_stdout=PCT_CONFIG_SMALL)
    return ex


def test_scaling_not_applied_by_default(monkeypatch):
    """lxc_resource_scaling defaults off — upstream no longer scales at build time."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_HUNGRY))
    ex = _exec_under_provisioned()
    run_lxc_update("pve-01", "101", ex, _settings(), api_host="192.168.1.10")
    assert ex.app_update_kwargs["lxc_needs_scale"] is False


def test_scaling_applied_when_enabled(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(200, CT_SCRIPT_HUNGRY))
    ex = _exec_under_provisioned()
    run_lxc_update("pve-01", "101", ex, _settings(lxc_resource_scaling=True),
                   api_host="192.168.1.10")

    kw = ex.app_update_kwargs
    assert kw["lxc_needs_scale"] is True
    assert (kw["lxc_build_cpu"], kw["lxc_build_ram"]) == ("4", "6144")
    # restores the container's own live values, not the script's spec
    assert (kw["lxc_run_cpu"], kw["lxc_run_ram"]) == ("2", "2048")


def test_scaling_inert_when_allocation_already_matches(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request",
                        lambda url, **kw: http_mod.HttpResponse(
                            200, 'var_cpu="${var_cpu:-2}"\nvar_ram="${var_ram:-2048}"\n'))
    ex = _exec_under_provisioned()
    run_lxc_update("pve-01", "101", ex, _settings(lxc_resource_scaling=True),
                   api_host="192.168.1.10")
    assert ex.app_update_kwargs["lxc_needs_scale"] is False


# ---------------------------------------------------------------------------
# Multi-cluster qualified ids (Task 1) — cluster.py wiring
# ---------------------------------------------------------------------------


def test_discover_lxcs_qualified_os_only_matches_its_cluster():
    ex = ScriptedLxcExecutor(default=_ok(stdout="101\n105\n"))
    settings = _settings(os_only_lxc_list=["alpha/105"])
    ids = _discover_lxcs(ex, settings, cluster="alpha")
    # The cluster qualifier must never reach the shell regex — only the bare id.
    assert "grep -qxE '(105)'" in ex.commands[0]
    assert ids == ["101", "105"]


def test_discover_lxcs_qualified_os_only_other_cluster_dropped_before_regex():
    ex = ScriptedLxcExecutor(default=_ok(stdout="101\n"))
    settings = _settings(os_only_lxc_list=["alpha/105"])
    _discover_lxcs(ex, settings, cluster="beta")
    # 105 only applies to "alpha" — beta's regex must not reference it at all.
    assert "grep -qxE" not in ex.commands[0]


def test_discover_lxcs_qualified_exclude_scopes_to_its_cluster():
    ex = ScriptedLxcExecutor(default=_ok(stdout="101\n105\n"))
    settings = _settings(exclude_list=["alpha/105"])
    assert _discover_lxcs(ex, settings, cluster="alpha") == ["101"]

    ex2 = ScriptedLxcExecutor(default=_ok(stdout="101\n105\n"))
    assert _discover_lxcs(ex2, settings, cluster="beta") == ["101", "105"]


def test_discover_lxcs_bare_exclude_applies_to_every_cluster():
    settings = _settings(exclude_list=["105"])
    ex_a = ScriptedLxcExecutor(default=_ok(stdout="101\n105\n"))
    ex_b = ScriptedLxcExecutor(default=_ok(stdout="101\n105\n"))
    assert _discover_lxcs(ex_a, settings, cluster="alpha") == ["101"]
    assert _discover_lxcs(ex_b, settings, cluster="beta") == ["101"]


def test_run_lxc_update_qualified_app_exclude_only_its_cluster(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    settings = _settings(app_update_exclude_list=["alpha/101"])

    ex_alpha = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_WITH_SCRIPT,
        script={"reboot-required": [_fail(rc=1)]},
        lxc_os_result=_ok(stdout="2 upgraded, 0 newly installed", changed=True),
    )
    out_alpha = run_lxc_update("pve-01", "101", ex_alpha, settings,
                               api_host="192.168.1.10", cluster="alpha")
    assert out_alpha.record is not None
    assert out_alpha.record.app == "SKIPPED"
    assert not any(c.startswith("lxc_app_update:") for c in ex_alpha.commands)

    ex_beta = ScriptedLxcExecutor(
        introspect_facts=_INTROSPECT_WITH_SCRIPT,
        script={"reboot-required": [_fail(rc=1)]},
        lxc_os_result=_ok(stdout="2 upgraded, 0 newly installed", changed=True),
    )
    out_beta = run_lxc_update("pve-01", "101", ex_beta, settings,
                              api_host="192.168.1.10", cluster="beta")
    assert out_beta.record is not None
    assert out_beta.record.app != "SKIPPED"
    assert any(c.startswith("lxc_app_update:") for c in ex_beta.commands)


def test_run_lxc_update_bare_app_exclude_applies_to_every_cluster(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    settings = _settings(app_update_exclude_list=["101"])

    for cluster in ("alpha", "beta"):
        ex = ScriptedLxcExecutor(
            introspect_facts=_INTROSPECT_WITH_SCRIPT,
            script={"reboot-required": [_fail(rc=1)]},
            lxc_os_result=_ok(stdout="2 upgraded, 0 newly installed", changed=True),
        )
        out = run_lxc_update("pve-01", "101", ex, settings,
                             api_host="192.168.1.10", cluster=cluster)
        assert out.record is not None
        assert out.record.app == "SKIPPED"


def test_run_lxc_update_kuma_map_exact_qualified_key_wins(monkeypatch):
    """map_lookup: an exact "cluster/id" kuma key beats the bare "id" key."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(http_mod, "request", lambda url, **kw: http_mod.HttpResponse(200, ""))
    monkeypatch.setattr(http_mod, "get_json", lambda url, **kw: {"heartbeatList": {}})

    from proxmox_fleet.flows import lxc as lxc_mod

    captured = {}

    def _fake_kuma_healthy(payload, *, monitor_id):
        captured["monitor_id"] = monitor_id
        return True

    monkeypatch.setattr(lxc_mod, "kuma_healthy", _fake_kuma_healthy)

    settings = _settings(
        lxc_kuma_map={"101": "5", "alpha/101": "9"},
        kuma_url="http://kuma", kuma_slug="fleet",
    )
    ex = _exec_normal(ver_before="1.0", ver_after="1.1")
    run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10", cluster="alpha")
    assert captured["monitor_id"] == "9"


# ---------------------------------------------------------------------------
# Ordinary housekeeping integration (opt-in via housekeeping_enabled)
# ---------------------------------------------------------------------------

_DF_FULL = "/dev/root 104857600 103809024 1048576 99% /\n"       # 1 GiB free
_DF_ROOMY = "/dev/root 104857600 93323264 11534336 11% /\n"       # 11 GiB free


class HousekeepingPolicyExecutor(ScriptedLxcExecutor):
    """Flow executor whose maintenance transport is the real execution layer.

    Flow-only commands (introspect, version probes, ``df``, snapshots) stay
    scripted, but the housekeeping and Alloy primitives delegate to the
    execution-layer ``Guest`` adapter the policy suite drives: it *really*
    reclaims a temporary cache directory and records the requested native
    actions, so cache reclamation is measured I/O rather than a mocked result.
    """

    def __init__(self, *args, hk_guest, yarn_dir=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.hk = hk_guest
        self._yarn_dir = yarn_dir
        self.cache_empty_at_snapshot = None

    def housekeeping_probe(self, lxc_id, *, logging_request=None):
        return self.hk.housekeeping_probe(lxc_id, logging_request=logging_request)

    def housekeeping_capture(self, lxc_id, *, files, capture_id):
        return self.hk.housekeeping_capture(lxc_id, files=files, capture_id=capture_id)

    def housekeeping_snapshot(self, lxc_id, *, files, destination):
        return self.hk.housekeeping_snapshot(lxc_id, files=files, destination=destination)

    def housekeeping_prune(self, lxc_id, *, files):
        return self.hk.housekeeping_prune(lxc_id, files=files)

    def housekeeping_apply(self, lxc_id, *, command):
        return self.hk.housekeeping_apply(lxc_id, command=command)

    def housekeeping_log_acl(
        self,
        lxc_id: str,
        *,
        roots: Sequence[str] = (),
        exact_files: Sequence[str] = (),
    ) -> PrimitiveResult:
        return self.hk.housekeeping_log_acl(
            lxc_id, roots=roots, exact_files=exact_files
        )

    def alloy_probe(self, *, lxc_id=None):
        deployed = Path(self.hk.guest_root) / "etc/alloy/config.alloy"
        self.hk.alloy_config_sha = hashlib.sha256(deployed.read_bytes()).hexdigest() if deployed.exists() else ""
        return self.hk.alloy_probe(lxc_id=lxc_id)

    def alloy_reconcile(self, **kwargs):
        result = self.hk.alloy_reconcile(**kwargs)
        if result.ok and kwargs.get("configure"):
            deployed = Path(self.hk.guest_root) / "etc/alloy/config.alloy"
            deployed.parent.mkdir(parents=True, exist_ok=True)
            deployed.write_text(kwargs["desired_content"])
        return result

    def snapshot(self, vmid, **kwargs):
        # Record whether the maintenance cache reclamation has already happened
        # by the time the update snapshot is taken.
        if self._yarn_dir is not None and self.cache_empty_at_snapshot is None:
            self.cache_empty_at_snapshot = _measure(self._yarn_dir) == 0
        return super().snapshot(vmid, **kwargs)


def _policy_guest(tmp_path, monkeypatch, name="sonarr"):
    root = tmp_path / "guest"
    (root / "data" / "logs").mkdir(parents=True)
    spool = tmp_path / "spool"
    monkeypatch.setattr(hi, "SPOOL_ROOT", str(spool))
    guest = Guest(root, spool)
    guest.name = name
    return guest


def _ordinary_script():
    return {
        # More specific key first -- "df -Pk /" would otherwise swallow /boot.
        "df -Pk /boot": [_ok(stdout=_DF_ROOMY)],
        "df -Pk /": [_ok(stdout=_DF_ROOMY)],
        "cat ~/.sonarr": [_ok(stdout="1.0")],
        "dpkg-query": [_ok(stdout="hash_before  -\n", changed=False)],
        "test -f /var/run/reboot-required": [_fail(rc=1)],
    }


def _stub_github(monkeypatch):
    """Serve the detect-phase GitHub fetch locally, leaving Loki traffic real."""
    real_request = http_mod.request

    def routed(url, *args, **kwargs):
        if "github" in str(url):
            return http_mod.HttpResponse(200, "")
        return real_request(url, *args, **kwargs)

    monkeypatch.setattr(http_mod, "request", routed)


def _upkeep_settings(history, url="", **overrides):
    values = {
        "lxc_backup_strategy": "snapshot",
        "lxc_backup_storage": "local",
        "lxc_auto_reboot": False,
        "lxc_unattended": True,
        "pve_api_user": "root@pam",
        "pve_api_token_id": "tok",
        "pve_api_token_secret": "secret",
        "fleet_history_dir": str(history),
        "housekeeping_enabled": bool(url),
        "housekeeping_loki_url": url,
    }
    values.update(overrides)
    return GlobalSettings.model_validate(values)


def _log_catalogue():
    """The packaged catalogue, as the driver loads it once per run."""
    return importlib.import_module("proxmox_fleet.log_plugins").load_log_catalogue()


def _upkeep_executor(tmp_path, monkeypatch, *, yarn=None, introspect_facts=None):
    guest = _policy_guest(tmp_path, monkeypatch)
    if yarn is not None:
        guest.cache_specs["yarn"] = CacheSpec("/usr/local/share/.cache/yarn/v6", yarn, "1.22.19")
    ex = HousekeepingPolicyExecutor(
        introspect_facts=(
            introspect_facts if introspect_facts is not None else _INTROSPECT_NPM
        ),
        script=_ordinary_script(),
        lxc_os_result=_ok(stdout="2 upgraded, 0 newly installed"),
        post_update_facts={"dpkg_hash_after": "hash_before  -\n", "version_after": "1.1"},
        hk_guest=guest,
        yarn_dir=yarn,
    )
    return ex, guest


def test_housekeeping_enabled_requires_a_loki_url():
    """Enabling maintenance without a usable Loki base is rejected up front: the
    ordinary update path must never run an unverifiable archive/retention pass."""
    with pytest.raises(ValueError, match="housekeeping_loki_url"):
        GlobalSettings.model_validate({"housekeeping_enabled": True})


def test_ordinary_housekeeping_cleans_cache_before_snapshot_and_refreshes_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    _stub_github(monkeypatch)
    yarn = _cache_dir(tmp_path, "yarn")
    before = _measure(yarn)
    assert before > 0

    with LokiStub() as stub:
        base = _base(stub.url)
        settings = _upkeep_settings(
            tmp_path, url=stub.url, lxc_disk_warn_percent=75, lxc_disk_min_free_gb=10
        )
        ex, guest = _upkeep_executor(
            tmp_path, monkeypatch, yarn=yarn,
            introspect_facts=dict(
                _INTROSPECT_NPM, df_stdout=_DF_FULL, boot_df_stdout=_DF_FULL
            ),
        )
        out = run_lxc_update(
            "pve-01", "101", ex, settings, api_host="192.168.1.10",
            alloy_config=base, catalogue=_log_catalogue(),
        )

    assert guest.probe_calls > 0
    # Real reclamation, measured from the temporary cache directory.
    assert _measure(yarn) == 0
    # The cache was already empty when the snapshot was taken, so maintenance
    # provably ran before the snapshot (and before package work).
    assert ex.cache_empty_at_snapshot is True
    assert ex.snapshots_created == ["101"]
    assert out.record is not None and out.record.housekeeping is not None
    assert out.record.housekeeping.bytes_reclaimed == before
    # The post-cleanup df refresh suppressed the warning the stale 99%/1-GiB
    # reading would have produced, so no diagnostics RPC ran.
    assert not any(w.task == "disk space" for w in out.warnings)
    assert ex.disk_usage_calls == []
    assert out.failed is False


#: A real NPM guest has the community script's native logrotate policy; without
#: it retention correctly refuses to guess writer mechanisms and blocks.
_NATIVE_NPM_LOGROTATE = """\
/var/log/unrelated.log {
    weekly
    rotate 4
}
/data/logs/*_access.log /data/logs/*/access.log {
    weekly
    rotate 4
    compress
    sharedscripts
    postrotate
        kill -USR1 $(cat /run/nginx/nginx.pid)
    endscript
}
"""


def test_ordinary_housekeeping_keeps_generated_alloy_config(monkeypatch, tmp_path):
    """Ordinary housekeeping deploys the selected live source config, keeps it
    after the update's later Alloy step, and reports a successful pass -- a
    journal-only base fallback would replace every generated file component."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    _stub_github(monkeypatch)

    with LokiStub() as stub:
        base = _base(stub.url)
        settings = _upkeep_settings(tmp_path, url=stub.url)
        ex, guest = _upkeep_executor(tmp_path, monkeypatch)
        guest.profiles = ["npm"]                 # legacy archive profile recognized
        policy = Path(guest.guest_root) / native.NPM_LOGROTATE_ORIGINAL.lstrip("/")
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(_NATIVE_NPM_LOGROTATE)
        _compliant(guest, settings, base)
        out = run_lxc_update(
            "pve-01", "101", ex, settings, api_host="192.168.1.10",
            cluster="alpha", alloy_config=base, catalogue=_log_catalogue(),
        )

    # The consumer outcome is successful, not a silently-blocked preparation.
    assert out.failed is False
    assert out.record is not None
    assert out.record.housekeeping is not None
    assert out.record.housekeeping.status != "Blocked"
    assert not any(w.notifying for w in out.warnings)

    deployed = (Path(guest.guest_root) / "etc/alloy/config.alloy").read_text()
    # The exact bytes on the guest are the generated extension of the base,
    # not the journal-only base.
    assert deployed.startswith(base.content)
    assert "fleet_npm" in deployed
    assert "/data/logs/**/*.log" in deployed
    assert deployed != base.content
    assert hashlib.sha256(deployed.encode("utf-8")).hexdigest() != base.sha256
    # The generated component survived the whole update (a late base
    # reconciliation would have removed it again).
    assert deployed.count("loki.source.file") >= 1
    assert out.record is not None


@pytest.mark.parametrize("timer_enabled", [True, False])
@pytest.mark.parametrize("scope", ["selected", "unselected", "all"])
def test_normal_update_prepares_logging_without_housekeeping_optin(
    monkeypatch, tmp_path, scope, timer_enabled
):
    """Alloy-managed guests keep their managed file sources on ordinary runs,
    even with housekeeping disabled and the guest outside the timer scope.
    Only the housekeeping opt-in adds cache/archive/retention work."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    _stub_github(monkeypatch)
    yarn = _cache_dir(tmp_path, "yarn")
    cache_before = {p.relative_to(yarn): p.read_bytes() for p in yarn.rglob("*") if p.is_file()}
    with LokiStub() as stub:
        base = _base(stub.url)
        settings = _upkeep_settings(
            tmp_path, url=stub.url, housekeeping_enabled=False,
            housekeeping_timer_enabled=timer_enabled,
            housekeeping_timer_targets=(
                [] if scope == "all" else ["alpha/101" if scope == "selected" else "alpha/102"]
            ),
        )
        ex, guest = _upkeep_executor(tmp_path, monkeypatch, yarn=yarn)
        root = Path(guest.guest_root)
        deployed = root / "etc/alloy/config.alloy"
        deployed.parent.mkdir(parents=True, exist_ok=True)
        deployed.write_text(base.content)  # installed journal-only base
        archive = root / "data/logs/proxy_access.log.1"
        archive.write_text("retained archive\n")
        outcome = run_lxc_update(
            "pve-01", "101", ex, settings, api_host="192.168.1.10",
            cluster="alpha", alloy_config=base, catalogue=_log_catalogue(),
        )
    assert not outcome.failed
    content = deployed.read_text()
    assert content != base.content
    assert "fleet_npm" in content
    assert archive.read_text() == "retained archive\n"
    assert {p.relative_to(yarn): p.read_bytes() for p in yarn.rglob("*") if p.is_file()} == cache_before
    assert not (tmp_path / "housekeeping.sqlite3").exists()
    assert not (root / "etc/systemd/journald.conf.d/60-fleet-retention.conf").exists()


def test_ordinary_housekeeping_logging_failure_leaves_update_unfailed(monkeypatch, tmp_path):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    _stub_github(monkeypatch)
    yarn = _cache_dir(tmp_path, "yarn")
    before = _measure(yarn)
    assert before > 0

    with LokiStub() as stub:
        base = _base(stub.url)
        settings = _upkeep_settings(tmp_path, url=stub.url)
        ex, guest = _upkeep_executor(tmp_path, monkeypatch, yarn=yarn)
        guest.alloy_binary = False               # logging preparation must block
        installed = base.content + '# installed managed readers\n'
        deployed = Path(guest.guest_root) / "etc/alloy/config.alloy"
        deployed.parent.mkdir(parents=True, exist_ok=True)
        deployed.write_text(installed)
        out = run_lxc_update(
            "pve-01", "101", ex, settings, api_host="192.168.1.10",
            alloy_config=base, catalogue=_log_catalogue(),
        )

    # A rejected candidate never falls back to the journal-only base: the
    # installed managed readers survive.
    assert deployed.read_text() == installed
    # The cache reclamation is real; the logging failure is only a warning and
    # never fails the update or rolls it back.
    assert _measure(yarn) == 0
    assert out.failed is False
    assert out.errors == []
    assert ex.rollback_called is False
    assert ex.snapshots_created == ["101"]
    assert any("dist-upgrade" in command for command in ex.commands)
    assert out.record is not None
    assert out.record.housekeeping.status == "Blocked"
    assert out.record.housekeeping.bytes_reclaimed == before
    assert any(w.notifying for w in out.warnings)


def test_housekeeping_summary_survives_update_rescue(monkeypatch, tmp_path):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    _stub_github(monkeypatch)
    yarn = _cache_dir(tmp_path, "yarn")
    before = _measure(yarn)
    assert before > 0

    with LokiStub() as stub:
        base = _base(stub.url)
        settings = _upkeep_settings(tmp_path, url=stub.url)
        ex, _guest = _upkeep_executor(tmp_path, monkeypatch, yarn=yarn)

        def fail_os(*args, **kwargs):
            raise RuntimeError("hard package failure")

        ex.lxc_os_update = fail_os
        out = run_lxc_update(
            "pve-01", "101", ex, settings, api_host="192.168.1.10",
            alloy_config=base, catalogue=_log_catalogue(),
        )

    assert out.failed is True
    assert ex.rollback_called is True
    # The reclamation really happened before the snapshot, so the rescue record
    # keeps the actual cleaned summary.
    assert _measure(yarn) == 0
    assert out.record is not None
    assert out.record.housekeeping is not None
    assert out.record.housekeeping.bytes_reclaimed == before


def _isolated_policy_guest(tmp_path: Path, monkeypatch, label: str) -> Guest:
    root = tmp_path / label
    (root / "data" / "logs").mkdir(parents=True)
    spool = tmp_path / f"{label}-spool"
    monkeypatch.setattr(hi, "SPOOL_ROOT", str(spool))
    guest = Guest(root, spool)
    guest.name = "sonarr"
    return guest


def _policy_executor_for(guest: Guest) -> "HousekeepingPolicyExecutor":
    return HousekeepingPolicyExecutor(
        introspect_facts=_INTROSPECT_NPM,
        script=_ordinary_script(),
        lxc_os_result=_ok(stdout="2 upgraded, 0 newly installed"),
        post_update_facts={"dpkg_hash_after": "hash_before  -\n", "version_after": "1.1"},
        hk_guest=guest,
    )


def test_logging_desired_config_is_identical_across_update_alloy_and_housekeeping(
    monkeypatch, tmp_path
):
    """The three entry paths carry one selection forward: normal update,
    --alloy-only and housekeeping-only must deploy byte-identical HCL for the
    same guest state, with no late journal-base re-render."""
    from proxmox_fleet.flows import housekeeping as housekeeping_flow

    monkeypatch.setattr(time, "sleep", lambda s: None)
    _stub_github(monkeypatch)
    catalogue = _log_catalogue()

    with LokiStub() as stub:
        base = _base(stub.url)
        normal_guest = _isolated_policy_guest(tmp_path, monkeypatch, "normal")
        normal_guest.access_ready = False
        normal_ex = _policy_executor_for(normal_guest)
        normal = run_lxc_update(
            "pve-01", "101", normal_ex, _upkeep_settings(tmp_path),
            api_host="192.168.1.10", alloy_config=base, catalogue=catalogue,
        )
        assert normal.failed is False

        alloy_guest = _isolated_policy_guest(tmp_path, monkeypatch, "alloy")
        alloy_guest.access_ready = False
        alloy_ex = _policy_executor_for(alloy_guest)
        alloy = run_lxc_update(
            "pve-01", "101", alloy_ex, _upkeep_settings(tmp_path),
            api_host="192.168.1.10", alloy_config=base, catalogue=catalogue,
            alloy_only=True,
        )
        assert alloy.failed is False

        hk_guest = _isolated_policy_guest(tmp_path, monkeypatch, "housekeeping")
        hk_guest.access_ready = False
        hk_settings = _upkeep_settings(tmp_path, url=stub.url)
        _compliant(hk_guest, hk_settings, base)
        housekeeping = housekeeping_flow.run_lxc_housekeeping(
            "pve-01", "101", _policy_executor_for(hk_guest),
            hk_settings, alloy_config=base, catalogue=catalogue,
        )
        assert not any(w.notifying for w in housekeeping.warnings)

    for guest in (normal_guest, alloy_guest, hk_guest):
        assert guest.acl_roots == {"/data/logs"}

    contents = [
        (Path(guest.guest_root) / "etc/alloy/config.alloy").read_text()
        for guest in (normal_guest, alloy_guest, hk_guest)
    ]
    assert contents[0] == contents[1] == contents[2]
    assert "fleet_npm" in contents[0]
    assert contents[0] != base.content
    assert len({hashlib.sha256(text.encode("utf-8")).hexdigest() for text in contents}) == 1


def test_unsupported_identity_enforces_base_journal_config(monkeypatch, tmp_path):
    """An unrecognized application identity is an unsupported application
    finding, not a reason to skip base Alloy: ordinary logging preparation
    (housekeeping disabled) installs the journal-only base and replaces stale
    generated file readers with no fabricated file sources or app ACLs."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    _stub_github(monkeypatch)
    base = _base("http://127.0.0.1:9")
    guest = _isolated_policy_guest(tmp_path, monkeypatch, "unknown")
    deployed = Path(guest.guest_root) / "etc/alloy/config.alloy"
    deployed.parent.mkdir(parents=True, exist_ok=True)
    deployed.write_text(base.content + '# previously managed file sources\n')
    ex = HousekeepingPolicyExecutor(
        introspect_facts=dict(
            _INTROSPECT_WITH_SCRIPT, script_stdout="source ct/debian.sh"
        ),
        script=_ordinary_script(),
        lxc_os_result=_ok(stdout="2 upgraded, 0 newly installed"),
        post_update_facts={"dpkg_hash_after": "hash_before  -\n", "version_after": "1.1"},
        hk_guest=guest,
    )

    out = run_lxc_update(
        "pve-01", "101", ex, _upkeep_settings(tmp_path),
        api_host="192.168.1.10", alloy_config=base, catalogue=_log_catalogue(),
    )

    assert out.failed is False
    content = deployed.read_text()
    assert content == base.content
    assert 'loki.source.journal "journal"' in content
    assert "loki.source.file" not in content
    assert "fleet_" not in content
    # No selected application source: the unsupported identity never grants
    # scoped app ACLs or deploys a fabricated reader.
    assert guest.log_acl_calls == []
    assert guest.acl_roots == set()
    assert guest.acl_files == set()
    # The existing collector is left installed, journal-enabled and active with
    # the base configuration observed by the post-reconcile verification.
    assert guest.alloy_binary is True
    assert guest.alloy_journal is True
    assert guest.alloy_enabled is True
    assert guest.alloy_active is True
    assert guest.alloy_config_sha == base.sha256
    # The application-coverage diagnostic survives without pinning its prose.
    assert any("unsupported" in w.warning for w in out.warnings)
    assert all(not w.notifying for w in out.warnings)


def test_alloy_only_unknown_identity_installs_base_journal_config(monkeypatch, tmp_path):
    """--alloy-only with no resolved identity still bootstraps a missing Alloy
    and deploys the base journal pipeline, rather than skipping installation."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    _stub_github(monkeypatch)
    base = _base("http://127.0.0.1:9")
    guest = _isolated_policy_guest(tmp_path, monkeypatch, "unknown-alloy")
    guest.alloy_binary = False
    deployed = Path(guest.guest_root) / "etc/alloy/config.alloy"
    ex = HousekeepingPolicyExecutor(
        introspect_facts=_INTROSPECT_NO_SCRIPT,
        script=_ordinary_script(),
        lxc_os_result=_ok(stdout="2 upgraded, 0 newly installed"),
        post_update_facts={"dpkg_hash_after": "hash_before  -\n", "version_after": "1.1"},
        hk_guest=guest,
    )

    out = run_lxc_update(
        "pve-01", "101", ex, _upkeep_settings(tmp_path),
        api_host="192.168.1.10", alloy_config=base, catalogue=_log_catalogue(),
        alloy_only=True,
    )

    assert out.failed is False
    content = deployed.read_text()
    assert content == base.content
    assert 'loki.source.journal "journal"' in content
    assert "loki.source.file" not in content
    assert "fleet_" not in content
    # The explicit setup path performed the install-only step, then the real
    # configuration reconcile; neither fabricated app sources nor ACLs.
    install_calls = [call for call in guest.alloy_reconciles if call["install"]]
    assert len(install_calls) == 1
    assert install_calls[0]["configure"] is False
    assert any(call["configure"] for call in guest.alloy_reconciles)
    assert guest.log_acl_calls == []
    assert guest.acl_roots == set()
    assert guest.alloy_binary is True
    assert guest.alloy_journal is True
    assert guest.alloy_enabled is True
    assert guest.alloy_active is True
    assert guest.alloy_config_sha == base.sha256
    assert any("unsupported" in w.warning for w in out.warnings)


def test_intentional_empty_selection_enforces_base_and_removes_readers(monkeypatch, tmp_path):
    """auto=false with no additions is an explicit empty selection: the base
    journal config is enforced (managed readers intentionally removed)."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    _stub_github(monkeypatch)
    base = _base("http://127.0.0.1:9")
    guest = _isolated_policy_guest(tmp_path, monkeypatch, "empty")
    deployed = Path(guest.guest_root) / "etc/alloy/config.alloy"
    deployed.parent.mkdir(parents=True, exist_ok=True)
    deployed.write_text(base.content + '# old generated sources\n')

    out = run_lxc_update(
        "pve-01", "101", _policy_executor_for(guest),
        _upkeep_settings(tmp_path, alloy_log_plugins_auto=False),
        api_host="192.168.1.10", alloy_config=base, catalogue=_log_catalogue(),
    )

    assert out.failed is False
    assert deployed.read_text() == base.content
    assert not any("unsupported" in w.warning for w in out.warnings)


def test_housekeeping_disabled_never_runs_maintenance(monkeypatch, tmp_path):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    _stub_github(monkeypatch)
    yarn = _cache_dir(tmp_path, "yarn")
    before = _measure(yarn)
    assert before > 0

    settings = _upkeep_settings(tmp_path)          # housekeeping_enabled stays False
    ex, guest = _upkeep_executor(tmp_path, monkeypatch, yarn=yarn)
    out = run_lxc_update("pve-01", "101", ex, settings, api_host="192.168.1.10")

    assert out.failed is False
    assert out.record is not None and out.record.housekeeping is None
    assert _measure(yarn) == before                # nothing reclaimed
    assert guest.probe_calls == 0                  # the policy was never called
    assert not (tmp_path / "housekeeping.sqlite3").exists()
