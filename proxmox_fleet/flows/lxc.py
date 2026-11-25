"""lxc_update flow — the Python decomposition of roles/lxc_update/tasks/*.

Owns the full per-container control flow that used to live in main.yml's
block/rescue/always:

  introspect (fail-loud) → try: detect → [dry_check] → backup → update →
  health → report / except: rescue (rollback) / finally: cleanup

All decisions are here in Python; the Executor + http module do the actual work.
Status strings come from proxmox_fleet.status (byte-parity with the old Jinja).
"""

from __future__ import annotations

import importlib
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from proxmox_fleet import http as http_mod
from proxmox_fleet.briefing import format_disk_usage_warning
from proxmox_fleet.changes import lxc_os_changed, lxc_os_pkg_count
from proxmox_fleet.cluster import DEFAULT_CLUSTER, api_creds, map_lookup, matches_any, split_qualified
from proxmox_fleet.disk_usage import collect_lxc_disk_insight
from proxmox_fleet.executor import Executor, snapshot_failure_warning, snapshot_with_retry
from proxmox_fleet.flows._pkg import kuma_healthy
from proxmox_fleet.log_plugins import (
    LogCatalogue,
    community_script_identity,
    resolve_disk_usage_policy,
)
from proxmox_fleet.models.log_plugins import GuestLogOverride
from proxmox_fleet.lxc_parse import (
    os_version_matches,
    parse_ct_script,
    parse_df_available_kb,
    parse_df_percent,
    parse_os_release,
    parse_pct_config,
    parse_pct_status,
    resource_scale_plan,
)
from proxmox_fleet.models.settings import GlobalSettings
from proxmox_fleet.pkg_detail import parse_upgraded, pkg_mgr_for_ostype
from proxmox_fleet.runner import UnreachableHostError
from proxmox_fleet.models.state import (
    DiskUsageInsight,
    ErrorEntry,
    HousekeepingSummary,
    LxcRecord,
    WarningEntry,
    WarningGuest,
)
from proxmox_fleet.status import (
    lxc_app_did_update,
    lxc_app_status,
    lxc_dry_run_status,
    lxc_os_status,
    lxc_rescue_app_status,
    lxc_should_report,
)


def _vprint(node: str, lxc_id: str, name: str, msg: str) -> None:
    print(f"  [{node}/{lxc_id} {name}] {msg}")


def _guest_warning(
    node: str,
    lxc_id: str,
    name: str,
    *,
    task: str,
    warning: str,
    notifying: Optional[bool] = None,
    disk_usage: Optional[DiskUsageInsight] = None,
) -> WarningEntry:
    """Build a container warning carrying its display identity.

    ``host`` keeps the stable historical ``node/id`` identity; ``guest`` is the
    optional display metadata that lets the briefing name idle/suppressed
    guests too (their ``LxcRecord`` is intentionally absent).
    """
    return WarningEntry(
        host=f"{node}/{lxc_id}",
        task=task,
        warning=warning,
        notifying=notifying,
        disk_usage=disk_usage,
        guest=WarningGuest(node=node, guest_id=lxc_id, name=name),
    )


class HealthCheckError(RuntimeError):
    """Kuma health check timed out — triggers rescue/rollback."""


@dataclass
class LxcFlowOutcome:
    """Everything the driver needs to fold this container into the FleetState.

    ``error`` carries the single rescue-path exception; ``errors`` carries the
    non-raising update failures (OS and/or app), which are reported without
    aborting the flow and so can be more than one per container.
    """

    record: Optional[LxcRecord] = None
    changed: bool = False
    failed: bool = False
    error: Optional[ErrorEntry] = None
    errors: List[ErrorEntry] = field(default_factory=list)
    warnings: List[WarningEntry] = field(default_factory=list)
    housekeeping_attempted: bool = False

    @property
    def should_report(self) -> bool:
        return self.record is not None


_FAILURE_DETAIL_MAX = 400

# Community-script msg_error output is colourised even under TERM=dumb/PHS_SILENT
# (verified against a live exit-203 run), and every line is prefixed with a bare
# ESC[K. Left in, the escapes eat the character budget and render as noise in the
# briefing, so they are stripped before truncation.
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _failure_detail(res: Any) -> str:
    """One-line tail of a failed primitive's output, for the Error Log.

    stderr first, stdout as the fallback: apt writes its ``E: ...`` lines to
    stderr, and the community update scripts send msg_error there too while
    stdout carries only their ASCII-art banner.

    The *tail* is kept because the operative line comes last, and the budget is
    generous enough for several lines — the community scripts' final line can be
    a misleading fallthrough ("You need to set 'CTID' variable"), with the real
    cause ("Container OS debian 12 does not match the recommended debian 13")
    two lines above it.
    """
    text = (getattr(res, "stderr", "") or "").strip() or (getattr(res, "stdout", "") or "").strip()
    text = _ANSI_RE.sub("", text).strip()
    if not text:
        return f"command failed (rc={getattr(res, 'rc', '?')}) with no output"
    flat = " ".join(text.split())
    if len(flat) > _FAILURE_DETAIL_MAX:
        flat = "..." + flat[-_FAILURE_DETAIL_MAX:]
    return flat


_KIB_PER_GIB = 1024 * 1024
_COMMUNITY_STORAGE_ABORT_PERCENT = 80


def _has_minimum_free_space(df_stdout: str, minimum_gb: float) -> bool:
    available_kb = parse_df_available_kb(df_stdout)
    return available_kb is not None and available_kb >= minimum_gb * _KIB_PER_GIB


