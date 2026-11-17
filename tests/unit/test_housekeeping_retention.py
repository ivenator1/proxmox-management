"""Retention decisions against durable coverage, actual files and stored HTTP streams."""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Sequence

import pytest

from proxmox_fleet import housekeeping, housekeeping_io as io
from proxmox_fleet import housekeeping_native as native
from proxmox_fleet import housekeeping_retention as retention
from proxmox_fleet.alloy import DesiredAlloyConfig
from proxmox_fleet.housekeeping_checkpoint import CheckpointStore, GuestKey, PruneIntent, SourceIdentity
from proxmox_fleet.models.settings import GlobalSettings
from proxmox_fleet.runner import PrimitiveResult

KEY = GuestKey("cluster", "node", "123")
NOW = 1_800_000_000_000_000_000
DAY = 86_400_000_000_000
#: Explicit default-complete legacy manifests used by retention tests.  Every
#: test passes an eligibility value; no production signature defaults to this.
LEGACY_ARCHIVE_PROFILES = frozenset({"npm", "pbs"})

TASK = "/var/log/proxmox-backup/tasks/AB/UPID:node:00000001:00000002:00000003:verify:root@pam:"
NATIVE = """# unrelated policy must survive byte-for-byte
/var/log/unrelated.log {
    weekly
    rotate 4
}
/data/logs/*_access.log /data/logs/*/access.log {
    create 0644
    weekly
    rotate 4
    compress
    sharedscripts
    postrotate
        if test -f /run/nginx/nginx.pid; then { kill -USR1 $(cat /run/nginx/nginx.pid); }; fi
    endscript
}
/data/logs/*_error.log /data/logs/*/error.log {
    create 0644
    weekly
    rotate 10
    compress
    sharedscripts
    postrotate
        kill -USR1 $(cat /run/nginx/nginx.pid)
    endscript
}
/data/logs/backend.log {
    size 10M
    rotate 5
    compress
    copytruncate
}
"""


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class Guest:
    """Execution adapter: real policy/native reads and writes; no real services."""

    def __init__(self, root: Path, profiles=("npm",)):
        self.root = root
        self.profiles = set(profiles)
        self.access = True
        self.running = True
        self.journal_bytes = 0
        self.vacuum_bytes = None
        self.journal: List[str] = []
        self.native_stdout: List[str] = []
        self.native_writes: List[str] = []
        self.pruned: List[List[str]] = []
        self.prune_calls = 0
        self.prune_fail_at = None
        self.prune_failure = False
        self.probe_failure_after_write = False
        self.acknowledge_without_write = False
        self.pbs_path_recorded = True
        self.pbs_ua_recorded = True
        self.alloy_active = True
        self.before_probe = None
        self.after_prune = None
        self.put(io.POLICY_FILES["alloy_env"], housekeeping.journal_env_content(48))
        self.put(native.NPM_LOGROTATE_ORIGINAL, NATIVE)
        self.put("/proc/1/cmdline", "init\0")
        (root / "proc/1/fd").mkdir()
        (root / "proc/1/fdinfo").mkdir()
        if "npm" in self.profiles:
            self.path("/data/logs").mkdir(parents=True)
        if "pbs" in self.profiles:
            self.put(retention.PBS_API_ACCESS_LOG, "")

    def path(self, name):
        return self.root / name.lstrip("/")

    def put(self, name, value, *, age=0):
        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        os.utime(path, ns=(NOW - age, NOW - age))
        return path

    def wire(self, name):
        info = self.path(name).stat()
        profile = "npm" if name.startswith("/data/") else "pbs"
        kind = "application" if profile == "npm" else ("task" if "/tasks/" in name else "api")
        if name.endswith("/archive"):
            kind = "task_index"
        return dict(path=name, device=info.st_dev, inode=info.st_ino, size=info.st_size,
                    mtime_ns=info.st_mtime_ns, allocated_bytes=info.st_blocks * 512,
                    compression="plain", profile=profile, log_kind=kind, is_active=False)

    def files(self):
        result = []
        for root in ("/data/logs", "/var/log/proxmox-backup"):
            for path in self.path(root).rglob("*"):
                if path.is_file() and ".fleet-housekeeping-quarantine" not in path.parts:
                    result.append(self.wire("/" + str(path.relative_to(self.root))))
        return result

    def housekeeping_probe(self, lxc_id, *, logging_request=None):
        if self.before_probe:
            self.before_probe(self)
        if self.probe_failure_after_write and self.path(native.JOURNALD_DROPIN).exists():
            return PrimitiveResult(rc=1, failed=True)
        hashes = {}
        for name, path in io.POLICY_FILES.items():
            candidate = self.path(path)
            hashes[name] = sha(candidate.read_bytes()) if candidate.exists() else ""
        evidence = {
            "npm": {key: "npm" in self.profiles for key in
                    ("npm.service", "openresty.service", "app_root", "log_root", "detected")},
            "pbs": {key: "pbs" in self.profiles for key in
                    ("proxmox-backup-manager", "proxmox-backup-proxy.service", "task_root", "api_root", "detected")},
        }
        binaries = {name: "/usr/bin/" + name for name in housekeeping.REQUIRED_BINARIES}
        facts = dict(guest=dict(name="guest", os_type="debian", is_running=self.running, is_template=False),
                     disk=dict(total_bytes=100, available_bytes=50, used_percent=50.0),
                     journal_bytes=self.journal_bytes, profiles=sorted(self.profiles), files=self.files(),
                     cache_paths={}, busy_tools=[], binaries=binaries,
                     log_access_ready=self.access, log_access_detail=dict(alloy_user=True, dirs={}, files={}),
                     policy_sha256=hashes, profile_evidence=evidence,
                     logging={"plugins": {}, "sources": {}})
        return PrimitiveResult(rc=0, facts=facts)

    def housekeeping_apply(self, lxc_id, *, command):
        parts = shlex.split(command)
        if parts[:2] == ["python3", "-c"]:
            program = parts[2]
            if program == retention._PBS_PROBE_PROGRAM:
                text = "GET " + urllib.parse.urlsplit(parts[3]).path if self.pbs_path_recorded else "GET /"
                if self.pbs_ua_recorded:
                    text += " " + parts[4]
                with self.path(retention.PBS_API_ACCESS_LOG).open("a") as handle:
                    handle.write(text + "\n")
                return PrimitiveResult(rc=0)
            if program == native._WRITE_PROGRAM and self.acknowledge_without_write:
                return PrimitiveResult(rc=0)
            if program == native._WRITE_PROGRAM:
                self.native_writes.append(parts[3])
            mapped = [sys.executable, "-c", program, str(self.path(parts[3])), *parts[4:]]
            result = subprocess.run(mapped, capture_output=True, text=True, check=False)
            if program == retention._NATIVE_LOG_PROGRAM:
                self.native_stdout.append(result.stdout)
            return PrimitiveResult(
                rc=result.returncode, stdout=result.stdout.rstrip("\r\n"),
                stderr=result.stderr.rstrip("\r\n"),
            )
        if parts[0] == "install":
            self.path(parts[-1]).mkdir(parents=True, exist_ok=True)
        elif parts[0] == "logger":
            self.journal.append(parts[-1])
        elif parts[:2] == ["rm", "-f"]:
            self.path(parts[-1]).unlink(missing_ok=True)
        elif parts[0] == "journalctl" and any("vacuum" in arg for arg in parts):
            if self.vacuum_bytes is not None:
                self.journal_bytes = self.vacuum_bytes
        return PrimitiveResult(rc=0)

    def housekeeping_prune(self, lxc_id, *, files):
        self.pruned.append([item["path"] for item in files])
        self.prune_calls += 1
        if self.prune_failure or self.prune_fail_at == self.prune_calls:
            return PrimitiveResult(rc=1, failed=True)
        result = io.prune({"files": files}, sysroot=str(self.root))
        if self.after_prune:
            self.after_prune(self)
        return PrimitiveResult(rc=0, facts=result)

    def housekeeping_log_acl(
        self,
        lxc_id: str,
        *,
        roots: Sequence[str] = (),
        exact_files: Sequence[str] = (),
    ) -> PrimitiveResult:
        changed = bool(tuple(roots) or tuple(exact_files))
        return PrimitiveResult(
            rc=0,
            changed=changed,
            facts={
                "status": "complete",
                "changed": changed,
                "repaired_roots": len(tuple(roots)),
                "repaired_files": len(tuple(exact_files)),
                "skipped_missing": 0,
                "error_count": 0,
                "reason": "",
            },
        )

    def alloy_probe(self, *, lxc_id=None):
        configuration = self.path("/etc/alloy/config.alloy")
        return PrimitiveResult(rc=0, facts=dict(binary_present=True, package_manager="apt",
            config_sha256=sha(configuration.read_bytes()) if configuration.exists() else "",
            journal_member=True, service_enabled=True, service_active=self.alloy_active))


