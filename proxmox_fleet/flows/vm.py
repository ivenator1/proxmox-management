"""vm_update flow — the Python decomposition of roles/vm_update/tasks/*.

Owns the full per-VM control flow that used to live in main.yml's
block/rescue/always:

  try: backup → detect_pkg_mgr → upgrade → reboot? → health → report
  except: rescue (qm rollback if snapshot taken)
  finally: delete snapshot

All decisions are here in Python; the Executor + http module do the actual work.
Status strings come from proxmox_fleet.status (byte-parity with the old Jinja).
"""

from __future__ import annotations

import importlib
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from proxmox_fleet import http as http_mod
from proxmox_fleet.changes import pkg_changed as _pkg_changed
from proxmox_fleet.cluster import DEFAULT_CLUSTER, api_creds
from proxmox_fleet.changes import vm_pkg_count as _vm_pkg_count
from proxmox_fleet.executor import snapshot_failure_warning, snapshot_with_retry
from proxmox_fleet.flows._pkg import detect_pkg_mgr, kuma_healthy, upgrade_cmd
from proxmox_fleet.models.settings import GlobalSettings
from proxmox_fleet.models.state import ErrorEntry, VmRecord, WarningEntry, WarningGuest
from proxmox_fleet.pkg_detail import parse_upgraded
from proxmox_fleet.status import vm_rescue_status, vm_should_report, vm_status


@dataclass
class VmFlowOutcome:
    """Everything the driver needs to fold this VM into the FleetState."""

    record: Optional[VmRecord] = None
    changed: bool = False
    failed: bool = False
    error: Optional[ErrorEntry] = None
    warnings: List[WarningEntry] = field(default_factory=list)