def _read_disk_facts(executor: Executor, lxc_id: str) -> Dict[str, Any]:
    """Re-read the root/boot ``df`` facts the introspect primitive captured.

    Used after housekeeping reclaimed local cache/log space so the disk warning
    and the community-script storage guard judge the *current* free space
    instead of the pre-cleanup reading. Read-only (``pct exec ... df``); on a
    failed/empty read the original fact is left untouched, which fails safe to
    the more conservative pre-cleanup warning.
    """
    facts: Dict[str, Any] = {}
    for key, path in (("df_stdout", "/"), ("boot_df_stdout", "/boot")):
        res = executor.run_shell(
            f"pct exec {lxc_id} -- df -Pk {path}",
            changed_when=False,
            ignore_errors=True,
        )
        if not getattr(res, "failed", False) and str(getattr(res, "stdout", "")).strip():
            facts[key] = res.stdout
    return facts


def disk_warning(
    introspect_facts: Dict[str, Any], threshold: int, minimum_free_gb: float,
) -> Optional[str]:
    """Warn only when rootfs utilization is high *and* free space is scarce.

    Unknown free-space output fails safe: the existing percentage warning is
    retained. This applies to every container because apt can also run out of
    space, regardless of whether a community update script exists.
    """
    df_stdout = str(introspect_facts.get("df_stdout", ""))
    used = parse_df_percent(df_stdout)
    if used is None or used < threshold or _has_minimum_free_space(df_stdout, minimum_free_gb):
        return None
    available_kb = parse_df_available_kb(df_stdout)
    free = f", {available_kb / _KIB_PER_GIB:.1f} GiB free" if available_kb is not None else ""
    return (
        f"rootfs {used}% full{free} — apt can fail to unpack; keep at least "
        f"{minimum_free_gb:g} GiB free"
    )


_DISK_INSIGHT_DETAIL_MAX = 160


def _disk_insight_with_finding(
    insight: DiskUsageInsight, finding: Optional[str]
) -> DiskUsageInsight:
    """Fold the bounded disk-policy finding into the insight detail."""
    if not finding:
        return insight
    detail = "; ".join(
        part for part in (insight.detail.strip(), finding.strip()) if part
    )
    try:
        return insight.with_detail(detail[:_DISK_INSIGHT_DETAIL_MAX])
    except ValueError:
        # A diagnostic detail problem must never discard a valid measurement.
        return insight


def _disk_usage_insight(
    executor: Executor,
    lxc_id: str,
    *,
    introspect_facts: Dict[str, Any],
    catalogue: Optional[LogCatalogue],
    script_id: Optional[str],
    log_override: Optional[GuestLogOverride],
    auto: bool,
) -> Optional[DiskUsageInsight]:
    """One bounded rootfs breakdown for an already-existing low-space warning.

    Read-only and strictly optional diagnostics: an unavailable catalogue,
    invalid policy, transport failure or malformed helper result returns None
    so the caller keeps the original warning and the update continues.
    """
    try:
        policy, policy_finding = resolve_disk_usage_policy(
            catalogue,
            script_id=script_id,
            override=log_override,
            auto=auto,
        )
        insight = collect_lxc_disk_insight(
            executor,
            lxc_id,
            df_stdout=str(introspect_facts.get("df_stdout", "")),
            policy=policy,
        )
        return _disk_insight_with_finding(insight, policy_finding)
    except Exception:  # noqa: BLE001 - diagnostics must never gate the update
        return None


def _ct_script_uses_storage_guard(content: str) -> bool:
    return bool(re.search(r"^[ \t]*check_container_storage[ \t]*$", content, re.MULTILINE))


def bypass_community_storage_guard(introspect_facts: Dict[str, Any], minimum_free_gb: float) -> bool:
    """Allow a >80% community-script update when absolute free space is ample.

    The upstream guard checks ``/boot``. The introspect primitive captures that
    exact path; missing data fails closed and leaves the upstream guard intact.
    """
    df_stdout = str(introspect_facts.get("boot_df_stdout", ""))
    used = parse_df_percent(df_stdout)
    return bool(
        used is not None
        and used > _COMMUNITY_STORAGE_ABORT_PERCENT
        and _has_minimum_free_space(df_stdout, minimum_free_gb)
    )


def os_mismatch_warning(introspect_facts: Dict[str, Any], ct_info: Dict[str, Any],
                        script_name: str) -> Optional[str]:
    """Warning text when the container OS is older than the ct script's target.

    This is the CT 123 failure mode: check_container_os_guard() refuses to update,
    start() returns, and the ct script falls through to build_container, which
    exits 203 with the misleading "You need to set 'CTID' variable".
    """
    cur = parse_os_release(str(introspect_facts.get("os_release_stdout", "")))
    rec_os = str(ct_info.get("var_os", ""))
    rec_ver = str(ct_info.get("var_version", ""))
    if os_version_matches(cur["id"], cur["version_id"], rec_os, rec_ver):
        return None
    return (f"container runs {cur['id']} {cur['version_id']} but ct/{script_name}.sh targets "
            f"{rec_os} {rec_ver} — app updates will fail (exit 203) until the OS is upgraded")


def _build_shell(lxc_os: str) -> str:
    """Return the correct shell for this OS type inside the container."""
    return "ash" if lxc_os == "alpine" else "bash"