class Loki:
    """Queries filter independently collected records, never manufacture query tokens."""

    def __init__(self, guest):
        self.guest = guest
        self.ready = True
        self.deliver = True
        self.wrong_task = False
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/ready":
                    self.send_response(200 if owner.ready else 503)
                    self.end_headers()
                    return
                params = urllib.parse.parse_qs(parsed.query)
                query = params["query"][0]
                result = owner.query(query)
                raw = json.dumps(dict(status="success", data=dict(resultType="streams", result=result))).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:" + str(self.server.server_port)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def query(self, query):
        if not self.deliver:
            return []
        selector, pipeline = query.split("}", 1)
        pairs = re.findall(r'(\w+)=("(?:\\.|[^"\\])*")', selector)
        wanted = {key: json.loads(value) for key, value in pairs}
        filename_match = re.search(r'filename=("(?:\\.|[^"\\])*")', pipeline)
        filename = json.loads(filename_match.group(1)) if filename_match else None
        token_match = re.search(r'\|=\s*("(?:\\.|[^"\\])*")', pipeline)
        token = json.loads(token_match.group(1)) if token_match else None
        records = [(dict(job="systemd-journal", role="guest", host="guest"), line) for line in self.guest.journal]
        for wire in self.guest.files():
            path = wire["path"]
            if wire["profile"] == "npm" and not path.endswith(".log"):
                continue
            if wire["log_kind"] == "task_index":
                continue
            labels = dict(job="lxc-file", delivery="live", cluster=KEY.cluster, node=KEY.node,
                          guest_id=KEY.lxc_id, host="guest", app="nginxproxymanager" if wire["profile"] == "npm" else "proxmox-backup",
                          log_kind=wire["log_kind"])
            for line in self.guest.path(path).read_text().split("\n")[:-1]:
                if self.wrong_task and wire["log_kind"] == "task":
                    line = "a different task line"
                records.append((labels, json.dumps(dict(filename=path, _entry=line))))
        result = []
        for labels, entry in records:
            if any(labels.get(key) != value for key, value in wanted.items()):
                continue
            extracted = dict(labels)
            if "| unpack" in pipeline:
                packed = json.loads(entry)
                extracted["filename"] = packed["filename"]
                entry = packed["_entry"]
            if filename is not None and extracted.get("filename") != filename:
                continue
            if token is not None and token not in entry:
                continue
            result.append(dict(stream=extracted, values=[[str(NOW), entry]]))
        return result

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


@pytest.fixture
def guest(tmp_path):
    root = tmp_path / "guest"
    root.mkdir()
    return Guest(root)


def setup(store, guest, name="/data/logs/proxy_access.log.1", *, acknowledge=True):
    guest.put(name, "old retained content\n", age=10 * DAY)
    wire = guest.wire(name)
    record = SourceIdentity(**wire)
    store.record_source(KEY, name, record, in_initial_manifest=True,
                        provenance={"complete": acknowledge, "complete_size": wire["size"]})
    digest = sha(guest.path(name).read_bytes())
    store.set_source_digest(KEY, name, digest)
    if acknowledge:
        store.mark_source_acknowledged(KEY, name)
    return {**wire, "source_id": name, "sha256": digest}