def run_vm_update(
    node: str,
    vmid: str,
    inventory_hostname: str,
    executor: Any,
    node_executor: Any,
    settings: GlobalSettings,
    *,
    dry_run: bool = False,
    api_host: str = "",
    cluster: str = DEFAULT_CLUSTER,
    alloy_config: Optional[Any] = None,
    alloy_only: bool = False,
) -> VmFlowOutcome:
    """Run the full vm_update flow for one VM. Never raises — failures are
    captured into the outcome (FAILED record + error entry), mirroring rescue.

    Args:
        node:               Proxmox node inventory hostname (used in VmRecord.node).
        vmid:               VM ID string (e.g. "200") — only unique within *cluster*.
        inventory_hostname: VM's inventory hostname for Kuma map lookups.
        executor:           Bound to the VM (SSH); used for package upgrades only.
        node_executor:      Bound to the Proxmox node (SSH); used for qm commands
                            (rollback, status). Must reflect the VM's *current* node
                            — the driver resolves this via cluster discovery so HA
                            migrations are handled correctly.
        settings:           GlobalSettings from vars.yml.
        dry_run:            When True, simulate upgrade but apply no changes.
        api_host:           The node's ansible_host IP for Proxmox API (snapshot).
        cluster:            The owning cluster (driver-resolved) — selects the
                            per-cluster API credential override, if any
                            (see ``cluster.api_creds``).
    """

    snap_taken = False
    snapshot_failed = False
    rollback_done = False
    outcome = VmFlowOutcome()
    alloy_status: Optional[str] = None
    alloy_changed = False

    def _enforce_alloy() -> None:
        nonlocal alloy_status, alloy_changed
        if alloy_config is None:
            return
        alloy_mod = importlib.import_module("proxmox_fleet.alloy")
        result = alloy_mod.reconcile_alloy(executor, alloy_config, dry_run=dry_run)
        alloy_status = result.status
        alloy_changed = result.changed
        if result.warning:
            outcome.warnings.append(WarningEntry(
                host=inventory_hostname,
                task="Alloy compliance",
                warning=result.warning,
                notifying=True,
                guest=WarningGuest(
                    node=node, guest_id=vmid, name=inventory_hostname
                ),
            ))

    api_params: Dict[str, Any] = {
        "api_host": api_host,
        **api_creds(settings, cluster),
        "timeout": settings.snapshot_timeout,
        "api_timeout": settings.snapshot_api_timeout,
    }

    try:
        if alloy_only:
            _enforce_alloy()
            outcome.changed = alloy_changed
            if alloy_status is not None:
                outcome.record = VmRecord(
                    node=node,
                    vmid=vmid,
                    name=inventory_hostname,
                    status="",
                    alloy=alloy_status,
                )
            return outcome

        # ------------------------------------------------------------------
        # Backup (skip in dry-run — no state mutations)
        # ------------------------------------------------------------------
        strategy = settings.vm_backup_strategy
        if not dry_run:
            if strategy in ("vzdump", "both"):
                vzdump_cmd = (
                    f"vzdump {vmid} --compress zstd --storage {settings.vm_backup_storage}"
                    f' --notes-template "{inventory_hostname} - ansible fleet-update"'
                )
                executor.run_shell(vzdump_cmd)

            if strategy in ("snapshot", "both"):
                snap_res = snapshot_with_retry(
                    executor,
                    vmid,
                    snap_state="present",
                    retries=settings.snapshot_retries,
                    delay=settings.snapshot_retry_delay,
                    **api_params,
                )
                snap_taken = snap_res.changed
                if not snap_taken:
                    outcome.warnings.append(
                        WarningEntry(
                            host=f"{node}/vm-{vmid}",
                            task=f"Snapshot {vmid}",
                            warning=snapshot_failure_warning(snap_res),
                            guest=WarningGuest(
                                node=node, guest_id=vmid, name=inventory_hostname
                            ),
                        )
                    )
                    snapshot_failed = True

        # Normal runs reconcile after the snapshot attempt and before package
        # upgrades.  Dry runs call the same policy in probe-only mode.
        _enforce_alloy()

        # ------------------------------------------------------------------
        # Detect package manager (Python decides, Ansible executes)
        # ------------------------------------------------------------------
        pkg_mgr = detect_pkg_mgr(executor)

        # ------------------------------------------------------------------
        # Upgrade
        # ------------------------------------------------------------------
        pkg_res = executor.run_shell(upgrade_cmd(pkg_mgr, dry_run=dry_run), ignore_errors=True)
        if pkg_res.failed and not dry_run:
            raise RuntimeError(f"Package upgrade failed (rc={pkg_res.rc}): {pkg_res.stderr or pkg_res.stdout}")
        changed = _pkg_changed(pkg_res.stdout, pkg_mgr)
        pkg_count = _vm_pkg_count(pkg_res.stdout, pkg_mgr) if (changed and not dry_run) else None
        # Simulated output is intentionally retained as would-update detail;
        # pkg_count remains real-run-only so cumulative totals stay factual.
        packages = (parse_upgraded(pkg_res.stdout, pkg_mgr) or None) if changed else None

        # ------------------------------------------------------------------
        # Reboot check (only when something actually changed, not dry-run)
        # ------------------------------------------------------------------
        rebooted = False
        if not dry_run and changed and settings.vm_auto_reboot:
            reboot_check = executor.run_shell(
                "test -f /var/run/reboot-required",
                changed_when=False,
                ignore_errors=True,
            )
            if reboot_check.rc == 0:
                executor.reboot(timeout=600)
                rebooted = True

        # ------------------------------------------------------------------
        # Health check — only when something changed
        # ------------------------------------------------------------------
        # In dry-run `changed` reflects *available* updates (apt-get -s prints the
        # same summary), but nothing was touched — never poll Kuma for a dry-run.
        kuma_id = str(settings.vm_kuma_map.get(inventory_hostname, ""))
        if kuma_id and settings.kuma_url and not dry_run and (changed or rebooted):
            kuma_url = f"{settings.kuma_url}/api/status-page/heartbeat/{settings.kuma_slug}"
            try:
                http_mod.poll_until(
                    lambda: http_mod.get_json(kuma_url),
                    lambda p: kuma_healthy(p, monitor_id=kuma_id),
                    retries=settings.kuma_health_check_retries,
                    delay=settings.kuma_health_check_delay,
                )
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"Kuma health check failed for vm-{vmid}: {exc}") from exc

        # ------------------------------------------------------------------
        # Report
        # ------------------------------------------------------------------
        status_str = vm_status(pkg_changed=changed, rebooted=rebooted, dry_run=dry_run, failed=False)
        outcome.changed = changed or rebooted or alloy_changed
        if (
            vm_should_report(pkg_changed=changed, rebooted=rebooted, failed=False)
            or alloy_status is not None
        ):
            outcome.record = VmRecord(
                node=node,
                vmid=vmid,
                name=inventory_hostname,
                status=status_str,
                pkg_count=pkg_count,
                packages=packages,
                alloy=alloy_status,
            )
        return outcome

    except Exception as exc:  # noqa: BLE001 - mirror Ansible rescue catch-all
        # ------------------------------------------------------------------
        # Rescue — rollback if snapshot was taken.
        # node_executor (bound to the Proxmox node) is used here — qm commands
        # must run on the node, not the VM guest. rollback_done is set only when
        # the rollback command succeeds AND qm status confirms the VM is running.
        # ------------------------------------------------------------------
        failed_task = getattr(exc, "step_name", type(exc).__name__)

        if snap_taken:
            try:
                rb = node_executor.run_shell(
                    f"qm rollback {vmid} BEFORE_UPDATE_AUTO",
                    ignore_errors=True,
                )
                if not rb.failed:
                    # Poll until VM is running again (up to 12 × 10 s)
                    for _ in range(12):
                        time.sleep(10)
                        chk = node_executor.run_shell(f"qm status {vmid}", changed_when=False, ignore_errors=True)
                        if "running" in chk.stdout:
                            rollback_done = True
                            break
            except Exception:  # noqa: BLE001
                rollback_done = False

        rescue_str = vm_rescue_status(rollback_done=rollback_done, snapshot_failed=snapshot_failed)
        outcome.failed = True
        outcome.record = VmRecord(
            node=node,
            vmid=vmid,
            name=inventory_hostname,
            status=rescue_str,
            alloy=None if rollback_done else alloy_status,
        )
        outcome.error = ErrorEntry(host=f"{node}/vm-{vmid}", task=str(failed_task), error=str(exc)[:300])
        outcome.warnings = list(outcome.warnings)
        return outcome

    finally:
        # ------------------------------------------------------------------
        # Always — delete snapshot
        # ------------------------------------------------------------------
        if snap_taken:
            snapshot_with_retry(
                executor,
                vmid,
                snap_state="absent",
                retries=settings.snapshot_retries,
                delay=settings.snapshot_retry_delay,
                **api_params,
            )