def _os_update_cmd(lxc_id: str, lxc_os: str) -> str:
    """Build the OS package upgrade command for this container.

    ``LC_ALL=C`` pins the locale so lxc_os_changed() sees canonical apt/apk/dnf
    summary lines regardless of the container's configured locale.
    """
    if lxc_os in ("debian", "ubuntu", "devuan"):
        # DEBIAN_FRONTEND=noninteractive: -y alone does not suppress debconf
        # prompts, which would stall an unattended pct exec forever.
        apt_env = "LC_ALL=C DEBIAN_FRONTEND=noninteractive"
        return (
            f"pct exec {lxc_id} -- bash -c "
            f"'{apt_env} apt-get update && {apt_env} apt-get -y dist-upgrade && "
            f"{apt_env} apt-get clean'"
        )
    if lxc_os == "alpine":
        return f"pct exec {lxc_id} -- ash -c 'LC_ALL=C apk -U upgrade'"
    # fedora / arch / other
    return (
        f"pct exec {lxc_id} -- bash -c "
        f"'LC_ALL=C dnf -y upgrade || LC_ALL=C pacman -Syyu --noconfirm'"
    )


def _dpkg_hash_cmd(lxc_id: str, lxc_os: str) -> str:
    """Build the command to capture a hash of the installed package set.

    ``LC_ALL=C`` makes the ``sort`` order locale-independent so the hash is
    stable across runs (and across hosts with different locales).
    """
    if lxc_os == "alpine":
        return f"pct exec {lxc_id} -- ash -c 'LC_ALL=C apk info -v 2>/dev/null | LC_ALL=C sort | md5sum'"
    if lxc_os in ("debian", "ubuntu", "devuan"):
        return f"pct exec {lxc_id} -- bash -c 'LC_ALL=C dpkg-query -W 2>/dev/null | LC_ALL=C sort | md5sum'"
    return ""  # non-apt OS: skip hash


def _read_version(executor: Executor, lxc_id: str, script_name: str, os_type: str) -> str:
    """Read the installed app version from ~/.scriptname inside the container.

    Uses the OS-appropriate shell (``ash`` on Alpine, else ``bash``) — Alpine
    containers frequently ship no bash, so a hardcoded bash read returns empty.
    """
    safe = script_name.lower().replace("-", "")
    shell = _build_shell(os_type)
    cmd = f"pct exec {lxc_id} -- {shell} -c 'cat ~/.{safe} 2>/dev/null || echo \"\"'"
    res = executor.run_shell(cmd, changed_when=False)
    return res.stdout.strip()


def _discover_lxcs(
    executor: Executor,
    settings: GlobalSettings,
    *,
    cluster: str = DEFAULT_CLUSTER,
) -> List[str]:
    """List container VMIDs on the node that carry any of the configured fleet tags,
    plus any IDs explicitly listed in os_only_lxc_list (OS updates only — they lack
    /usr/bin/update, so the flow naturally reports app="NO SCRIPT").

    *cluster* is the owning node's cluster: os_only_lxc_list/exclude_list tokens
    are filtered to those that apply to it (bare, or exactly qualified for it)
    BEFORE building the shell grep regex — a qualified token's ``/`` must never
    land in the pattern.
    """
    tag_regex = "|".join(settings.lxc_tags)
    # Bare vmid part only — the cluster qualifier (if any) never reaches the
    # shell regex, and tokens for another cluster are dropped entirely.
    extra_ids = [
        vmid
        for tok_cluster, vmid in (split_qualified(x) for x in settings.os_only_lxc_list)
        if tok_cluster is None or tok_cluster == cluster
    ]
    extra_clause = ""
    if extra_ids:
        extra_regex = "|".join(extra_ids)
        extra_clause = f' || echo "$vmid" | grep -qxE \'({extra_regex})\''
    # Use `while read vmid rest` instead of awk to extract the first field —
    # awk's $1 gets expanded through extravars/Jinja2/shell quoting layers.
    # if/fi ensures the loop always exits 0 (grep non-match would exit 1 and
    # cause _harvest() to discard stdout as a failed task).
    cmd = (
        f"pct list | tail -n +2 | while read vmid rest; do "
        f"if pct config \"$vmid\" 2>/dev/null | grep -qE '^tags:.*({tag_regex})'{extra_clause}; "
        f"then echo \"$vmid\"; fi; done"
    )
    res = executor.run_shell(cmd, changed_when=False)
    if getattr(res, "unreachable", False):
        raise UnreachableHostError(f"node unreachable: {res.stderr or '(no stderr)'}")
    if res.failed:
        raise RuntimeError(f"discover_lxcs shell failed (rc={res.rc}): {res.stderr or '(no stderr)'}")
    raw_ids = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    return [lxc_id for lxc_id in raw_ids if not matches_any(settings.exclude_list, cluster, lxc_id)]