def run(
    guest, store, loki, covered=(), *,
    archive_profiles: frozenset[str] = LEGACY_ARCHIVE_PROFILES,
    dry_run=False, retention_hours=48, deadline=None, monotonic=None,
):
    settings = GlobalSettings(
        housekeeping_enabled=True,
        housekeeping_loki_url=loki.url,
        housekeeping_local_retention_hours=retention_hours,
    )
    content = ('loki.write "default" { endpoint { url = "' + loki.url + '/loki/api/v1/push" } }\n'
               'loki.source.journal "journal" { max_age = coalesce(sys.env("FLEET_JOURNAL_MAX_AGE"), "48h") }\n')
    base = DesiredAlloyConfig(content=content, sha256=sha(content.encode()))
    # Retention policy consumes the resolved selection, not renderer internals;
    # file-source rendering/content ordering is covered by test_alloy.py.
    effective = housekeeping.render_lxc_log_config(
        base, node=KEY.node, cluster=KEY.cluster, lxc_id=KEY.lxc_id,
        name="guest", sources=(), retention_hours=retention_hours,
    )
    if not guest.path("/etc/alloy/config.alloy").exists() and not dry_run:
        guest.put("/etc/alloy/config.alloy", effective.content)
    probe = housekeeping.probe_housekeeping(guest, KEY.lxc_id)
    budget = {} if monotonic is None else {"monotonic": monotonic}
    return retention.apply_guest_retention(
        guest, settings, store, KEY, probe, effective,
        archive_profiles=archive_profiles,
        covered_files=list(covered), dry_run=dry_run, sleep=lambda _: None, clock_ns=lambda: NOW,
        deadline=deadline, **budget,
    )


@pytest.fixture
def store(tmp_path):
    with CheckpointStore.open(tmp_path / "checkpoint.sqlite3") as value:
        value.begin_capture(KEY, "capture", [], [])
        value.finish_capture(KEY, "capture", state="complete")
        yield value


@pytest.mark.parametrize("line_ending", ["\n", "\r\n"])
@pytest.mark.parametrize("final_newlines", [0, 1, 3])
def test_native_cutover_preserves_three_writer_mechanisms_and_unrelated_policy(
    guest, store, line_ending, final_newlines,
):
    original = NATIVE.rstrip("\n").replace("\n", line_ending) + line_ending * final_newlines
    guest.put(native.NPM_LOGROTATE_ORIGINAL, original)
    with Loki(guest) as loki:
        result = run(guest, store, loki)
    assert not result.failed
    assert guest.path(native.NPM_LOGROTATE_BACKUP).read_bytes() == original.encode()
    remaining = guest.path(native.NPM_LOGROTATE_ORIGINAL).read_bytes()
    unrelated = original[:original.index("/data/logs/")] + line_ending * max(final_newlines - 1, 0)
    assert remaining == unrelated.encode()
    parsed = native.parse_logrotate(guest.path(native.NPM_LOGROTATE_MANAGED).read_text())
    assert parsed.ambiguous is None
    assert [block.header for block in parsed.npm_blocks] == [
        ("/data/logs/*_access.log", "/data/logs/*/access.log"),
        ("/data/logs/*_error.log", "/data/logs/*/error.log"), ("/data/logs/backend.log",)]
    access, error, backend = parsed.npm_blocks
    assert "copytruncate" not in "\n".join(access.body + error.body)
    assert "copytruncate" in "\n".join(backend.body)
    assert "{ kill -USR1" in "\n".join(access.body)
    assert all("rotate -1" in "\n".join(block.body) for block in parsed.npm_blocks)


@pytest.mark.parametrize("raw_policy", ["/data/logs/a.log /var/log/unrelated.log {\n rotate 4\n}\n",
    "/data/logs/a.log {\n postrotate\n echo bad\n", "/data/logs/../secret.log {\n daily\n}\n"])
def test_ambiguous_policy_cannot_authorize_deletion(guest, store, raw_policy):
    coverage = setup(store, guest)
    guest.put(native.NPM_LOGROTATE_ORIGINAL, raw_policy)
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage])
    assert result.failed
    assert guest.path(coverage["path"]).exists()
    assert not guest.pruned
    assert guest.path(native.NPM_LOGROTATE_ORIGINAL).read_text() == raw_policy


@pytest.mark.parametrize("fault", ["initial", "delivery", "outage", "permissions", "postprobe", "noop_write", "durable_coverage"])
def test_deletion_is_fail_closed_at_each_authorization_seam(guest, store, fault):
    coverage = setup(store, guest, acknowledge=fault != "initial")
    with Loki(guest) as loki:
        if fault == "delivery":
            loki.deliver = False
        elif fault == "outage":
            loki.ready = False
        elif fault == "permissions":
            guest.access = False
        elif fault == "postprobe":
            guest.probe_failure_after_write = True
        elif fault == "noop_write":
            guest.acknowledge_without_write = True
        elif fault == "durable_coverage":
            store.set_source_digest(KEY, coverage["source_id"], "f" * 64)
        result = run(guest, store, loki, [coverage])
    assert guest.path(coverage["path"]).read_text() == "old retained content\n"
    assert not guest.pruned
    if fault != "initial":
        assert result.failed


@pytest.mark.parametrize(
    ("profiles", "path", "archive_profiles"),
    [
        (("npm",), "/data/logs/proxy_access.log.1", frozenset()),
        (("npm",), "/data/logs/proxy_access.log.1", frozenset({"pbs"})),
        (("npm",), "/data/logs/proxy_access.log.1", frozenset({"grafana"})),
        (("pbs",), TASK, frozenset()),
        (("pbs",), TASK, frozenset({"npm"})),
    ],
)
def test_ineligible_legacy_profile_never_rotates_or_prunes(
    tmp_path: Path, store: CheckpointStore, profiles, path, archive_profiles,
):
    """A recognized legacy source outside the immutable selection stays read-only.

    Empty and wrong-profile restrictions must both preserve the acknowledged
    file; the probe repeatedly observes a full profile/filesystem, so only the
    caller's eligibility can explain the refusal.
    """
    root = tmp_path / "ineligible"
    root.mkdir()
    guest = Guest(root, profiles=profiles)
    coverage = setup(store, guest, path)
    pending_intent(store, coverage)
    before = guest.path(path).read_bytes()
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage], archive_profiles=archive_profiles)
    assert result.failed is False
    assert result.files_pruned == 0
    assert result.bytes_reclaimed == 0
    assert guest.pruned == []
    assert guest.path(path).read_bytes() == before
    assert not guest.path(retention.quarantine_path_for(path)).exists()
    # Journald policy/vacuum remains independently gated and operative.
    assert guest.path(native.JOURNALD_DROPIN).exists()
    profile = profiles[0]
    assert any(profile in warning and "paused" in warning for warning in result.warnings)
    verification = store.delivery_verification(KEY)
    assert verification is not None
    assert verification.journal_marker_ns is not None
    # A journal-only proof must not be reusable as a file-marker proof.
    assert verification.file_marker_ns is None
    if profile == "npm":
        assert not guest.path(native.NPM_LOGROTATE_BACKUP).exists()
        assert not guest.path(native.NPM_LOGROTATE_MANAGED).exists()
        assert guest.path(native.NPM_LOGROTATE_ORIGINAL).read_text() == NATIVE
        assert not any(
            path.startswith(retention.NPM_LOG_DIR + "/" + retention.NPM_MARKER_PREFIX)
            for path in guest.native_writes
        )


@pytest.mark.parametrize(
    ("profiles", "path", "archive_profiles"),
    [
        (("npm",), "/data/logs/proxy_access.log.1", frozenset()),
        (("pbs",), TASK, frozenset({"npm"})),
    ],
)
def test_ineligible_pending_quarantine_intent_is_preserved(
    tmp_path: Path, store: CheckpointStore, profiles, path, archive_profiles,
):
    """Crash-resume state survives an ineligible selection without resolution."""
    root = tmp_path / "ineligible-recovery"
    root.mkdir()
    guest = Guest(root, profiles=profiles)
    coverage = setup(store, guest, path)
    pending_intent(store, coverage)
    source_before = store.source(KEY, coverage["source_id"])
    manifest_before = store.initial_manifest_state(KEY)
    quarantine = retention.quarantine_path_for(path)
    guest.path(quarantine).parent.mkdir(parents=True, exist_ok=True)
    guest.path(path).rename(guest.path(quarantine))
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage], archive_profiles=archive_profiles)
    assert result.failed is False
    assert result.files_pruned == 0
    assert guest.pruned == []
    intent = store.prune_intent("pi-" + coverage["source_id"])
    assert intent.state == "pending"
    assert store.source(KEY, coverage["source_id"]) == source_before
    assert store.initial_manifest_state(KEY) == manifest_before
    assert guest.path(quarantine).exists()
    assert not guest.path(path).exists()
    assert any(path in warning and "paused" in warning for warning in result.warnings)


def test_new_application_fields_cannot_authorize_legacy_deletion(guest, store):
    """Only the fixed npm/pbs archive enum participates in delete authorization."""
    coverage = setup(store, guest)
    forged = {**coverage, "profile": "grafana", "log_kind": "application"}
    with Loki(guest) as loki:
        result = run(
            guest, store, loki, [forged],
            archive_profiles=frozenset({"npm", "grafana"}),
        )
    assert result.failed is False
    assert result.files_pruned == 0
    assert guest.pruned == []
    assert guest.path(coverage["path"]).read_text() == "old retained content\n"
    assert any("malformed" in warning for warning in result.warnings)


def test_closed_acked_file_deleted_but_current_and_recent_files_preserved(guest, store):
    coverage = setup(store, guest)
    guest.put("/data/logs/proxy_access.log", "live data\n", age=10 * DAY)
    guest.put("/data/logs/proxy_access.log.2", "recent data\n")
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage])
    assert not result.failed
    assert not guest.path(coverage["path"]).exists()
    assert guest.path("/data/logs/proxy_access.log").read_text() == "live data\n"
    assert guest.path("/data/logs/proxy_access.log.2").read_text() == "recent data\n"
    assert result.files_pruned == 1


def test_replacement_identity_is_not_deleted(guest, store):
    coverage = setup(store, guest)
    guest.path(coverage["path"]).rename(guest.path("/data/logs/other.log.1"))
    guest.put(coverage["path"], "replacement\n", age=10 * DAY)
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage])
    assert not result.failed
    assert result.files_pruned == 0
    assert guest.path(coverage["path"]).read_text() == "replacement\n"


def test_configuration_drift_is_reconciled_and_delivery_reverified(guest, store):
    with Loki(guest) as loki:
        assert not run(guest, store, loki).failed
        path = guest.path(native.NPM_LOGROTATE_MANAGED)
        path.write_text(path.read_text().replace("rotate -1", "rotate 4\n    maxage 2"))
        loki.deliver = False
        blocked = run(guest, store, loki)
        assert blocked.failed
        loki.deliver = True
        assert not run(guest, store, loki).failed
    assert "maxage" not in path.read_text()
    assert "rotate 4" not in path.read_text()
    verification = store.delivery_verification(KEY)
    assert verification.policy_hashes["npm_logrotate"] == sha(path.read_bytes())


def test_real_journal_allocation_not_command_stdout_drives_reclaimed_metric(guest, store):
    guest.journal_bytes = 8 * 1024 * 1024
    guest.vacuum_bytes = 3 * 1024 * 1024
    with Loki(guest) as loki:
        result = run(guest, store, loki)
    assert not result.failed
    assert result.bytes_reclaimed == 5 * 1024 * 1024


def test_prune_transport_crash_leaves_durable_intent_for_resume(guest, store):
    coverage = setup(store, guest)
    guest.prune_failure = True
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage])
        assert result.failed
        intent = store.open_prune_intents(KEY)[0]
        assert intent.source_id == coverage["source_id"]
        assert guest.path(coverage["path"]).exists()
        guest.prune_failure = False
        resumed = run(guest, store, loki)
    assert not resumed.failed
    assert resumed.files_pruned == 1
    assert not guest.path(coverage["path"]).exists()
    assert not store.open_prune_intents(KEY)