def run_lxc_update(
    node: str,
    lxc_id: str,
    executor: Executor,
    settings: GlobalSettings,
    *,
    dry_run: bool = False,
    api_host: str = "",
    cluster: str = DEFAULT_CLUSTER,
    alloy_config: Optional[Any] = None,
    alloy_only: bool = False,
    catalogue: Optional[LogCatalogue] = None,
    log_override: Optional[GuestLogOverride] = None,
) -> LxcFlowOutcome:
    """Run the whole lxc_update flow for one container. Never raises — failures
    are captured into the outcome (FAILED record + error entry), mirroring rescue.

    Args:
        node:      Proxmox node inventory hostname (used in LxcRecord.node).
        lxc_id:    Container VMID string (e.g. "101").
        executor:  Bound to the Proxmox node; uses run_shell for pct commands.
        settings:  GlobalSettings from vars.yml.
        dry_run:   When True, detect phase runs (version compare) but no updates.
        api_host:  The node's ansible_host IP for the Proxmox API (snapshot calls).
                   Required when lxc_backup_strategy includes 'snapshot'.
        cluster:   The owning node's cluster — resolves qualified (``cluster/id``)
                   entries in the exclude lists and lxc_kuma_map against this
                   container; a bare token still matches in any cluster.
        catalogue: Immutable log catalogue loaded once by the driver. Required
                   whenever Alloy logging preparation can run; an unavailable
                   catalogue leaves the installed Alloy config untouched rather
                   than enforcing a journal-only fallback. It is also consulted
                   (optionally, fail-open) for per-service disk-ratio
                   expectations when an existing low-space warning fires.
        log_override: Already full-discovery-validated guest override, if any.
    """

    # ------------------------------------------------------------------
    # Introspect — OUTSIDE try/except (fail loud like Ansible block does).
    # Templates and introspect failures abort without hitting rescue.
    # ------------------------------------------------------------------
    introspect_res = executor.introspect(lxc_id)
    config_stdout = str(introspect_res.facts.get("config_stdout", ""))
    pct_info = parse_pct_config(config_stdout)
    name: str = pct_info["name"]
    lxc_os: str = pct_info["os_type"]
    is_template: bool = pct_info["is_template"]

    # Resolve the community-script identity exactly once, immediately after
    # introspection: logging selection is offline and must never infer a
    # service from the container hostname or a running unit. The detect phase
    # below reuses this value instead of parsing the same update script again.
    script_id: Optional[str] = community_script_identity(introspect_res.facts)

    if is_template:
        return LxcFlowOutcome()  # skipped, no record

    status_stdout = str(introspect_res.facts.get("status_stdout", ""))
    status_info = parse_pct_status(status_stdout)
    is_running: bool = status_info["is_running"]
    was_stopped: bool = status_info["was_stopped"]

    # --alloy-only is logging audit/preparation only: a stopped guest is not
    # made reachable (and never started) because there is nothing it can
    # verify while stopped. Ordinary updates keep their existing start/stop
    # behaviour.
    if alloy_only and (was_stopped or not is_running):
        return LxcFlowOutcome()

    if was_stopped:
        executor.pct_start(lxc_id)
        time.sleep(5)
        # Re-read status after start (conditional — can't batch with introspect)
        status_res2 = executor.run_shell(f"pct status {lxc_id}", changed_when=False)
        is_running = parse_pct_status(status_res2.stdout)["is_running"]

    # ------------------------------------------------------------------
    # State tracked across try/finally
    # ------------------------------------------------------------------
    snap_taken = False
    snapshot_failed = False
    rollback_done = False
    outcome = LxcFlowOutcome()
    alloy_status: Optional[str] = None
    alloy_changed = False

    def _enforce_alloy() -> None:
        nonlocal alloy_status, alloy_changed
        if alloy_config is None:
            return
        alloy_mod = importlib.import_module("proxmox_fleet.alloy")
        result = alloy_mod.reconcile_alloy(
            executor,
            alloy_config,
            dry_run=dry_run,
            lxc_id=lxc_id,
        )
        alloy_status = result.status
        alloy_changed = result.changed
        if result.warning:
            outcome.warnings.append(_guest_warning(
                node, lxc_id, name,
                task="Alloy compliance",
                warning=result.warning,
                notifying=True,
            ))

    # Alloy-enabled guests always receive shared logging preparation on a
    # normal run — even when housekeeping is disabled and the guest is not a
    # timer target — because the later _enforce_alloy() must not reconcile the
    # journal-only base over a selected guest's managed file sources. A
    # source-free selection (intentional empty or unresolved identity) yields
    # the exact base instead. Only the housekeeping opt-in adds acknowledged
    # archival, retention and cache cleanup. Failures here are warnings, never
    # a failed OS/app status.
    housekeeping_summary: Optional[HousekeepingSummary] = None
    housekeeping_changed = False

    def _fold_housekeeping(hk: Any) -> None:
        nonlocal alloy_config, housekeeping_changed, housekeeping_summary
        housekeeping_changed = hk.changed
        housekeeping_summary = hk.summary
        notifying_messages = set(hk.notifying_warnings)
        for message in hk.warnings:
            outcome.warnings.append(_guest_warning(
                node, lxc_id, name,
                task="Housekeeping",
                warning=message,
                notifying=bool(hk.failed or message in notifying_messages),
            ))
        # A failed/unverified selection never falls back to the journal-only
        # base: leave the guest's installed Alloy config untouched. Only a
        # verified effective config is enforced later — including the
        # source-free base for an intentional empty selection or an unresolved
        # identity, whose old generated app readers are replaced by base.
        if hk.failed or hk.effective_alloy is None:
            alloy_config = None
        else:
            alloy_config = hk.effective_alloy
        if housekeeping_summary is not None and housekeeping_summary.bytes_reclaimed > 0:
            try:
                introspect_res.facts.update(_read_disk_facts(executor, lxc_id))
            except Exception:  # noqa: BLE001 - best-effort refresh, keep prior facts
                pass

    if not alloy_only and matches_any(
        settings.lxc_housekeeping_exclude_list, cluster, lxc_id
    ):
        # Exclusion must not rewrite the guest's installed managed readers
        # from the journal-only base: no preparation and no later enforcement.
        alloy_config = None
    elif not alloy_only and settings.housekeeping_enabled:
        if catalogue is None:
            # Production fails fast before workers when the catalogue cannot be
            # loaded; a direct caller without one must not run a partial policy
            # or rewrite managed sources from the base.
            outcome.warnings.append(_guest_warning(
                node, lxc_id, name,
                task="Housekeeping",
                warning="log catalogue unavailable; housekeeping and Alloy "
                        "reconciliation skipped",
                notifying=True,
            ))
            alloy_config = None
        else:
            housekeeping_mod = importlib.import_module("proxmox_fleet.housekeeping")
            try:
                hk = housekeeping_mod.run_housekeeping(
                    executor,
                    settings,
                    node=node,
                    cluster=cluster,
                    lxc_id=lxc_id,
                    name=name,
                    desired_alloy=alloy_config,
                    catalogue=catalogue,
                    script_id=script_id,
                    log_override=log_override,
                    dry_run=dry_run,
                )
            except Exception as exc:  # noqa: BLE001 - maintenance must never abort an update
                outcome.warnings.append(_guest_warning(
                    node, lxc_id, name,
                    task="Housekeeping",
                    warning=f"housekeeping unavailable ({type(exc).__name__})",
                    notifying=True,
                ))
                alloy_config = None
            else:
                _fold_housekeeping(hk)
    elif not alloy_only and alloy_config is not None:
        if catalogue is None:
            outcome.warnings.append(_guest_warning(
                node, lxc_id, name,
                task="Housekeeping",
                warning="log catalogue unavailable; Alloy configuration left unchanged",
                notifying=True,
            ))
            alloy_config = None
        else:
            housekeeping_mod = importlib.import_module("proxmox_fleet.housekeeping")
            try:
                hk = housekeeping_mod.prepare_lxc_logging(
                    executor,
                    settings,
                    node=node,
                    cluster=cluster,
                    lxc_id=lxc_id,
                    name=name,
                    base=alloy_config,
                    catalogue=catalogue,
                    script_id=script_id,
                    log_override=log_override,
                    dry_run=dry_run,
                    allow_install=False,
                )
            except Exception as exc:  # noqa: BLE001 - maintenance must never abort an update
                outcome.warnings.append(_guest_warning(
                    node, lxc_id, name,
                    task="Housekeeping",
                    warning=f"housekeeping unavailable ({type(exc).__name__})",
                    notifying=True,
                ))
                alloy_config = None
            else:
                _fold_housekeeping(hk)

    # Health warnings are raised before any update runs — and outside the try, so
    # they survive a later failure and are emitted on the dry-run path too, which
    # is the point: they are meant to arrive before the maintenance window, not
    # in the same briefing as the failure they predict. Disk facts were refreshed
    # above whenever housekeeping actually reclaimed space.
    disk_msg = disk_warning(
        introspect_res.facts,
        settings.lxc_disk_warn_percent,
        settings.lxc_disk_min_free_gb,
    )
    if disk_msg:
        # Only the already-existing low-space warning gets one bounded rootfs
        # breakdown. Healthy/ample-free guests and a warning cleared by the
        # post-cleanup df refresh above do no diagnostic work, and this never
        # sets notifying/failed or creates a separate notification.
        disk_insight = _disk_usage_insight(
            executor,
            lxc_id,
            introspect_facts=introspect_res.facts,
            catalogue=catalogue,
            script_id=script_id,
            log_override=log_override,
            auto=settings.alloy_log_plugins_auto,
        )
        disk_text = disk_msg
        if disk_insight is not None:
            try:
                disk_text = format_disk_usage_warning(disk_msg, disk_insight)
            except Exception:  # noqa: BLE001 - keep the plain warning
                disk_insight = None
        if disk_insight is not None:
            outcome.warnings.append(_guest_warning(
                node, lxc_id, name,
                task="disk space",
                warning=disk_text,
                disk_usage=disk_insight,
            ))
        else:
            outcome.warnings.append(_guest_warning(
                node, lxc_id, name,
                task="disk space",
                warning=disk_text,
            ))

    api_params: Dict[str, Any] = {
        "api_host": api_host,
        **api_creds(settings, cluster),
        "timeout": settings.snapshot_timeout,
        "api_timeout": settings.snapshot_api_timeout,
    }

    try:
        # Alloy-only deliberately skips snapshots and all package/application
        # work and never starts a stopped guest (the earlier stop check returns
        # before pct_start); a running guest is only probed/reconciled.
        if alloy_only:
            if alloy_config is not None and catalogue is None:
                outcome.warnings.append(_guest_warning(
                    node, lxc_id, name,
                    task="Alloy logging",
                    warning="log catalogue unavailable; Alloy configuration left unchanged",
                    notifying=True,
                ))
            elif alloy_config is not None:
                # Logging-only preparation: probe layout/access, repair scoped
                # ACLs, render live file sources and reconcile for real. Unlike
                # run_housekeeping it never archives/caches/prunes. The installer
                # capability is preserved here (allow_install=True) so the audit
                # mode can still deploy Alloy on a guest that lacks it.
                housekeeping_mod = importlib.import_module("proxmox_fleet.housekeeping")
                prepared = housekeeping_mod.prepare_lxc_logging(
                    executor,
                    settings,
                    node=node,
                    cluster=cluster,
                    lxc_id=lxc_id,
                    name=name,
                    base=alloy_config,
                    catalogue=catalogue,
                    script_id=script_id,
                    log_override=log_override,
                    dry_run=dry_run,
                    allow_install=True,
                )
                outcome.changed = prepared.changed
                # A logging-only run's exit status must reflect a rejected
                # preparation: there is no package/OS work to report instead.
                outcome.failed = prepared.failed
                for message in prepared.warnings:
                    outcome.warnings.append(_guest_warning(
                        node, lxc_id, name,
                        task="Alloy logging",
                        warning=message,
                        notifying=True,
                    ))
                if prepared.summary is not None:
                    outcome.record = LxcRecord(
                        node=node,
                        name=name,
                        id=lxc_id,
                        app="",
                        os="",
                        snap=False,
                        housekeeping=prepared.summary,
                    )
            return outcome

        # ------------------------------------------------------------------
        # Detect — parse the update script pulled by introspect
        # ------------------------------------------------------------------
        ct_script_name: Optional[str] = None
        ct_script_content = ""
        ct_info: Dict[str, Any] = {}

        # Use the identity already resolved from the introspect facts; this
        # phase adds no second parser and makes no service/hostname guess.
        lxc_no_update_script = script_id is None
        app_excluded = matches_any(settings.app_update_exclude_list, cluster, lxc_id)

        if settings.lxc_verbose:
            _vprint(node, lxc_id, name, f"script={'NONE' if lxc_no_update_script else 'found'}")

        if not lxc_no_update_script:
            ct_script_name = script_id
            assert ct_script_name is not None  # lxc_no_update_script is script_id is None

            if settings.lxc_verbose:
                _vprint(node, lxc_id, name, f"ct_script={ct_script_name}")

            # Fetch the ct script from GitHub (local manager has outbound HTTPS)
            gh_url = (
                f"https://raw.githubusercontent.com/community-scripts/ProxmoxVE"
                f"/main/ct/{ct_script_name}.sh"
            )
            try:
                ct_script_content = http_mod.request(gh_url).body
                ct_info = parse_ct_script(ct_script_content)
            except Exception:  # noqa: BLE001 - fail-open like detect.yml failed_when: false
                ct_info = parse_ct_script("")

        # Placed after detect (it needs the ct script's var_os/var_version) but
        # before the dry-run return, so --dry-run reports it too.
        if ct_script_name and not app_excluded:
            os_msg = os_mismatch_warning(introspect_res.facts, ct_info, ct_script_name)
            if os_msg:
                outcome.warnings.append(_guest_warning(
                    node, lxc_id, name,
                    task="container OS",
                    warning=os_msg,
                ))

        # ------------------------------------------------------------------
        # Dry-check — version compare only, no mutations
        # ------------------------------------------------------------------
        if dry_run:
            # Normal dry runs audit Alloy too, but reconciliation itself is
            # probe-only and returns notifying drift warnings.
            _enforce_alloy()
            if app_excluded:
                dry_status = "SKIPPED"
            else:
                gh_repo = ct_info.get("gh_repo", "")
                installed_ver = ""
                latest_tag = ""
                fetch_ok = True

                if ct_script_name and gh_repo:
                    installed_ver = _read_version(executor, lxc_id, ct_script_name, lxc_os)
                    try:
                        data = http_mod.get_json(
                            f"https://api.github.com/repos/{gh_repo}/releases/latest",
                            headers={"Accept": "application/vnd.github+json"},
                        )
                        latest_tag = str((data or {}).get("tag_name", "")).strip()
                    except Exception:  # noqa: BLE001
                        fetch_ok = False

                dry_status = lxc_dry_run_status(
                    gh_repo=gh_repo,
                    fetch_ok=fetch_ok,
                    installed_ver=installed_ver,
                    latest_tag=latest_tag,
                )
            outcome.changed = outcome.changed or housekeeping_changed
            outcome.record = LxcRecord(
                node=node, name=name, id=lxc_id,
                app=dry_status, os="", snap=False, alloy=alloy_status,
                housekeeping=housekeeping_summary,
            )
            return outcome

        # ------------------------------------------------------------------
        # Backup
        # ------------------------------------------------------------------
        strategy = settings.lxc_backup_strategy
        if strategy in ("vzdump", "both"):
            executor.vzdump(lxc_id, backup_storage=settings.lxc_backup_storage, lxc_name=name)

        if strategy in ("snapshot", "both") and not matches_any(
            settings.snapshot_exclude_list, cluster, lxc_id
        ):
            snap_res = snapshot_with_retry(executor, lxc_id, snap_state="present",
                                           retries=settings.snapshot_retries,
                                           delay=settings.snapshot_retry_delay,
                                           **api_params)
            snap_taken = snap_res.changed
            if settings.lxc_verbose:
                _vprint(node, lxc_id, name, f"snapshot={'taken' if snap_taken else 'FAILED'}")
            if not snap_taken:
                outcome.warnings.append(_guest_warning(
                    node, lxc_id, name,
                    task="Create snapshot",
                    warning=snapshot_failure_warning(snap_res),
                ))
                snapshot_failed = True

        # Alloy changes happen after the snapshot attempt and before package
        # work, so a later successful rollback reverts them with the guest.
        _enforce_alloy()

        # ------------------------------------------------------------------
        # Update
        # ------------------------------------------------------------------
        # 1. Read pre-update version
        ver_before = ""
        if ct_script_name and not lxc_no_update_script and not app_excluded:
            ver_before = _read_version(executor, lxc_id, ct_script_name, lxc_os)

        # 2. OS update (skip if excluded)
        os_res_stdout = ""
        os_failed = False
        if not matches_any(settings.os_update_exclude_list, cluster, lxc_id):
            os_cmd = _os_update_cmd(lxc_id, lxc_os)
            os_res = executor.lxc_os_update(lxc_id, os_update_cmd=os_cmd)
            os_res_stdout = os_res.stdout
            os_failed = os_res.failed
            if os_failed:
                outcome.errors.append(ErrorEntry(
                    host=f"{node}/{lxc_id}", task="OS update", error=_failure_detail(os_res),
                ))
            if settings.lxc_verbose:
                summary = (os_res.stdout or "").strip().replace("\n", " ")[:120]
                _vprint(node, lxc_id, name, f"os_update: {'FAILED' if os_failed else 'ok'}  {summary}")

        # 3. dpkg hash before app update
        dpkg_before = ""
        if not lxc_no_update_script and not app_excluded:
            hash_cmd = _dpkg_hash_cmd(lxc_id, lxc_os)
            if hash_cmd:
                dpkg_res = executor.run_shell(hash_cmd, changed_when=False)
                dpkg_before = dpkg_res.stdout.strip()

        # 4-5. App update with resource scaling (primitive handles scale up/down).
        # The plan is always computed — it is cheap and shows up under --verbose —
        # but acting on it is opt-in: upstream no longer scales at build time, so
        # executing it adds `pct set` calls the ct scripts themselves do not make.
        scale = resource_scale_plan(ct_info, pct_info)
        needs_scale = scale["needs_scale"] and settings.lxc_resource_scaling
        if settings.lxc_verbose and scale["needs_scale"]:
            _vprint(node, lxc_id, name,
                    f"resources: {scale['run_cpu']}c/{scale['run_ram']}M → "
                    f"{scale['build_cpu']}c/{scale['build_ram']}M"
                    f"{'' if needs_scale else ' (lxc_resource_scaling off — not applied)'}")

        app_failed = False
        app_changed = False
        shell = _build_shell(lxc_os)

        if not lxc_no_update_script and not app_excluded:
            app_res = executor.lxc_app_update(
                lxc_id,
                lxc_shell=shell,
                lxc_unattended=settings.lxc_unattended,
                lxc_needs_scale=bool(needs_scale),
                lxc_build_cpu=scale["build_cpu"],
                lxc_build_ram=scale["build_ram"],
                lxc_run_cpu=scale["run_cpu"],
                lxc_run_ram=scale["run_ram"],
                lxc_bypass_storage_guard=(
                    _ct_script_uses_storage_guard(ct_script_content)
                    and bypass_community_storage_guard(
                        introspect_res.facts, settings.lxc_disk_min_free_gb
                    )
                ),
            )
            app_failed = app_res.failed
            app_changed = not app_res.failed  # tentative; overridden below by version/hash
            if app_failed:
                outcome.errors.append(ErrorEntry(
                    host=f"{node}/{lxc_id}", task="app update", error=_failure_detail(app_res),
                ))
            if settings.lxc_verbose:
                summary = (app_res.stdout or "").strip().replace("\n", " ")[:120]
                _vprint(node, lxc_id, name, f"app_update: {'FAILED' if app_failed else 'ok'}  {summary}")

        # 6-7. dpkg hash after + version after (batched into one primitive)
        dpkg_after = ""
        ver_after = ""
        if not lxc_no_update_script and not app_excluded:
            hash_cmd = _dpkg_hash_cmd(lxc_id, lxc_os)
            safe_script_name = ct_script_name.lower().replace("-", "") if ct_script_name else ""
            post_res = executor.post_update(
                lxc_id,
                lxc_shell=shell,
                dpkg_hash_cmd=hash_cmd,
                lxc_script_name=safe_script_name,
            )
            dpkg_after = str(post_res.facts.get("dpkg_hash_after", "")).strip()
            ver_after = str(post_res.facts.get("version_after", "")).strip()
            if settings.lxc_verbose and ct_script_name:
                dpkg_diff = "dpkg=changed" if dpkg_before != dpkg_after else "dpkg=same"
                _vprint(node, lxc_id, name, f"ver: {ver_before!r} → {ver_after!r}  {dpkg_diff}")

        # 9. Wait for Proxmox task locks
        time.sleep(5)

        # 10. Reboot check — unconditional (parity with the old update.yml): an
        # OS update alone can install a kernel, and os_only_lxc_list containers
        # never have an update script, so gating on it would skip their reboots.
        reboot_done = False
        reboot_chk = executor.run_shell(
            f"pct exec {lxc_id} -- test -f /var/run/reboot-required",
            changed_when=False, ignore_errors=True,
        )
        if reboot_chk.rc == 0 and settings.lxc_auto_reboot:
            executor.run_shell(f"pct reboot {lxc_id}")
            reboot_done = True

        # ------------------------------------------------------------------
        # Health check (only when something changed)
        # ------------------------------------------------------------------
        app_status_str = lxc_app_status(
            is_template=is_template,
            is_running=is_running,
            dry_run=False,
            no_update_script=lxc_no_update_script,
            excluded=app_excluded,
            app_failed=app_failed,
            app_changed=app_changed,
            ver_before=ver_before,
            ver_after=ver_after,
            dpkg_before=dpkg_before,
            dpkg_after=dpkg_after,
        )
        os_changed = lxc_os_changed(os_res_stdout)
        # Structured decision (shared with lxc_app_status) — never re-parse the
        # rendered status string for control flow.
        app_did_update = lxc_app_did_update(
            no_update_script=lxc_no_update_script,
            excluded=app_excluded,
            app_failed=app_failed,
            app_changed=app_changed,
            ver_before=ver_before,
            ver_after=ver_after,
            dpkg_before=dpkg_before,
            dpkg_after=dpkg_after,
        )
        something_changed = app_did_update or os_changed

        kuma_id = str(map_lookup(settings.lxc_kuma_map, cluster, lxc_id))
        if kuma_id and settings.kuma_url and something_changed:
            kuma_url = f"{settings.kuma_url}/api/status-page/heartbeat/{settings.kuma_slug}"
            try:
                http_mod.poll_until(
                    lambda: http_mod.get_json(kuma_url),
                    lambda p: kuma_healthy(p, monitor_id=kuma_id),
                    retries=settings.kuma_health_check_retries,
                    delay=settings.kuma_health_check_delay,
                )
            except Exception as exc:  # noqa: BLE001
                raise HealthCheckError(f"Kuma health check failed for {lxc_id}: {exc}") from exc

        # ------------------------------------------------------------------
        # Report
        # ------------------------------------------------------------------
        pkg_count = lxc_os_pkg_count(os_res_stdout)
        os_status_str = lxc_os_status(
            is_template=is_template,
            is_running=is_running,
            dry_run=False,
            excluded=matches_any(settings.os_update_exclude_list, cluster, lxc_id),
            os_failed=os_failed,
            os_changed=os_changed,
            pkg_count=pkg_count,
            reboot_done=reboot_done,
        )

        outcome.changed = something_changed or alloy_changed or housekeeping_changed
        # A non-zero OS or app update does not raise (the flow carries on so the
        # other line still gets reported), but it is still a failed run: without
        # this the record says FAILED while state.failed stays false, so the exit
        # code, the history entry and the dashboard all report success.
        # Housekeeping failures never contribute here — they are warnings.
        outcome.failed = bool(outcome.errors)
        script_expected = not matches_any(settings.os_only_lxc_list, cluster, lxc_id)
        if (
            lxc_should_report(
                app_status_str,
                os_status_str,
                dry_run=False,
                script_expected=script_expected,
            )
            or alloy_status is not None
            or housekeeping_summary is not None
        ):
            # Exact OS packages (PR1) — success records only: skip when the OS
            # step failed (partial output), and store None for an empty parse
            # (non-apt OS, dnf drift) so idle-style records stay key-free.
            os_packages = None
            if not os_failed:
                os_packages = parse_upgraded(
                    os_res_stdout, pkg_mgr_for_ostype(lxc_os)) or None
            outcome.record = LxcRecord(
                node=node, name=name, id=lxc_id,
                app=app_status_str, os=os_status_str, snap=snap_taken,
                packages=os_packages,
                alloy=alloy_status,
                housekeeping=housekeeping_summary,
            )
        return outcome

    except Exception as exc:  # noqa: BLE001 - mirror Ansible rescue catch-all
        # ------------------------------------------------------------------
        # Rescue — rollback if snapshot was taken; record FAILED
        # ------------------------------------------------------------------
        failed_task = getattr(exc, "step_name", type(exc).__name__)

        if snap_taken:
            try:
                executor.pct_rollback(lxc_id)
                # Poll until container is running again (up to 12 × 10s)
                for _ in range(12):
                    time.sleep(10)
                    chk = executor.run_shell(f"pct status {lxc_id}", changed_when=False)
                    if "status: running" in chk.stdout:
                        break
                rollback_done = True
            except Exception:  # noqa: BLE001 - rollback errors are ignored
                rollback_done = False

        rescue_app = lxc_rescue_app_status(
            rollback_done=rollback_done, snapshot_failed=snapshot_failed
        )
        outcome.failed = True
        outcome.record = LxcRecord(
            node=node, name=name, id=lxc_id,
            app=rescue_app, os="FAILED", snap=False,
            # A completed rollback reverted the Alloy mutation too.  Without a
            # rollback (no snapshot or rollback failure), report what remains.
            alloy=None if rollback_done else alloy_status,
            # Housekeeping ran before the snapshot, so its reclamation and
            # logging changes are part of the snapshot and survive a rollback.
            housekeeping=housekeeping_summary,
        )
        outcome.error = ErrorEntry(
            host=f"{node}/{lxc_id}", task=str(failed_task), error=str(exc)[:300]
        )
        outcome.warnings = list(outcome.warnings)
        return outcome

    finally:
        # ------------------------------------------------------------------
        # Always — delete snapshot; stop container if it was stopped before
        # ------------------------------------------------------------------
        if snap_taken:
            snapshot_with_retry(executor, lxc_id, snap_state="absent",
                                retries=settings.snapshot_retries,
                                delay=settings.snapshot_retry_delay,
                                **api_params)

        if was_stopped and not rollback_done and not is_template:
            try:
                executor.pct_stop(lxc_id)
            except Exception as cleanup_exc:  # noqa: BLE001
                if settings.lxc_verbose:
                    _vprint(node, lxc_id, name, f"stop cleanup failed: {cleanup_exc}")