def test_unowned_recovery_is_blocked_without_inferred_archive_success(guest, store):
    coverage = setup(store, guest)
    store.record_prune_intent(PruneIntent(intent_id="lost-owner", key=KEY, path=coverage["path"],
        quarantine_path=retention.quarantine_path_for(coverage["path"]), device=coverage["device"],
        inode=coverage["inode"], size=coverage["size"], mtime_ns=coverage["mtime_ns"], digest=coverage["sha256"]))
    with Loki(guest) as loki:
        result = run(guest, store, loki)
    assert result.failed
    assert guest.path(coverage["path"]).exists()
    assert len(store.open_prune_intents(KEY)) == 1


def test_dry_run_leaves_files_and_checkpoint_unchanged(guest, store):
    coverage = setup(store, guest)
    before = {path: path.read_bytes() for path in guest.root.rglob("*") if path.is_file()}
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage], dry_run=True)
    assert result.findings
    assert before == {path: path.read_bytes() for path in guest.root.rglob("*") if path.is_file()}
    assert store.delivery_verification(KEY) is None
    assert not store.open_prune_intents(KEY)


@pytest.mark.parametrize("failure", [None, "missing", "old", "mismatch", "no_native_api"])
def test_pbs_requires_native_api_and_genuine_task_delivery_without_log_stdout(tmp_path, store, failure):
    root = tmp_path / "pbs"
    root.mkdir()
    guest = Guest(root, profiles=("pbs",))
    if failure != "missing":
        guest.put(TASK, "genuine private task content\n", age=10 * DAY if failure == "old" else DAY)
    if failure == "no_native_api":
        guest.pbs_path_recorded = guest.pbs_ua_recorded = False
    with Loki(guest) as loki:
        loki.wrong_task = failure == "mismatch"
        result = run(guest, store, loki)
    assert result.failed is (failure is not None)
    assert all("genuine private task content" not in value for value in guest.native_stdout)
    assert guest.path(TASK).exists() is (failure != "missing")
    if failure is not None:
        assert not guest.path(native.JOURNALD_DROPIN).exists()


def test_owned_policy_symlink_never_overwrites_unrelated_target(guest, store, tmp_path):
    target = tmp_path / "unrelated"
    target.write_text("preserve me")
    owned = guest.path(native.JOURNALD_DROPIN)
    owned.parent.mkdir(parents=True, exist_ok=True)
    owned.symlink_to(target)
    with Loki(guest) as loki:
        result = run(guest, store, loki)
    assert result.failed
    assert target.read_text() == "preserve me"
    assert owned.is_symlink()


@pytest.mark.parametrize("fault", ["outage", "policy", "permissions", "alloy_service", "alloy_config"])
def test_mid_prune_drift_preserves_remaining_archives_and_measured_progress(guest, store, fault):
    covered = [setup(store, guest, f"/data/logs/proxy{index}_access.log.1") for index in range(150)]
    with Loki(guest) as loki:
        def interrupt(current):
            if fault == "outage":
                loki.ready = False
            elif fault == "policy":
                current.put(native.JOURNALD_DROPIN, "[Journal]\nSystemMaxUse=1M\n")
            elif fault == "alloy_service":
                current.alloy_active = False
            elif fault == "alloy_config":
                current.put("/etc/alloy/config.alloy", "unverified external configuration")
            else:
                current.access = False
        guest.after_prune = interrupt
        result = run(guest, store, loki, covered)
    assert result.failed
    deleted = {item["path"] for item in covered if not guest.path(item["path"]).exists()}
    assert deleted == set(guest.pruned[0])
    assert result.files_pruned == len(deleted)
    for item in covered:
        if item["path"] not in deleted:
            assert guest.path(item["path"]).read_text() == "old retained content\n"


def pending_intent(store, coverage, intent_id=None):
    """Persist the exact recovery intent a crashed run would have left behind."""
    intent = PruneIntent(
        intent_id=intent_id or ("pi-" + coverage["source_id"]),
        key=KEY,
        path=coverage["path"],
        quarantine_path=retention.quarantine_path_for(coverage["path"]),
        device=coverage["device"],
        inode=coverage["inode"],
        size=coverage["size"],
        mtime_ns=coverage["mtime_ns"],
        source_id=coverage["source_id"],
        digest=coverage["sha256"],
    )
    store.record_prune_intent(intent)
    return intent


def warnings_for(result, path):
    """Warnings that name a path at all, without pinning their wording."""
    return [warning for warning in result.warnings if path in warning]


def test_batched_crash_recovery_prunes_without_stale_missing_findings(guest, store):
    covered = [setup(store, guest, f"/data/logs/proxy{index}_access.log.1") for index in range(130)]
    for item in covered[:128]:
        pending_intent(store, item)
    # A file removed outside housekeeping has no owned identity: it must stay a
    # conservative finding, unlike the identities this run itself deletes.
    removed_externally = covered[129]
    guest.path(removed_externally["path"]).unlink()
    with Loki(guest) as loki:
        result = run(guest, store, loki, covered)
    assert not result.failed
    assert result.files_pruned == 129
    assert not store.open_prune_intents(KEY)
    for item in covered[:128]:
        assert warnings_for(result, item["path"]) == []
    # The unowned removal is still reported as a negative (absence) finding.
    assert any("absent" in warning for warning in warnings_for(result, removed_externally["path"]))
    assert all(not guest.path(item["path"]).exists() for item in covered)


def test_crash_resume_boundary_keeps_gates_and_completes_remaining_batches(guest, store):
    covered = [setup(store, guest, f"/data/logs/proxy{index}_access.log.1") for index in range(300)]
    with Loki(guest) as loki:
        guest.prune_fail_at = 2  # the second bounded helper batch fails at the transport boundary
        first = run(guest, store, loki, covered)
        assert first.failed
        deleted = {item["path"] for item in covered if not guest.path(item["path"]).exists()}
        assert len(deleted) == 128
        assert first.files_pruned == 128
        # Unconfirmed intents are retained for the next run, not inferred done.
        assert len(store.open_prune_intents(KEY)) == 128
        assert {intent.path for intent in store.open_prune_intents(KEY)} == {
            item["path"] for item in covered[128:256]
        }
        guest.prune_fail_at = None
        second = run(guest, store, loki, covered)
    assert not second.failed
    assert second.files_pruned == 172
    assert not store.open_prune_intents(KEY)
    assert all(not guest.path(item["path"]).exists() for item in covered)
    assert all(not warnings_for(second, item["path"]) for item in covered)


class FakeMonotonic:
    """Absolute seconds advanced only by explicit observed progress."""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def test_time_budget_stops_after_one_prune_batch_and_next_run_finishes(guest, store):
    """Expiry is a deferral: one batch is fully resolved, later files untouched."""
    covered = [setup(store, guest, f"/data/logs/proxy{index}_access.log.1") for index in range(300)]
    clock = FakeMonotonic()

    def spend_after_batch(current):
        clock.advance(10.0)

    guest.after_prune = spend_after_batch
    with Loki(guest) as loki:
        first = run(guest, store, loki, covered, deadline=5.0, monotonic=clock)
        assert first.deferred
        assert not first.failed
        assert first.files_pruned == 128
        resolved = [intent for intent in store.prune_intents(KEY) if intent.state == "done"]
        assert len(resolved) == 128
        assert first.bytes_reclaimed == sum(intent.reclaimed_bytes or 0 for intent in resolved)
        assert len(guest.pruned) == 1
        assert set(guest.pruned[0]) == {item["path"] for item in covered[:128]}
        # The sent batch is fully resolved and no intent was created for the
        # batch that never started, so nothing is left abandoned in-flight.
        assert not store.open_prune_intents(KEY)
        for item in covered[:128]:
            assert not guest.path(item["path"]).exists()
        for item in covered[128:]:
            assert guest.path(item["path"]).read_text() == "old retained content\n"
        assert any("deferred" in warning for warning in first.warnings)

        # The next ordinary pass starts from the retained filesystem state.
        second = run(guest, store, loki, covered)
    assert not second.deferred
    assert not second.failed
    assert second.files_pruned == 172
    assert not store.open_prune_intents(KEY)
    assert all(not guest.path(item["path"]).exists() for item in covered)
    assert all(not warnings_for(second, item["path"]) for item in covered)


def test_time_budget_after_vacuum_keeps_measured_reclamation(
    guest, store, monkeypatch,
):
    """Expiry right after a sent vacuum still measures its reclamation."""
    guest.journal_bytes = 8 * 1024 * 1024
    guest.vacuum_bytes = 3 * 1024 * 1024
    covered = [setup(store, guest)]
    clock = FakeMonotonic()
    actual_apply = guest.housekeeping_apply

    def apply_and_spend(lxc_id, *, command):
        result = actual_apply(lxc_id, command=command)
        if "vacuum" in command:
            # The send consumed the slice: the measurement that follows must
            # still run before the run is allowed to defer.
            clock.advance(10.0)
        return result

    monkeypatch.setattr(guest, "housekeeping_apply", apply_and_spend)
    with Loki(guest) as loki:
        result = run(guest, store, loki, covered, deadline=5.0, monotonic=clock)
    assert result.deferred
    assert not result.failed
    assert result.changed
    assert result.bytes_reclaimed == 5 * 1024 * 1024
    # The measured run stopped before any recovery/prune batch or intent.
    assert guest.pruned == []
    assert not store.open_prune_intents(KEY)
    assert guest.path(covered[0]["path"]).exists()


@pytest.mark.parametrize("prior_rotation", [False, True])
@pytest.mark.parametrize("reopen_moves_writer", [False, True])
def test_rotation_requires_observed_writer_reopen(
    tmp_path: Path, store: CheckpointStore, prior_rotation: bool, reopen_moves_writer: bool,
) -> None:
    """A successful signal is insufficient unless writes leave the rotated inode."""
    current = "/data/logs/proxy_access.log"
    rotated = "/data/logs/proxy_access.log-20261009T000000"

    class WriterGuest(Guest):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.put(current, "" if prior_rotation else "before rotation\n")
            if prior_rotation:
                self.put(rotated, "before rotation\n")
            self.writer = self.path(rotated if prior_rotation else current).open("ab")

        def wire(self, name: str) -> Dict[str, Any]:
            value = super().wire(name)
            held = os.fstat(self.writer.fileno())
            value["is_active"] = (value["device"], value["inode"]) == (held.st_dev, held.st_ino)
            return value

        def housekeeping_apply(self, lxc_id: str, *, command: str) -> PrimitiveResult:
            parts = shlex.split(command)
            if parts[0] == "logrotate" and not self.path(rotated).exists():
                self.path(current).rename(self.path(rotated))
                self.put(current, "")
                return PrimitiveResult(rc=0)
            if parts[:2] == ["systemctl", "kill"] and parts[-1] == "openresty.service":
                if reopen_moves_writer:
                    self.writer.close()
                    self.writer = self.path(current).open("ab")
                return PrimitiveResult(rc=0)
            return super().housekeeping_apply(lxc_id, command=command)

    root = tmp_path / "writer-guest"
    root.mkdir()
    guest = WriterGuest(root)
    try:
        with Loki(guest) as loki:
            result = run(guest, store, loki)
        guest.writer.write(b"after maintenance\n")
        guest.writer.flush()
        assert not guest.pruned
        if reopen_moves_writer:
            assert not result.failed
            assert guest.path(current).read_bytes() == b"after maintenance\n"
            assert guest.path(rotated).read_bytes() == b"before rotation\n"
        else:
            assert result.failed
            assert guest.path(current).read_bytes() == b""
            assert guest.path(rotated).read_bytes() == b"before rotation\nafter maintenance\n"
    finally:
        guest.writer.close()


def test_rotation_drift_after_initial_probe_preserves_writer_tail(
    tmp_path: Path, store: CheckpointStore,
) -> None:
    current = "/data/logs/proxy_access.log"
    rotated = "/data/logs/proxy_access.log-20261009T000000"

    class DriftingGuest(Guest):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.put(current, "before rotation\n")
            self.writer = self.path(current).open("ab")

        def wire(self, name: str) -> Dict[str, Any]:
            value = super().wire(name)
            held = os.fstat(self.writer.fileno())
            value["is_active"] = (value["device"], value["inode"]) == (held.st_dev, held.st_ino)
            return value

        def housekeeping_apply(self, lxc_id: str, *, command: str) -> PrimitiveResult:
            parts = shlex.split(command)
            if (
                parts[:2] == ["python3", "-c"] and parts[2] == native._WRITE_PROGRAM
                and parts[3] == native.NPM_LOGROTATE_MANAGED
            ):
                self.path(current).rename(self.path(rotated))
                self.put(current, "")
            if parts[:2] == ["systemctl", "kill"]:
                return PrimitiveResult(rc=0)  # acknowledged, but the fd did not move
            if parts[0] == "logrotate":
                self.path(rotated).unlink()  # native compression removes its input
                return PrimitiveResult(rc=0)
            return super().housekeeping_apply(lxc_id, command=command)

    root = tmp_path / "drifting-writer"
    root.mkdir()
    guest = DriftingGuest(root)
    try:
        with Loki(guest) as loki:
            result = run(guest, store, loki)
        guest.writer.write(b"tail after drift\n")
        guest.writer.flush()
        assert result.failed
        assert guest.path(rotated).read_bytes() == b"before rotation\ntail after drift\n"
        assert guest.path(current).read_bytes() == b""
    finally:
        guest.writer.close()


# --------------------------------------------------------------------------- #
# Recovery wire outcomes: absent / blocked / pending / legacy revalidation
# --------------------------------------------------------------------------- #






def test_both_paths_absent_resolves_intent_without_inferring_deletion(guest, store):
    coverage = setup(store, guest)
    pending_intent(store, coverage)
    guest.path(coverage["path"]).unlink()  # crash after unlink, before the response
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage])
        follow = run(guest, store, loki, [coverage])
    assert not result.failed
    assert result.files_pruned == 0
    assert result.bytes_reclaimed == 0
    intent = store.prune_intent("pi-" + coverage["source_id"])
    assert intent.state == "absent"
    assert intent.reclaimed_bytes == 0
    # The follow-up observation finds nothing new and never re-warns or deletes.
    assert not follow.failed
    assert follow.files_pruned == 0
    assert warnings_for(follow, coverage["path"]) == []


def test_blocked_recovery_outcome_keeps_intent_pending(guest, store, monkeypatch):
    coverage = setup(store, guest)
    pending_intent(store, coverage)
    def unavailable(proc_root):
        raise io.HelperError("uninspectable writer state")

    monkeypatch.setattr(io, "_scan_proc", unavailable)
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage])
    assert result.failed
    assert result.files_pruned == 0
    assert store.prune_intent("pi-" + coverage["source_id"]).state == "pending"
    assert guest.path(coverage["path"]).exists()


def test_partially_reported_outcomes_preserve_confirmed_progress(guest, store, monkeypatch):
    covered = [setup(store, guest, f"/data/logs/proxy{index}_access.log.1") for index in range(3)]
    for item in covered:
        pending_intent(store, item)

    real_scan = io._scan_proc
    first_path = covered[0]["path"]

    def scan_after_deletion(proc_root):
        if (
            not guest.path(first_path).exists()
            and not guest.path(retention.quarantine_path_for(first_path)).exists()
        ):
            raise io.HelperError("writer state became unavailable after a completed deletion")
        return real_scan(proc_root)

    monkeypatch.setattr(io, "_scan_proc", scan_after_deletion)
    with Loki(guest) as loki:
        result = run(guest, store, loki, covered)
    assert result.failed
    assert result.files_pruned == 1
    resolved = {intent.path: intent for intent in store.prune_intents(KEY)}
    assert resolved[first_path].state == "done"
    assert not guest.path(first_path).exists()
    for item in covered[1:]:
        assert resolved[item["path"]].state == "pending"
        assert guest.path(item["path"]).read_text() == "old retained content\n"


def test_legacy_missing_conflict_is_reobserved_without_resetting_other_conflicts(guest, store):
    legacy = setup(store, guest, "/data/logs/legacy_access.log.1")
    other = setup(store, guest, "/data/logs/other_access.log.1")
    pending_intent(store, legacy, intent_id="legacy")
    store.resolve_prune_intent("legacy", "conflict", reclaimed_bytes=0, detail="file is missing")
    pending_intent(store, other, intent_id="other")
    store.resolve_prune_intent("other", "conflict", reclaimed_bytes=0, detail="digest changed")
    guest.path(legacy["path"]).unlink()
    guest.path(other["path"]).unlink()
    with Loki(guest) as loki:
        result = run(guest, store, loki, [legacy, other])
    assert not result.failed
    assert result.files_pruned == 0
    assert store.prune_intent("legacy").state == "absent"
    unchanged = store.prune_intent("other")
    assert unchanged.state == "conflict"
    assert unchanged.detail == "digest changed"


@pytest.mark.parametrize("mismatch", ["inode", "sha256"])
def test_owned_deletion_only_silences_the_exact_identity(guest, store, mismatch):
    coverage = setup(store, guest)
    intent = pending_intent(store, coverage)
    store.resolve_prune_intent(intent.intent_id, "done", reclaimed_bytes=0, detail="deleted by us")
    guest.path(coverage["path"]).unlink()
    changed = {**coverage, mismatch: coverage["inode"] + 1 if mismatch == "inode" else "a" * 64}
    with Loki(guest) as loki:
        result = run(guest, store, loki, [changed])
    assert result.files_pruned == 0
    # Neither a re-used pathname nor a different digest may inherit the silence.
    assert warnings_for(result, coverage["path"])


def test_missing_covered_row_without_intent_still_warns(guest, store):
    coverage = setup(store, guest)
    guest.path(coverage["path"]).unlink()
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage])
    assert not result.failed
    assert result.files_pruned == 0
    assert warnings_for(result, coverage["path"])


def test_recovery_parse_never_turns_conflict_into_absent(guest, store):
    coverage = setup(store, guest)
    pending_intent(store, coverage)
    guest.put(coverage["path"], "a distinctly longer replacement identity\n", age=10 * DAY)
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage])
    assert not result.failed
    assert result.files_pruned == 0
    assert guest.path(coverage["path"]).read_text() == "a distinctly longer replacement identity\n"
    intent = store.prune_intent("pi-" + coverage["source_id"])
    assert intent.state == "conflict"


def test_absent_for_non_recovery_spec_is_not_trusted(guest, store, monkeypatch):
    coverage = setup(store, guest)

    def unexpected_absence(lxc_id, *, files):
        # External loss races the fresh prune.  Corrupt only the actual helper's
        # disposition, retaining its full request identity for consumer checks.
        guest.path(coverage["path"]).unlink()
        facts = io.prune({"files": files}, sysroot=str(guest.root))
        facts["files"][0]["state"] = "absent"
        return PrimitiveResult(rc=0, facts=facts)

    monkeypatch.setattr(guest, "housekeeping_prune", unexpected_absence)
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage])
    assert result.failed
    assert result.files_pruned == 0
    assert result.bytes_reclaimed == 0
    # Only independently authorized recovery may resolve an absent intent.
    assert len(store.open_prune_intents(KEY)) == 1




def test_interrupted_quarantine_completes_as_done_not_absent(guest, store):
    coverage = setup(store, guest)
    pending_intent(store, coverage)
    quarantine = retention.quarantine_path_for(coverage["path"])
    guest.path(quarantine).parent.mkdir(parents=True, exist_ok=True)
    guest.path(coverage["path"]).rename(guest.path(quarantine))
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage])
    assert not result.failed
    assert result.files_pruned == 1
    assert store.prune_intent("pi-" + coverage["source_id"]).state == "done"
    assert not guest.path(quarantine).exists()


def test_recovery_defers_intent_not_yet_due_under_longer_retention(guest, store):
    coverage = setup(store, guest)  # ten days old
    pending_intent(store, coverage)
    quarantine = retention.quarantine_path_for(coverage["path"])
    guest.path(quarantine).parent.mkdir(parents=True, exist_ok=True)
    guest.path(coverage["path"]).rename(guest.path(quarantine))
    guest.put(io.POLICY_FILES["alloy_env"], housekeeping.journal_env_content(30 * 24))
    with Loki(guest) as loki:
        result = run(guest, store, loki, [coverage], retention_hours=30 * 24)
    assert not result.failed
    assert result.files_pruned == 0
    # Current retention no longer authorizes the interrupted deletion.
    assert guest.pruned == []
    assert store.prune_intent("pi-" + coverage["source_id"]).state == "pending"
    assert guest.path(quarantine).exists()
    assert warnings_for(result, coverage["path"])

@pytest.mark.parametrize("reordered", [False, True])
def test_same_path_recovery_resolves_each_generation_from_its_own_outcome(
    guest, store, monkeypatch, reordered,
):
    old = setup(store, guest)
    old_id = "older-generation"
    wire = {key: old[key] for key in (
        "path", "device", "inode", "size", "mtime_ns", "allocated_bytes",
        "compression", "profile", "log_kind", "is_active",
    )}
    store.record_source(
        KEY, old_id, SourceIdentity(**wire),
        provenance={"complete": True, "complete_size": old["size"]},
    )
    store.set_source_digest(KEY, old_id, old["sha256"])
    store.mark_source_acknowledged(KEY, old_id)
    older = pending_intent(store, {**old, "source_id": old_id})
    store.resolve_prune_intent(older.intent_id, "conflict", detail="file is missing")
    retained = guest.path("/data/logs/retained-old.log.1")
    guest.path(old["path"]).rename(retained)
    current = setup(store, guest)
    newer = pending_intent(store, current)
    assert old["inode"] != current["inode"]
    actual_prune = guest.housekeeping_prune
    if reordered:
        def reorder_outcomes(lxc_id, *, files):
            result = actual_prune(lxc_id, files=files)
            result.facts["files"].reverse()
            return result

        monkeypatch.setattr(guest, "housekeeping_prune", reorder_outcomes)
    with Loki(guest) as loki:
        result = run(guest, store, loki, [current])
        if reordered:
            assert result.failed
            assert result.files_pruned == 0
            assert store.prune_intent(newer.intent_id).state == "pending"
            assert store.prune_intent(older.intent_id).state == "conflict"
            monkeypatch.setattr(guest, "housekeeping_prune", actual_prune)
            resumed = run(guest, store, loki, [current])
            assert not resumed.failed
            assert resumed.files_pruned == 0
            assert store.prune_intent(newer.intent_id).state == "absent"
        else:
            assert not result.failed
            assert result.files_pruned == 1
            assert store.prune_intent(newer.intent_id).state == "done"
        assert store.prune_intent(older.intent_id).state == "absent"
        assert store.prune_intent(older.intent_id).reclaimed_bytes == 0
    assert not guest.path(current["path"]).exists()
    assert retained.read_bytes() == b"old retained content\n"



def test_directory_sync_failure_resumes_as_observed_absence(guest, store, monkeypatch):
    covered = [setup(store, guest, f"/data/logs/proxy{index}_access.log.1") for index in range(3)]
    for item in covered:
        pending_intent(store, item)
    uncertain = covered[1]["path"]
    actual_sync = io.os.fsync

    def fail_after_unlink(fd):
        if (
            not guest.path(uncertain).exists()
            and not guest.path(retention.quarantine_path_for(uncertain)).exists()
        ):
            raise OSError("directory durability unavailable")
        return actual_sync(fd)

    monkeypatch.setattr(io.os, "fsync", fail_after_unlink)
    with Loki(guest) as loki:
        first = run(guest, store, loki, covered)
        assert first.failed
        assert first.files_pruned == 1
        assert store.prune_intent("pi-" + covered[0]["source_id"]).state == "done"
        assert store.prune_intent("pi-" + covered[1]["source_id"]).state == "pending"
        assert not guest.path(uncertain).exists()
        assert guest.path(covered[2]["path"]).exists()
        monkeypatch.setattr(io.os, "fsync", actual_sync)
        resumed = run(guest, store, loki, covered)
    assert not resumed.failed
    assert resumed.files_pruned == 1
    assert store.prune_intent("pi-" + covered[1]["source_id"]).state == "absent"
    assert store.prune_intent("pi-" + covered[1]["source_id"]).reclaimed_bytes == 0
    assert not store.open_prune_intents(KEY)
    assert all(not guest.path(item["path"]).exists() for item in covered)
