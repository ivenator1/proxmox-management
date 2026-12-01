"""Real-filesystem + real-HTTP regressions for the acknowledged log importer.

Every test drives ``proxmox_fleet.housekeeping_import`` end to end against:

* the real :mod:`proxmox_fleet.housekeeping_stream` readers,
* the real :mod:`proxmox_fleet.housekeeping_io` capture/snapshot helper on a
  temporary sysroot and spool,
* a real :class:`CheckpointStore` SQLite database, and
* a local HTTP server that records the exact pushed bodies.
"""
from __future__ import annotations

import gzip
import hashlib
import http.server
import json
import os
import re
import sqlite3
import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import zstandard

from proxmox_fleet import housekeeping_import as hi
from proxmox_fleet import housekeeping_io as hio
from proxmox_fleet import housekeeping_sources as sources
from proxmox_fleet.housekeeping_checkpoint import (
    CheckpointStore,
    GuestKey,
    ProgressDelta,
    PruneIntent,
    SourceIdentity,
)
from proxmox_fleet.models.settings import GlobalSettings
from proxmox_fleet.runner import PrimitiveResult

KEY = GuestKey("cluster-a", "node-1", "120")


# --------------------------------------------------------------------------- #
# HTTP capture server
# --------------------------------------------------------------------------- #


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        server = self.server
        server.requests.append((self.path, body, dict(self.headers)))
        if server.script:
            status, retry_after = server.script.pop(0)
        else:
            status, retry_after = server.default, None
        hook = server.on_request
        if hook is not None:
            # Runs before the response is written, so the client observes the
            # effect (e.g. an advanced fake clock) as soon as the push returns.
            hook()
        self.send_response(status)
        if retry_after is not None:
            self.send_header("Retry-After", str(retry_after))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        pass


class FakeMonotonic:
    """Fake monotonic clock the HTTP server advances between push attempts."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class LokiServer:
    def __init__(
        self,
        script: Optional[List[Tuple[int, Optional[int]]]] = None,
        default: int = 204,
        on_request: Optional[Any] = None,
    ) -> None:
        self.requests: List[Tuple[str, bytes, Dict[str, str]]] = []
        self.script = list(script or [])
        self.default = default
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.requests = self.requests
        self.httpd.script = self.script
        self.httpd.default = self.default
        self.httpd.on_request = on_request
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def bodies(self) -> List[bytes]:
        return [body for _path, body, _headers in self.requests]

    def __enter__(self) -> "LokiServer":
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


# --------------------------------------------------------------------------- #
# Guest tree / executor / settings
# --------------------------------------------------------------------------- #


def _write(root: Path, path: str, data: bytes, mode: int = 0o644) -> Path:
    target = root / path.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    target.chmod(mode)
    return target


def _wire(
    root: Path,
    path: str,
    *,
    compression: str = "plain",
    profile: str = "npm",
    log_kind: str = "application",
    is_active: bool = False,
) -> Dict[str, Any]:
    st = os.stat(root / path.lstrip("/"))
    return {
        "path": path,
        "device": int(st.st_dev),
        "inode": int(st.st_ino),
        "size": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
        "allocated_bytes": int(st.st_blocks) * 512,
        "compression": compression,
        "profile": profile,
        "log_kind": log_kind,
        "is_active": is_active,
    }


def _ok(facts: Dict[str, Any]) -> PrimitiveResult:
    return PrimitiveResult(rc=0, changed=True, failed=False, facts=facts)


def _failed(message: str) -> PrimitiveResult:
    return PrimitiveResult(rc=1, changed=False, failed=True, stderr=message, facts={})


class FakeExecutor:
    """Node transport backed by the real housekeeping_io helper on temp paths."""

    def __init__(self, root: Path, spool: Path) -> None:
        self.root = str(root)
        self.spool = str(spool)
        self.capture_calls = 0
        self.snapshot_calls = 0
        self.release_calls = 0
        self.fail_capture = False
        self.capture_hook = None
        self.after_capture = None

    def housekeeping_capture(self, lxc_id: str, *, files, capture_id: str) -> PrimitiveResult:
        self.capture_calls += 1
        if self.capture_hook is not None:
            self.capture_hook()
        if self.fail_capture:
            return _failed("capture refused")
        try:
            facts = hio.capture(
                {"capture_id": capture_id, "files": files},
                sysroot=self.root,
                spool_root=self.spool,
            )
        except hio.HelperError as exc:
            return _failed(str(exc))
        if self.after_capture is not None:
            self.after_capture()
        return _ok(facts)

    def housekeeping_snapshot(self, lxc_id: str, *, files, destination: str) -> PrimitiveResult:
        self.snapshot_calls += 1
        try:
            facts = hio.snapshot(
                {"files": files}, destination=destination, sysroot=self.root, spool_root=self.spool
            )
        except hio.HelperError as exc:
            return _failed(str(exc))
        return _ok(facts)

    def run_shell(self, command: str, **opts: Any) -> PrimitiveResult:
        self.release_calls += 1
        proc = subprocess.run(command, shell=True, capture_output=True, text=True)
        return PrimitiveResult(
            rc=proc.returncode,
            changed=proc.returncode == 0,
            failed=proc.returncode != 0,
            stdout=proc.stdout,
            stderr=proc.stderr,
            facts={},
        )


def _settings(url: str, *, budget_mb: int = 1024) -> GlobalSettings:
    return GlobalSettings(
        housekeeping_enabled=True,
        housekeeping_loki_url=url,
        housekeeping_backfill_budget_mb=budget_mb,
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    guest = tmp_path / "guest"
    (guest / "data" / "logs").mkdir(parents=True)
    spool = tmp_path / "spool"
    monkeypatch.setattr(hi, "SPOOL_ROOT", str(spool))
    executor = FakeExecutor(guest, spool)
    checkpoint_dir = tmp_path / "checkpoint"
    checkpoint_dir.mkdir()
    store = CheckpointStore.open(str(checkpoint_dir / "housekeeping.sqlite3"))
    yield guest, spool, executor, store
    store.close()


# --------------------------------------------------------------------------- #
# Entry reconstruction helper
# --------------------------------------------------------------------------- #


def _iter_entries(server: LokiServer):
    for _path, body, _headers in server.requests:
        data = json.loads(body.decode("utf-8"))
        for stream in data["streams"]:
            for _ts, line in stream["values"]:
                yield json.loads(line)


def _reconstruct(entries) -> bytes:
    out = bytearray()
    for entry in entries:
        if "raw_base64" in entry:
            import base64

            payload = base64.b64decode(entry["raw_base64"])
        else:
            payload = entry["_entry"].encode("utf-8")
        out += payload
        if entry.get("fragment_final") and entry.get("terminated"):
            out += b"\n"
    return bytes(out)


def _stream_records(server: LokiServer):
    """Yield ``(stream_labels, entry)`` for every value in every pushed body."""
    for _path, body, _headers in server.requests:
        data = json.loads(body.decode("utf-8"))
        for stream in data["streams"]:
            for _ts, line in stream["values"]:
                yield stream["stream"], json.loads(line)


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #


def test_plain_and_gzip_import_then_no_replay(env, tmp_path):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\nbeta\n")
    _write(guest, "/data/logs/access.log.2.gz", gzip.compress(b"gamma\ndelta\n"))
    wires = [
        _wire(guest, "/data/logs/access.log.1"),
        _wire(guest, "/data/logs/access.log.2.gz", compression="gzip"),
    ]
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=wires, sleep=lambda _s: None,
        )
    assert result.failed is False
    assert result.pending is False
    assert server.requests and all(path.endswith(hi.LOKI_PUSH_PATH) for path, _b, _h in server.requests)
    first_push_count = len(server.requests)
    entries = list(_iter_entries(server))
    assert {entry["filename"] for entry in entries} == {"/data/logs/access.log.1", "/data/logs/access.log.2.gz"}
    assert all(entry["source_id"] for entry in entries)
    # Both closed files are covered (raw digest + identity verified, not active).
    covered_paths = {entry["path"] for entry in result.covered_files}
    assert covered_paths == {"/data/logs/access.log.1", "/data/logs/access.log.2.gz"}
    assert all(re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) for entry in result.covered_files)

    with LokiServer() as second:
        again = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY,
            name="npm-ct", files=wires, sleep=lambda _s: None,
        )
    assert again.failed is False
    assert second.requests == []  # nothing new to import
    assert first_push_count > 0


def test_capture_failure_blocks_before_any_push(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\n")
    executor.fail_capture = True
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
            sleep=lambda _s: None,
        )
    assert result.failed is True
    assert server.requests == []
    # The frozen intent is retained so a later run resumes the same capture.
    intent = store.capture_intent(KEY)
    assert intent is not None and intent.state == "pending"


def test_capture_intent_committed_before_capture(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\n")
    seen: List[bool] = []

    def hook() -> None:
        intent = store.capture_intent(KEY)
        seen.append(intent is not None and intent.state == "pending")

    executor.capture_hook = hook
    with LokiServer() as server:
        hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
            sleep=lambda _s: None,
        )
    assert seen == [True]


def test_503_then_204_resumes_exact_body_before_new_work_and_gates_coverage(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\nbeta\ngamma\n")
    wire = _wire(guest, "/data/logs/access.log.1")
    with LokiServer(script=[(503, None), (503, None), (503, None)]) as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    assert first.pending is True
    assert first.failed is True
    assert first.covered_files == []
    assert len(server.requests) == 3  # 3 attempts, then pending
    pending = store.pending_batch(KEY)
    assert pending is not None
    saved_body = pending.body
    # Not acknowledged -> the manifest gate still reports work remaining.
    assert store.initial_manifest_state(KEY).acknowledged == 0
    # Fresh work sorts before the failed source, but durable pending bytes must
    # be replayed first rather than being displaced by newly discovered logs.
    _write(guest, "/data/logs/a-fresh.log.1", b"new rotation\n")
    fresh_wire = _wire(guest, "/data/logs/a-fresh.log.1")

    with LokiServer() as server2:
        second = hi.import_guest_logs(
            executor, _settings(server2.url), store, KEY,
            name="npm-ct", files=[fresh_wire, wire], sleep=lambda _s: None,
        )
    assert second.failed is False
    assert second.pending is False
    assert server2.requests and server2.requests[0][1] == saved_body  # exact body resumed
    entries = list(_iter_entries(server2))
    assert [entry["filename"] for entry in entries] == [
        "/data/logs/access.log.1",
        "/data/logs/access.log.1",
        "/data/logs/access.log.1",
        "/data/logs/a-fresh.log.1",
    ]
    assert _reconstruct(entries) == b"alpha\nbeta\ngamma\nnew rotation\n"
    assert store.pending_batch(KEY) is None
    assert store.initial_manifest_state(KEY).acknowledged == 1
    assert {entry["path"] for entry in second.covered_files} == {
        "/data/logs/access.log.1", "/data/logs/a-fresh.log.1",
    }


def test_immediate_4xx_blocks_without_disarding_bytes(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\n")
    wire = _wire(guest, "/data/logs/access.log.1")
    with LokiServer(script=[(400, None)], default=400) as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is True
    assert len(server.requests) == 1  # no retry on a non-retryable 4xx
    assert store.pending_batch(KEY) is not None  # bytes retained
    assert store.initial_manifest_state(KEY).acknowledged == 0


def test_budget_stops_pending_then_resumes(env):
    guest, _spool, executor, store = env
    payload = b"".join(f"line-{i:06d}-{'x' * 80}\n".encode() for i in range(20000))
    _write(guest, "/data/logs/access.log.1", payload)
    wire = _wire(guest, "/data/logs/access.log.1")
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url, budget_mb=1), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    assert result.pending is True
    assert result.failed is False
    assert result.bytes_archived <= 1024 * 1024
    source = None
    for record in store.sources(KEY):
        if record.path == "/data/logs/access.log.1":
            source = record
    assert source is not None and source.decoded_offset < len(payload)
    assert result.covered_files == []
    assert store.initial_manifest_state(KEY).remaining == 1
    assert source.acknowledged is False
    assert sum(len(body) for body in server.bodies) <= 1024 * 1024

    # A later run with a large budget finishes the file.
    with LokiServer() as server2:
        done = hi.import_guest_logs(
            executor, _settings(server2.url, budget_mb=1024), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    assert done.pending is False and done.failed is False
    final = next(record for record in store.sources(KEY) if record.path == "/data/logs/access.log.1")
    assert final.decoded_offset == len(payload)
    assert {entry["path"] for entry in done.covered_files} == {"/data/logs/access.log.1"}


def test_dry_run_is_read_only(env, tmp_path):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\n")
    wire = _wire(guest, "/data/logs/access.log.1")
    store.close()
    checkpoint_dir = tmp_path / "checkpoint"
    readonly = CheckpointStore.for_history_dir(str(checkpoint_dir), read_only=True)
    try:
        with LokiServer() as server:
            result = hi.import_guest_logs(
                executor, _settings(server.url), readonly, KEY,
                name="npm-ct", files=[wire], dry_run=True, sleep=lambda _s: None,
            )
        assert server.requests == []
        assert executor.capture_calls == 0
        assert executor.snapshot_calls == 0
        assert result.pending is True
        assert result.failed is False
        assert result.covered_files == []
        assert any("archive coverage" in warning for warning in result.warnings)
    finally:
        readonly.close()


def test_long_escaped_and_non_utf8_roundtrip(env):
    guest, _spool, executor, store = env
    long_line = b"L" + b"\x00\xff\xfe binary " + b"z" * 40000 + b"\n"
    payload = b"short\n" + long_line
    _write(guest, "/data/logs/access.log.1", payload)
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
            sleep=lambda _s: None,
        )
    assert result.failed is False
    entries = list(_iter_entries(server))
    assert _reconstruct(entries) == payload
    # The binary slice is carried base64 rather than silently replaced.
    assert any("raw_base64" in entry for entry in entries)
    assert all(len(json.dumps(entry)) <= 128 * 1024 for entry in entries)


def test_concatenated_gzip_frames_each_marker(env):
    guest, _spool, executor, store = env
    frame_a = gzip.compress(b"marker-A\n")
    frame_b = gzip.compress(b"marker-B\n")
    _write(guest, "/data/logs/access.log.2.gz", frame_a + frame_b)
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.2.gz", compression="gzip")],
            sleep=lambda _s: None,
        )
    assert result.failed is False
    text = _reconstruct(list(_iter_entries(server)))
    assert text == b"marker-A\nmarker-B\n"


def test_zstd_archive_imports(env):
    guest, _spool, executor, store = env
    payload = b"zstd-one\nzstd-two\n"
    _write(guest, "/var/log/proxmox-backup/api/access.log.1.zst", zstandard.ZstdCompressor().compress(payload))
    _write(guest, "/var/log/proxmox-backup/tasks/.keep", b"")
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="pbs-ct",
            files=[_wire(guest, "/var/log/proxmox-backup/api/access.log.1.zst", compression="zstd", profile="pbs", log_kind="api")],
            sleep=lambda _s: None,
        )
    assert result.failed is False
    assert _reconstruct(list(_iter_entries(server))) == payload


def test_numeric_rename_reuses_coverage_without_replay(env):
    guest, _spool, executor, store = env
    source = _write(guest, "/data/logs/access.log.1", b"alpha\nbeta\n")
    with LokiServer() as server:
        hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
            sleep=lambda _s: None,
        )
    pushes_after_first = len(server.requests)
    # Native numeric rotation: access.log.1 -> access.log.2 (same inode).
    os.replace(source, guest / "data" / "logs" / "access.log.2")
    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.2")],
            sleep=lambda _s: None,
        )
    assert second.requests == []  # already acknowledged, not replayed
    assert pushes_after_first > 0
    assert {entry["path"] for entry in result.covered_files} == {"/data/logs/access.log.2"}


@pytest.mark.parametrize("head", [b"acknowledged head\n", b""])
def test_recreated_live_path_preserves_rotated_prefix_and_repeat_is_idle(env, head, monkeypatch):
    guest, _spool, executor, store = env
    current = "/data/logs/access.log"
    rotated = "/data/logs/access.log-20261009T211137"
    tail = b"new closed tail\n"
    original = _write(guest, current, head)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, current, is_active=True)],
        )
        assert not first.failed
        source_id = store.sources(KEY)[0].source_id
        with original.open("ab") as handle:
            handle.write(tail)
        original.rename(guest / rotated.lstrip("/"))
        _write(guest, current, b"fresh live stream\n")
        wires = [
            _wire(guest, current, is_active=True),
            _wire(guest, rotated),
        ]
        class SimulatedCrash(BaseException):
            pass

        def crash_before_prefix_verification(*args, **kwargs):
            raise SimulatedCrash()

        with monkeypatch.context() as patch:
            patch.setattr(hi, "_prepare_live_input", crash_before_prefix_verification)
            with pytest.raises(SimulatedCrash):
                hi.import_guest_logs(
                    executor, _settings(server.url), store, KEY, name="npm-ct", files=wires,
                )
        checkpoint = store.path
        store.close()
        with CheckpointStore.open(checkpoint) as resumed:
            server.requests.clear()
            closed = hi.import_guest_logs(
                executor, _settings(server.url), resumed, KEY, name="npm-ct", files=wires,
            )
            assert not closed.failed
            assert _reconstruct(_iter_entries(server)) == tail
            assert [entry["filename"] for entry in _iter_entries(server)] == [current]
            assert closed.covered_files[0]["source_id"] == source_id
            assert closed.covered_files[0]["sha256"] == hashlib.sha256(head + tail).hexdigest()
            server.requests.clear()
            repeated = hi.import_guest_logs(
                executor, _settings(server.url), resumed, KEY, name="npm-ct", files=wires,
            )
            assert not repeated.failed
            assert server.requests == []
            assert repeated.bytes_archived == 0
            assert repeated.covered_files == closed.covered_files


def test_compression_uses_latest_generation_not_newer_absence_timestamp(env):
    guest, _spool, executor, store = env
    path = "/data/logs/access.log.1"
    old = _write(guest, path, b"old generation\n")
    with LokiServer() as server:
        hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, path)],
        )
        old_id = store.sources(KEY)[0].source_id
        old.rename(guest / "held-old-inode")
        payload = b"replacement generation, fully acknowledged\n"
        current = _write(guest, path, payload)
        replacement = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, path)],
        )
        assert not replacement.failed
        latest = store.source(KEY, replacement.covered_files[0]["source_id"])
        # A later observation (or skewed clock) can refresh an old tombstone;
        # it must not make that older content the compression predecessor.
        store.clear_source_absent(KEY, old_id)
        store.mark_source_absent(KEY, old_id, ts_ns=latest.updated_ns + 3_600_000_000_000)
        current.rename(guest / "held-current-inode")
        compressed = path + ".gz"
        _write(guest, compressed, gzip.compress(payload))
        server.requests.clear()
        successor = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, compressed, compression="gzip")],
        )
        assert not successor.failed
        assert server.requests == []
        assert successor.covered_files[0]["sha256"] == hashlib.sha256(
            (guest / compressed.lstrip("/")).read_bytes()
        ).hexdigest()


@pytest.mark.parametrize("poisoned", [False, True])
def test_npm_live_inode_reuse_cannot_borrow_another_proxy_archive(env, poisoned):
    guest, _spool, executor, store = env
    old_path = "/data/logs/proxy-host-5_access.log-20261010T115315"
    current = "/data/logs/proxy-host-3_access.log"
    closed = current + "-20261010T130000"
    old_data = b"acknowledged proxy five\n"
    new_data = b"independent proxy three traffic\n" * 4
    seed = "/data/logs/bootstrap.log.1"
    _write(guest, seed, b"initial manifest seed\n")
    with LokiServer() as server:
        initial = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, seed)],
        )
        assert not initial.failed
        _write(guest, old_path, old_data)
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, old_path)],
        )
        assert not first.failed
        old_id = first.covered_files[0]["source_id"]
        old_record = store.source(KEY, old_id)
        assert not old_record.in_initial_manifest
        compressed = old_path + ".gz"
        _write(guest, compressed, gzip.compress(old_data))
        compressed_first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, old_path), _wire(guest, compressed, compression="gzip")],
        )
        assert not compressed_first.failed
        assert compressed_first.bytes_archived == 0
        _reuse_inode(guest, old_path, current, new_data)
        live_wire = _wire(guest, current, is_active=True)
        if poisoned:
            # Persist exactly the earlier build's wrong-path/preserved-ACK row.
            store.record_source(
                KEY, old_id, SourceIdentity(**live_wire),
                provenance=sources.SourceProvenance.parse(old_record.provenance).with_verification(
                    verified_raw_size=len(old_data), conflict=True,
                ).as_dict(),
                aliases=[live_wire],
                in_initial_manifest=old_record.in_initial_manifest,
                capture_id=old_record.capture_id, blob_path=old_record.blob_path,
            )
        server.requests.clear()
        wires = [_wire(guest, compressed, compression="gzip"), live_wire]
        live = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct", files=wires,
        )
        assert not live.failed
        assert server.requests == []
        assert all(row["path"] != current for row in live.covered_files)
        assert store.source(KEY, old_id).digest == old_record.digest
        (guest / current.lstrip("/")).rename(guest / closed.lstrip("/"))
        _write(guest, current, b"next live generation\n")
        wires = [
            _wire(guest, compressed, compression="gzip"),
            _wire(guest, closed),
            _wire(guest, current, is_active=True),
        ]
        archived = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct", files=wires,
        )
        assert not archived.failed
        assert _reconstruct(_iter_entries(server)) == new_data
        assert {entry["filename"] for entry in _iter_entries(server)} == {closed}
        own = next(row for row in archived.covered_files if row["path"] == closed)
        assert own["source_id"] != old_id
        assert own["sha256"] == hashlib.sha256(new_data).hexdigest()
        server.requests.clear()
        repeated = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct", files=wires,
        )
        assert not repeated.failed
        assert repeated.bytes_archived == 0
        assert server.requests == []


@pytest.mark.parametrize("initial_live,poisoned", [(False, False), (False, True), (True, False)])
def test_timestamped_rotation_inode_reuse_gets_independent_archive(env, poisoned, initial_live):
    guest, _spool, executor, store = env
    current = "/data/logs/proxy-host-3_access.log"
    old_path = current + "-20261012T131500"
    new_path = current + "-20261012T151205"
    old_data = b"acknowledged earlier rotation\n"
    new_data = b"independent later rotation\n" * 4
    seed = "/data/logs/bootstrap.log.1"
    _write(guest, seed, b"initial manifest seed\n")
    with LokiServer() as server:
        initial_path = current if initial_live else seed
        _write(guest, initial_path, old_data if initial_live else b"initial manifest seed\n")
        initial = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, initial_path, is_active=initial_live)],
        )
        assert not initial.failed
        if initial_live:
            (guest / current.lstrip("/")).rename(guest / old_path.lstrip("/"))
        else:
            _write(guest, old_path, old_data)
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, old_path)],
        )
        assert not first.failed
        old_id = first.covered_files[0]["source_id"]
        old_record = store.source(KEY, old_id)
        compressed = old_path + ".gz"
        _write(guest, compressed, gzip.compress(old_data))
        compressed_first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, old_path), _wire(guest, compressed, compression="gzip")],
        )
        assert not compressed_first.failed
        assert compressed_first.bytes_archived == 0
        _reuse_inode(guest, old_path, new_path, new_data)
        wire = _wire(guest, new_path)
        if poisoned:
            store.record_source(
                KEY, old_id, SourceIdentity(**wire),
                provenance=sources.SourceProvenance.parse(old_record.provenance).with_verification(
                    verified_raw_size=len(old_data), conflict=True,
                ).as_dict(),
                aliases=[wire],
                in_initial_manifest=old_record.in_initial_manifest,
                capture_id=old_record.capture_id, blob_path=old_record.blob_path,
            )
        wires = [_wire(guest, compressed, compression="gzip"), wire]
        server.requests.clear()
        archived = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct", files=wires,
        )
        assert not archived.failed
        assert _reconstruct(_iter_entries(server)) == new_data
        own = next(row for row in archived.covered_files if row["path"] == new_path)
        assert own["source_id"] != old_id
        assert own["sha256"] == hashlib.sha256(new_data).hexdigest()
        assert store.source(KEY, old_id).digest == old_record.digest
        server.requests.clear()
        repeated = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct", files=wires,
        )
        assert not repeated.failed
        assert repeated.bytes_archived == 0
        assert server.requests == []


def test_compression_reuses_verified_family_despite_foreign_inode_reuse(env):
    guest, _spool, executor, store = env
    path = "/data/logs/access.log.1"
    foreign_path = "/data/logs/unrelated.log.1"
    payload = b"already acknowledged application history\n"
    plain = _write(guest, path, payload)
    foreign = _write(guest, foreign_path, b"unrelated archived history\n")
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, path), _wire(guest, foreign_path)],
        )
        assert not first.failed
        predecessor = next(record for record in store.sources(KEY) if record.path == path)
        # Reuse a real historical inode for new gzip bytes, without fabricating
        # probe identities or relying on the filesystem allocator's timing.
        encoded = gzip.compress(payload)
        foreign.write_bytes(encoded)
        compressed = path + ".gz"
        foreign.rename(guest / compressed.lstrip("/"))
        plain.unlink()
        wire = _wire(guest, compressed, compression="gzip")
        server.requests.clear()
        successor = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct", files=[wire],
        )
        assert not successor.failed
        assert server.requests == []
        assert successor.bytes_archived == 0
        assert successor.covered_files[0]["sha256"] == hashlib.sha256(encoded).hexdigest()
        record = store.source(KEY, successor.covered_files[0]["source_id"])
        assert record.provenance["lineage_of"] == predecessor.source_id
        repeated = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct", files=[wire],
        )
        assert not repeated.failed
        assert repeated.bytes_archived == 0
        assert server.requests == []


def test_replacement_and_truncation_are_fresh_generations(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"original\n")
    with LokiServer() as server:
        hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
            sleep=lambda _s: None,
        )
    # Replacement: a brand-new inode at the same path with different content.
    replacement = guest / "data" / "logs" / "replacement.tmp"
    replacement.write_bytes(b"replaced content\n")
    os.replace(replacement, guest / "data" / "logs" / "access.log.1")
    with LokiServer() as second:
        hi.import_guest_logs(
            executor, _settings(second.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
            sleep=lambda _s: None,
        )
    assert second.requests  # new generation imported
    assert b"replaced content" in b"".join(second.bodies)
    paths = [record.path for record in store.sources(KEY)]
    assert paths.count("/data/logs/access.log.1") == 2  # two generations


def test_compression_successor_proved_lineage(env):
    guest, _spool, executor, store = env
    payload = b"one\ntwo\nthree\n"
    _write(guest, "/data/logs/access.log.1", payload)
    with LokiServer() as server:
        hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
            sleep=lambda _s: None,
        )
    pushes_after_plain = len(server.requests)
    # Compression successor with identical decoded content: reuse, do not replay.
    _write(guest, "/data/logs/access.log.1.gz", gzip.compress(payload))
    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY,
            name="npm-ct",
            files=[_wire(guest, "/data/logs/access.log.1.gz", compression="gzip")],
            sleep=lambda _s: None,
        )
    assert second.requests == []  # proved lineage -> no duplicate push
    assert pushes_after_plain > 0
    assert result.failed is False
    successor = next(entry for entry in result.covered_files if entry["path"] == "/data/logs/access.log.1.gz")
    assert re.fullmatch(r"[0-9a-f]{64}", successor["sha256"])  # raw compressed fingerprint

    # A *different* compression successor is imported normally (never guessed).
    _write(guest, "/data/logs/error.log.1", b"plain-error\n")
    _write(guest, "/data/logs/error.log.1.gz", gzip.compress(b"different content\n"))
    with LokiServer() as third:
        result2 = hi.import_guest_logs(
            executor, _settings(third.url), store, KEY,
            name="npm-ct",
            files=[
                _wire(guest, "/data/logs/error.log.1.gz", compression="gzip"),
            ],
            sleep=lambda _s: None,
        )
    assert third.requests  # not deduplicated against an unrelated file
    assert result2.failed is False


def test_active_prefix_partial_then_append_continuation(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log", b"hello wor", mode=0o644)
    wire_active = _wire(guest, "/data/logs/access.log", is_active=True)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[wire_active], sleep=lambda _s: None,
        )
    assert first.failed is False
    entries = list(_iter_entries(server))
    assert entries and entries[-1].get("partial") is True and entries[-1]["fragment_final"] is True
    # The immutable frozen prefix alone completes the initial-manifest gate...
    assert store.initial_manifest_state(KEY).acknowledged == 1
    # ...but the still-current live file is never prune-eligible.
    assert first.covered_files == []

    # The writer appends and the file is later closed: the partial line continues.
    with open(guest / "data" / "logs" / "access.log", "ab") as handle:
        handle.write(b"ld\n")
    wire_closed = _wire(guest, "/data/logs/access.log", is_active=False)
    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY,
            name="npm-ct", files=[wire_closed], sleep=lambda _s: None,
        )
    assert result.failed is False
    all_entries = list(_iter_entries(server)) + list(_iter_entries(second))
    assert _reconstruct(all_entries) == b"hello world\n"
    # The appended current file is archived in full, but a current NPM `.log`
    # name stays uncovered even with no writer fd open.
    assert result.covered_files == []


def test_stale_pending_batch_is_retimestamped(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\nbeta\n")
    wire = _wire(guest, "/data/logs/access.log.1")
    clock = [1_700_000_000_000_000_000]
    with LokiServer(script=[(503, None), (503, None), (503, None)]) as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None, clock_ns=lambda: clock[0],
        )
    assert first.pending is True
    saved = store.pending_batch(KEY)
    assert saved is not None
    clock[0] += 25 * 60 * 60 * 1_000_000_000  # 25h later
    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None, clock_ns=lambda: clock[0],
        )
    assert result.failed is False and result.pending is False
    assert second.requests
    new_body = second.requests[0][1]
    assert new_body != saved.body  # timestamps reassigned
    assert b"alpha" in new_body and b"beta" in new_body
    assert store.initial_manifest_state(KEY).acknowledged == 1


def test_release_reclaims_acknowledged_blobs(env, tmp_path):
    guest, spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\n")
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
            sleep=lambda _s: None,
        )
    assert result.failed is False
    capture_id = store.capture_intent(KEY).capture_id
    capture_dir = Path(spool) / capture_id
    # Every acknowledged blob is reclaimed and the fully-released dir is gone.
    assert not capture_dir.exists()
    assert store.captured_blobs(KEY, capture_id)
    assert all(blob.released for blob in store.captured_blobs(KEY, capture_id))


def test_large_initial_manifest_releases_all_acknowledged_blobs(env):
    guest, spool, executor, store = env
    payloads = {
        f"/data/logs/access-{index:04d}.log.1": f"retained-{index}\n".encode()
        for index in range(1000)
    }
    for path, payload in payloads.items():
        _write(guest, path, payload)
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, path) for path in payloads],
            sleep=lambda _s: None,
        )
    assert not result.failed and not result.pending
    archived = {entry["filename"]: entry["_entry"] + "\n" for entry in _iter_entries(server)}
    assert archived == {path: payload.decode() for path, payload in payloads.items()}
    capture_id = store.capture_intent(KEY).capture_id
    assert all(blob.released for blob in store.captured_blobs(KEY, capture_id))
    assert not (spool / capture_id).exists()
    assert {path: (guest / path.lstrip("/")).read_bytes() for path in payloads} == payloads


def test_frozen_prefix_batch_completes_when_transport_goes_offline_after_fetch(env):
    guest, spool, _executor, store = env

    class OfflineAfterFetchExecutor(FakeExecutor):
        offline = False

        def housekeeping_snapshot(self, lxc_id: str, *, files, destination: str) -> PrimitiveResult:
            if self.offline:
                return _failed("node transport offline")
            result = super().housekeeping_snapshot(lxc_id, files=files, destination=destination)
            self.offline = True
            return result

    payloads = {
        f"/data/logs/batch-{index}.log.1": f"distinct-frozen-content-{index}\n".encode()
        for index in range(4)
    }
    for path, payload in payloads.items():
        _write(guest, path, payload)
    executor = OfflineAfterFetchExecutor(guest, spool)
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, path) for path in payloads],
            sleep=lambda _s: None,
        )
    assert not result.failed and not result.pending
    assert {
        entry["filename"]: entry["_entry"] + "\n" for entry in _iter_entries(server)
    } == {path: payload.decode() for path, payload in payloads.items()}
    capture_id = store.capture_intent(KEY).capture_id
    assert all(blob.released for blob in store.captured_blobs(KEY, capture_id))
    assert not (spool / capture_id).exists()
    assert {path: (guest / path.lstrip("/")).read_bytes() for path in payloads} == payloads


def test_pooled_batch_binds_distinct_metadata_and_bodies(env):
    """One pooled fetch feeds four sources; every push keeps its own identity."""
    guest, spool, executor, store = env
    payloads = {
        f"/data/logs/bind-{index}.log.1": f"pooled-distinct-{index}\n".encode()
        for index in range(4)
    }
    for path, payload in payloads.items():
        _write(guest, path, payload)
    wires = [_wire(guest, path) for path in payloads]
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=wires, sleep=lambda _s: None,
        )
    assert not result.failed and not result.pending

    by_filename: Dict[str, Tuple[Dict[str, str], Dict[str, Any]]] = {}
    for labels, entry in _stream_records(server):
        assert entry["filename"] not in by_filename
        by_filename[entry["filename"]] = (labels, entry)
    assert set(by_filename) == set(payloads)
    for path, payload in payloads.items():
        labels, entry = by_filename[path]
        # Identity labels are per-source, never shared/swapped between members.
        assert labels == {
            "job": "lxc-file",
            "delivery": "archive",
            "cluster": KEY.cluster,
            "node": KEY.node,
            "guest_id": KEY.lxc_id,
            "host": "npm-ct",
            "app": "nginxproxymanager",
            "log_kind": "application",
        }
        assert entry["_entry"] == payload.decode("utf-8").rstrip("\n")
        # Each source carries its own durable digest; the frozen prefix is
        # acknowledged from its own body, not from the pooled prefetch.
        source_id = hi.base_source_id("npm", "application", path)
        record = store.source(KEY, source_id)
        assert record is not None
        assert record.digest == hashlib.sha256(payload).hexdigest()
        assert sources.is_prefix_complete(record)
        assert entry["source_id"] == source_id
    digests = {
        store.source(KEY, hi.base_source_id("npm", "application", path)).digest
        for path in payloads
    }
    assert len(digests) == len(payloads)

    capture_id = store.capture_intent(KEY).capture_id
    assert all(blob.released for blob in store.captured_blobs(KEY, capture_id))
    assert not (spool / capture_id).exists()
    assert {path: (guest / path.lstrip("/")).read_bytes() for path in payloads} == payloads


def test_pooled_prefetch_never_credits_without_http_ack(env):
    """Prefetched frozen bytes are worthless until the source's own push lands."""
    guest, spool, _executor, store = env

    class OfflineAfterFetchExecutor(FakeExecutor):
        offline = False

        def housekeeping_snapshot(self, lxc_id: str, *, files, destination: str) -> PrimitiveResult:
            if self.offline:
                return _failed("node transport offline")
            result = super().housekeeping_snapshot(lxc_id, files=files, destination=destination)
            self.offline = True
            return result

    payloads = {
        f"/data/logs/unacked-{index}.log.1": f"prefetched-but-unacked-{index}\n".encode()
        for index in range(4)
    }
    for path, payload in payloads.items():
        _write(guest, path, payload)
    executor = OfflineAfterFetchExecutor(guest, spool)
    with LokiServer(default=503) as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, path) for path in payloads],
            sleep=lambda _s: None,
        )
    # The node batch was fetched (transport is now offline for good), yet a
    # missing 204 must leave every source unacknowledged and unreleasable.
    assert result.failed is True
    assert result.covered_files == []
    assert store.initial_manifest_state(KEY).acknowledged == 0
    capture_id = store.capture_intent(KEY).capture_id
    blobs = store.captured_blobs(KEY, capture_id)
    assert blobs and all(not blob.released for blob in blobs)
    assert all(Path(blob.blob_path).exists() for blob in blobs)
    assert (spool / capture_id).exists()
    for path in payloads:
        record = store.source(KEY, hi.base_source_id("npm", "application", path))
        assert record is None or not record.acknowledged
    assert {path: (guest / path.lstrip("/")).read_bytes() for path in payloads} == payloads


def test_pooled_budget_resumes_and_releases_only_acknowledged(env):
    guest, spool, executor, store = env
    small_path = "/data/logs/a-small.log.1"
    large_path = "/data/logs/z-large.log.1"
    _write(guest, small_path, b"small-acknowledged\n")
    large = b"".join(f"budget-row-{index:06d}-{'x' * 80}\n".encode() for index in range(20000))
    _write(guest, large_path, large)
    wires = [_wire(guest, small_path), _wire(guest, large_path)]

    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url, budget_mb=1), store, KEY,
            name="npm-ct", files=wires, sleep=lambda _s: None,
        )
    assert first.pending and not first.failed
    capture_id = store.capture_intent(KEY).capture_id
    blobs = {blob.source_path: blob for blob in store.captured_blobs(KEY, capture_id)}
    assert blobs[small_path].released and not Path(blobs[small_path].blob_path).exists()
    assert not blobs[large_path].released and Path(blobs[large_path].blob_path).read_bytes() == large

    with LokiServer() as second:
        done = hi.import_guest_logs(
            executor, _settings(second.url, budget_mb=1024), store, KEY,
            name="npm-ct", files=wires, sleep=lambda _s: None,
        )
    assert not done.failed and not done.pending
    # The already-acknowledged small file is never replayed, and the resumed
    # large file reconstructs exactly once with no gap or duplication.
    small_entries = [
        entry
        for srv in (server, second)
        for _labels, entry in _stream_records(srv)
        if entry["filename"] == small_path
    ]
    assert len(small_entries) == 1
    archived_large = _reconstruct(
        entry
        for srv in (server, second)
        for _labels, entry in _stream_records(srv)
        if entry["filename"] == large_path
    )
    assert archived_large == large
    assert all(blob.released for blob in store.captured_blobs(KEY, capture_id))
    assert not (spool / capture_id).exists()
    assert (guest / large_path.lstrip("/")).read_bytes() == large


def test_pooled_transport_failure_preserves_unacknowledged_history(env):
    guest, spool, _executor, store = env

    class AlwaysOfflineExecutor(FakeExecutor):
        def housekeeping_snapshot(self, lxc_id: str, *, files, destination: str) -> PrimitiveResult:
            return _failed("node transport offline")

    payloads = {
        f"/data/logs/offline-{index}.log.1": f"preserved-{index}\n".encode()
        for index in range(3)
    }
    for path, payload in payloads.items():
        _write(guest, path, payload)
    executor = AlwaysOfflineExecutor(guest, spool)
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, path) for path in payloads],
            sleep=lambda _s: None,
        )
    assert result.failed is True
    assert result.covered_files == []
    assert server.requests == []
    capture_id = store.capture_intent(KEY).capture_id
    blobs = store.captured_blobs(KEY, capture_id)
    assert len(blobs) == len(payloads)
    assert all(not blob.released for blob in blobs)
    assert all(Path(blob.blob_path).exists() for blob in blobs)
    assert (spool / capture_id).exists()
    assert {path: (guest / path.lstrip("/")).read_bytes() for path in payloads} == payloads


def test_acknowledged_blob_release_survives_transport_interruption(env):
    guest, spool, executor, store = env

    class InterruptedExecutor(FakeExecutor):
        interrupted = False

        def run_shell(self, command: str, **opts: Any) -> PrimitiveResult:
            if self.interrupted:
                return _failed("transport interrupted")
            result = super().run_shell(command, **opts)
            self.interrupted = True
            return result

    payloads = {
        f"/data/logs/retained-{index:04d}.log.1": f"resume-{index}\n".encode()
        for index in range(256)
    }
    for path, payload in payloads.items():
        _write(guest, path, payload)
    wires = [_wire(guest, path) for path in payloads]
    interrupted = InterruptedExecutor(guest, spool)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            interrupted, _settings(server.url), store, KEY,
            name="npm-ct", files=wires, sleep=lambda _s: None,
        )
        assert not first.failed and not first.pending
        capture_id = store.capture_intent(KEY).capture_id
        blobs = store.captured_blobs(KEY, capture_id)
        assert 0 < sum(blob.released for blob in blobs) < len(payloads)
        assert all(Path(blob.blob_path).exists() != blob.released for blob in blobs)
        assert (spool / capture_id).exists()
        done = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=wires, sleep=lambda _s: None,
        )
    assert not done.failed and not done.pending
    assert done.bytes_archived == 0
    assert all(blob.released for blob in store.captured_blobs(KEY, capture_id))
    assert not (spool / capture_id).exists()
    entries = list(_iter_entries(server))
    assert len(entries) == len(payloads)
    assert {entry["filename"]: entry["_entry"] + "\n" for entry in entries} == {
        path: payload.decode() for path, payload in payloads.items()
    }
    assert {path: (guest / path.lstrip("/")).read_bytes() for path in payloads} == payloads


def test_completed_frozen_blob_released_while_other_prefixes_need_backfill(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/a-small.log.1", b"fully-acknowledged\n")
    large = b"".join(f"pending-{index:06d}-{'x' * 80}\n".encode() for index in range(20000))
    _write(guest, "/data/logs/z-large.log.1", large)
    wires = [
        _wire(guest, "/data/logs/a-small.log.1"),
        _wire(guest, "/data/logs/z-large.log.1"),
    ]
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url, budget_mb=1), store, KEY,
            name="npm-ct", files=wires, sleep=lambda _s: None,
        )
    assert result.pending and not result.failed
    assert store.pending_batch(KEY) is None
    capture_id = store.capture_intent(KEY).capture_id
    blobs = {blob.source_path: blob for blob in store.captured_blobs(KEY, capture_id)}
    small = blobs["/data/logs/a-small.log.1"]
    unfinished = blobs["/data/logs/z-large.log.1"]
    assert small.released and not Path(small.blob_path).exists()
    assert not unfinished.released and Path(unfinished.blob_path).read_bytes() == large
    assert (guest / "data/logs/a-small.log.1").read_bytes() == b"fully-acknowledged\n"
    assert (guest / "data/logs/z-large.log.1").read_bytes() == large


def test_release_command_validation():
    valid = hi.capture_id_for(KEY)
    token = "a" * 64
    with pytest.raises(ValueError):
        hi.build_capture_release_command("bad-id", [f"/var/tmp/fleet-log-import/{valid}/{token}.blob"])
    with pytest.raises(ValueError):
        hi.build_capture_release_command(valid, [f"/var/tmp/fleet-log-import/{valid}/../escape.blob"])
    with pytest.raises(ValueError):
        hi.build_capture_release_command(valid, [])


def test_release_program_refuses_tampered_spool(tmp_path):
    guest = tmp_path / "guest"
    (guest / "data" / "logs").mkdir(parents=True)
    _write(guest, "/data/logs/access.log.1", b"alpha\n")
    spool = tmp_path / "spool"
    request = {
        "capture_id": hi.capture_id_for(KEY),
        "files": [],
    }
    wire = _wire(guest, "/data/logs/access.log.1")
    source_id = hi.base_source_id(wire["profile"], wire["log_kind"], wire["path"])
    request["files"] = [{**wire, "blob_path": hi.blob_path_for(request["capture_id"], source_id, spool_root=str(spool))}]
    facts = hio.capture(request, sysroot=str(guest), spool_root=str(spool))
    blob_path = facts["files"][0]["blob_path"]
    command = hi.build_capture_release_command(
        request["capture_id"], [blob_path], spool_root=str(spool)
    )
    # Tamper: a different file replaced the blob after capture.
    os.unlink(blob_path)
    with open(blob_path, "wb") as handle:
        handle.write(b"tampered")
    os.chmod(blob_path, 0o600)
    proc = subprocess.run(command, shell=True, capture_output=True, text=True)
    assert proc.returncode == 1
    assert "error" in json.loads(proc.stdout)
    assert os.path.exists(blob_path)


def test_empty_file_is_acknowledged(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/backend.log.1", b"")
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/backend.log.1")],
            sleep=lambda _s: None,
        )
    assert result.failed is False
    # No HTTP push is needed, but the manifest gate must still advance.
    assert server.requests == []
    assert store.initial_manifest_state(KEY).acknowledged == 1
    covered = {entry["path"] for entry in result.covered_files}
    assert covered == {"/data/logs/backend.log.1"}


def test_capture_resumes_after_failure(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\n")
    wire = _wire(guest, "/data/logs/access.log.1")
    executor.fail_capture = True
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    assert first.failed is True
    first_id = store.capture_intent(KEY).capture_id

    executor.fail_capture = False
    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is False
    # Same frozen capture id and manifest are reused, not replaced.
    assert store.capture_intent(KEY).capture_id == first_id
    assert {entry["path"] for entry in result.covered_files} == {"/data/logs/access.log.1"}


def test_task_index_is_imported_but_never_covered_for_prune(env):
    guest, _spool, executor, store = env
    _write(guest, "/var/log/proxmox-backup/tasks/archive", b"task summary\n")
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="pbs-ct",
            files=[_wire(guest, "/var/log/proxmox-backup/tasks/archive", profile="pbs", log_kind="task_index")],
            sleep=lambda _s: None,
        )
    assert result.failed is False
    assert server.requests  # task-index entries are archived
    assert result.covered_files == []  # but never prune-eligible


def test_retry_after_is_honoured_and_bounded(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\n")
    sleeps: List[float] = []
    with LokiServer(script=[(429, 3)]) as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
            sleep=sleeps.append,
        )
    assert result.failed is False
    assert sleeps == [3.0]
    assert len(server.requests) == 2  # 429 then 204


def test_blob_tamper_reports_conflict_as_failed(env):
    guest, spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\nbeta\n")
    wire = _wire(guest, "/data/logs/access.log.1")

    def tamper() -> None:
        capture_id = hi.capture_id_for(KEY)
        source_id = hi.base_source_id(wire["profile"], wire["log_kind"], wire["path"])
        blob = Path(hi.blob_path_for(capture_id, source_id, spool_root=str(spool)))
        with open(blob, "ab") as handle:
            handle.write(b"extra")

    executor.after_capture = tamper
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is True
    assert result.covered_files == []
    assert any("conflict" in warning for warning in result.warnings)


def test_blob_prefix_survives_source_rotation(env):
    guest, _spool, executor, store = env
    source = _write(guest, "/data/logs/access.log.1", b"alpha\nbeta\n")
    wire = _wire(guest, "/data/logs/access.log.1")

    def rotate() -> None:
        os.unlink(source)

    executor.after_capture = rotate
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is False
    assert _reconstruct(list(_iter_entries(server))) == b"alpha\nbeta\n"


def test_body_budget_caps_encoded_push_bytes(env):
    guest, _spool, executor, store = env
    tricky = b"".join((b"\x01\\\"" * 4000) + b"\n" for _ in range(200))
    _write(guest, "/data/logs/access.log.1", tricky)
    wire = _wire(guest, "/data/logs/access.log.1")
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url, budget_mb=1), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    body_total = sum(len(body) for body in server.bodies)
    assert body_total <= 1024 * 1024
    assert result.pending is True

def test_active_append_does_not_reopen_released_initial_blob(env):
    guest, _spool, executor, store = env
    log = _write(guest, "/data/logs/access.log", b"initial\n")
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, "/data/logs/access.log", is_active=True)],
        )
        assert not first.failed
        with log.open("ab") as handle:
            handle.write(b"still active\n")
        count = len(server.requests)
        second = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, "/data/logs/access.log", is_active=True)],
        )
        assert not second.failed
        assert len(server.requests) == count
        assert store.initial_manifest_state(KEY).remaining == 0
        assert not second.covered_files


def test_replaced_partial_source_still_imports_frozen_initial_prefix_first(env):
    guest, _spool, executor, store = env
    original = (b"old " + b"x" * 15995 + b"\n") * 100
    log = _write(guest, "/data/logs/access.log.1", original)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url, budget_mb=1), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
        )
        assert first.pending
        log.unlink()
        log.write_bytes(b"replacement\n")
        second = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, "/data/logs/access.log.1")],
        )
        assert not second.failed
        assert store.initial_manifest_state(KEY).remaining == 0
        entries = list(_iter_entries(server))
        replacement_index = next(i for i, entry in enumerate(entries) if entry["_entry"] == "replacement")
        assert _reconstruct(entries[:replacement_index]) == original


def test_append_with_rewritten_prefix_blocks_reuse(env):
    guest, _spool, executor, store = env
    log = _write(guest, "/data/logs/access.log", b"original\n")
    with LokiServer() as server:
        hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, "/data/logs/access.log", is_active=True)],
        )
        count = len(server.requests)
        log.write_bytes(b"rewritten\nnew tail\n")
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, "/data/logs/access.log")],
        )
        assert result.failed
        assert not result.covered_files
        assert result.notifying_warnings == []
        assert any(
            "/data/logs/access.log" in warning and "prefix verification failed" in warning
            for warning in result.warnings
        )
        assert len(server.requests) == count


def test_partial_initial_plain_compressed_before_resume_is_not_replayed(env):
    guest, _spool, executor, store = env
    payload = (b"original " + b"x" * 15990 + b"\n") * 100
    plain = _write(guest, "/data/logs/access.log.1", payload)
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url, budget_mb=1), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
        )
        assert result.pending
        compressed = _write(guest, "/data/logs/access.log.1.gz", gzip.compress(payload))
        plain.unlink()
        finished = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, "/data/logs/access.log.1.gz", compression="gzip")],
        )
        assert not finished.failed
        assert store.initial_manifest_state(KEY).remaining == 0
        assert _reconstruct(list(_iter_entries(server))) == payload
        assert {row["path"] for row in finished.covered_files} == {"/data/logs/access.log.1.gz"}
        assert compressed.exists()


# --------------------------------------------------------------------------- #
# Current-identity coverage (the only prune authorisation)
# --------------------------------------------------------------------------- #


def test_current_npm_and_rotated_names_are_covered_selectively(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log", b"current-access\n")
    _write(guest, "/data/logs/backend.log", b"current-backend\n")
    _write(guest, "/data/logs/access.log.1", b"rotated-access\n")
    wires = [
        _wire(guest, "/data/logs/access.log", is_active=False),
        _wire(guest, "/data/logs/backend.log", is_active=False),
        _wire(guest, "/data/logs/access.log.1", is_active=False),
    ]
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=wires, sleep=lambda _s: None,
        )
    assert result.failed is False
    # Everything is archived...
    assert {entry["filename"] for entry in _iter_entries(server)} == {
        "/data/logs/access.log", "/data/logs/backend.log", "/data/logs/access.log.1",
    }
    # ...but a current `.log` name stays uncovered even with no writer fd open.
    assert {entry["path"] for entry in result.covered_files} == {"/data/logs/access.log.1"}
    covered = result.covered_files[0]
    assert re.fullmatch(r"[0-9a-f]{64}", covered["sha256"])
    assert covered["source_id"]


def test_current_pbs_api_logs_are_never_covered(env):
    guest, _spool, executor, store = env
    _write(guest, "/var/log/proxmox-backup/api/access.log", b"api access\n")
    _write(guest, "/var/log/proxmox-backup/api/auth.log", b"api auth\n")
    _write(guest, "/var/log/proxmox-backup/api/access.log.1", b"rotated api\n")
    wires = [
        _wire(guest, "/var/log/proxmox-backup/api/access.log", profile="pbs", log_kind="api"),
        _wire(guest, "/var/log/proxmox-backup/api/auth.log", profile="pbs", log_kind="api"),
        _wire(guest, "/var/log/proxmox-backup/api/access.log.1", profile="pbs", log_kind="api"),
    ]
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="pbs-ct", files=wires, sleep=lambda _s: None,
        )
    assert result.failed is False
    assert {entry["filename"] for entry in _iter_entries(server)} == {
        "/var/log/proxmox-backup/api/access.log",
        "/var/log/proxmox-backup/api/auth.log",
        "/var/log/proxmox-backup/api/access.log.1",
    }
    assert {entry["path"] for entry in result.covered_files} == {
        "/var/log/proxmox-backup/api/access.log.1"
    }


def test_covered_files_cross_check_against_durable_records(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log", b"live\n", mode=0o644)
    _write(guest, "/data/logs/access.log.1", b"one\ntwo\n")
    _write(guest, "/data/logs/error.log.2.gz", gzip.compress(b"three\nfour\n"))
    wires = [
        _wire(guest, "/data/logs/access.log", is_active=False),
        _wire(guest, "/data/logs/access.log.1"),
        _wire(guest, "/data/logs/error.log.2.gz", compression="gzip"),
    ]
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=wires, sleep=lambda _s: None,
        )
    assert result.failed is False
    records = {record.source_id: record for record in store.sources(KEY)}
    assert result.covered_files, "rotated archives must be covered"
    for entry in result.covered_files:
        record = records[entry["source_id"]]
        # The durable record must back every authorising entry exactly.
        assert record.acknowledged is True
        assert record.digest == entry["sha256"]
        assert (record.device, record.inode, record.size, record.mtime_ns) == (
            entry["device"], entry["inode"], entry["size"], entry["mtime_ns"],
        )
        assert record.log_kind != "task_index" and record.is_active is False
        assert sources.current_log_name(record.profile, record.log_kind, record.path) is False
    assert {entry["path"] for entry in result.covered_files} == {
        "/data/logs/access.log.1", "/data/logs/error.log.2.gz",
    }


def test_new_live_current_source_waits_for_close_or_rotation(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"old rotation\n")
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log.1")],
            sleep=lambda _s: None,
        )
    assert first.failed is False
    pushes_after_first = len(server.requests)

    # A brand-new live current log and a new closed archive appear together.
    _write(guest, "/data/logs/error.log", b"live tail\n")
    _write(guest, "/data/logs/error.log.1", b"closed rotation\n")
    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY,
            name="npm-ct",
            files=[
                _wire(guest, "/data/logs/error.log", is_active=True),
                _wire(guest, "/data/logs/error.log.1"),
            ],
            sleep=lambda _s: None,
        )
    assert result.failed is False
    # Only the closed file becomes an archive input; the live tail stays with
    # the live Alloy reader and is never recorded as an archive source.
    assert {entry["filename"] for entry in _iter_entries(second)} == {"/data/logs/error.log.1"}
    assert {entry["path"] for entry in result.covered_files} == {"/data/logs/error.log.1"}
    assert "/data/logs/error.log" not in {record.path for record in store.sources(KEY)}
    assert pushes_after_first > 0

    # Rotation later turns the live tail into a closed archive input.
    os.replace(guest / "data" / "logs" / "error.log", guest / "data" / "logs" / "error.log.2")
    with LokiServer() as third:
        rotated = hi.import_guest_logs(
            executor, _settings(third.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/error.log.2")],
            sleep=lambda _s: None,
        )
    assert rotated.failed is False
    assert {entry["filename"] for entry in _iter_entries(third)} == {"/data/logs/error.log.2"}
    assert {entry["path"] for entry in rotated.covered_files} == {"/data/logs/error.log.2"}


def test_replaced_current_tail_is_not_rearchived_live(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log", b"first generation\n")
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log", is_active=True)],
            sleep=lambda _s: None,
        )
    assert first.failed is False
    pushes_after_first = len(server.requests)

    # The live current file is replaced in place by a brand-new inode.
    replacement = guest / "data" / "logs" / "replacement.tmp"
    replacement.write_bytes(b"second generation live\n")
    os.replace(replacement, guest / "data" / "logs" / "access.log")
    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY,
            name="npm-ct", files=[_wire(guest, "/data/logs/access.log", is_active=True)],
            sleep=lambda _s: None,
        )
    assert second.requests == []
    assert result.covered_files == []
    assert pushes_after_first > 0
    # The replaced live tail creates no fresh-generation archive record.
    assert len([record for record in store.sources(KEY) if record.path == "/data/logs/access.log"]) == 1


# --------------------------------------------------------------------------- #
# Typed concepts: batch acknowledgement, frozen-prefix completion, coverage
# --------------------------------------------------------------------------- #




def test_current_log_name_classification():
    assert sources.current_log_name("npm", "application", "/data/logs/access.log") is True
    assert sources.current_log_name("npm", "application", "/data/logs/letsencrypt.log") is True
    assert sources.current_log_name("npm", "application", "/data/logs/access.log.1") is False
    assert sources.current_log_name("npm", "application", "/data/logs/access.log.1.gz") is False
    assert sources.current_log_name("npm", "application", "/data/logs/access.log-20240101T010101.gz") is False
    assert sources.current_log_name("pbs", "api", "/var/log/proxmox-backup/api/access.log") is True
    assert sources.current_log_name("pbs", "api", "/var/log/proxmox-backup/api/auth.log.3.zst") is False
    assert sources.current_log_name("pbs", "task", "/var/log/proxmox-backup/tasks/AB/UPID:x") is False
    assert sources.current_log_name("pbs", "task_index", "/var/log/proxmox-backup/tasks/archive") is False


def test_partial_http204_progress_never_completes_the_prefix(env):
    guest, _spool, executor, store = env
    payload = b"".join(f"row-{i:06d}-{'y' * 90}\n".encode() for i in range(12000))
    _write(guest, "/data/logs/access.log.1", payload)
    wire = _wire(guest, "/data/logs/access.log.1")
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url, budget_mb=1), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    assert result.pending is True and result.failed is False
    assert server.requests and all(path.endswith(hi.LOKI_PUSH_PATH) for path, _b, _h in server.requests)
    record = next(record for record in store.sources(KEY) if record.path == "/data/logs/access.log.1")
    provenance = sources.SourceProvenance.parse(record.provenance)
    assert 0 < record.decoded_offset < len(payload)
    # Bytes are durable in Loki, but the immutable prefix is not finished.
    assert record.acknowledged is False
    assert provenance.complete is False and provenance.complete_size == 0
    assert result.covered_files == []
    assert store.initial_manifest_state(KEY).remaining == 1

    with LokiServer() as second:
        done = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    assert done.failed is False and done.pending is False
    final = next(record for record in store.sources(KEY) if record.path == "/data/logs/access.log.1")
    final_provenance = sources.SourceProvenance.parse(final.provenance)
    assert final.acknowledged is True
    assert final_provenance.complete is True and final_provenance.complete_size == len(payload)
    assert {entry["path"] for entry in done.covered_files} == {"/data/logs/access.log.1"}


def test_pending_body_and_tombstone_survive_crash_until_acknowledged(env):
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\nbeta\n")
    wire = _wire(guest, "/data/logs/access.log.1")
    db_path = store.path
    with LokiServer(script=[(503, None), (503, None), (503, None)]) as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY,
            name="npm-ct", files=[wire], sleep=lambda _s: None,
        )
    assert first.pending is True and first.failed is True
    pending = store.pending_batch(KEY)
    assert pending is not None
    saved_body = pending.body
    source_id = pending.progress[0].source_id

    # Simulated crash: reopen the same database, pending bytes must survive.
    store.close()
    store = CheckpointStore.open(db_path)
    try:
        reopened = store.pending_batch(KEY)
        assert reopened is not None and reopened.body == saved_body
        # The unacknowledged source owns an unresolved retry: a tombstone that
        # still references it is retained regardless of the 30-day window.
        store.mark_source_absent(KEY, source_id, ts_ns=1)
        assert store.purge_tombstones(now_ts_ns=100 * 24 * 60 * 60 * 1_000_000_000) == 0
        assert store.source(KEY, source_id) is not None

        with LokiServer() as second:
            resumed = hi.import_guest_logs(
                executor, _settings(second.url), store, KEY,
                name="npm-ct", files=[wire], sleep=lambda _s: None,
            )
        assert resumed.failed is False and resumed.pending is False
        assert second.requests and second.requests[0][1] == saved_body
        assert store.pending_batch(KEY) is None
        assert store.initial_manifest_state(KEY).acknowledged == 1
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# PBS task logical identity vs. device+inode re-use
# --------------------------------------------------------------------------- #

PBS_TASK_ROOT = "/var/log/proxmox-backup/tasks"
OLD_UPID = "UPID:pbs:000000E6:00001AD4:00000008:69EF5DD5:backup:ct-100:root@pam:"
NEW_UPID = "UPID:pbs:000000F5:00003BD7:000004D2:6AC8D749:backup:ct-101:root@pam:"
OTHER_UPID = "UPID:pbs:00000104:00004C41:0000057E:6AD8E1F2:verify:ct-102:root@pam:"
LATER_UPID = "UPID:pbs:0000010E:00005A2B:0000062A:6AE9A55C:gc:ct-103:root@pam:"


def _task_path(fanout: str, upid: str) -> str:
    return f"{PBS_TASK_ROOT}/{fanout}/{upid}"


def _reuse_inode(guest: Path, old_path: str, new_path: str, new_data: bytes) -> None:
    """Recreate *new_path* on the exact inode *old_path* occupied."""
    old = guest / old_path.lstrip("/")
    new = guest / new_path.lstrip("/")
    new.parent.mkdir(parents=True, exist_ok=True)
    before = os.stat(old)
    os.link(old, new)
    os.unlink(old)
    new.write_bytes(new_data)
    after = os.stat(new)
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)


def _archive_one(executor, store, url: str, guest: Path, path: str, key: GuestKey = KEY):
    return hi.import_guest_logs(
        executor, _settings(url), store, key, name="pbs-ct",
        files=[_wire(guest, path, profile="pbs", log_kind="task")],
        sleep=lambda _s: None,
    )


def _poison_reassigned(
    guest: Path,
    store: CheckpointStore,
    *,
    old_path: str,
    old_id: str,
    old_record,
    new_path: str,
    proof: str,
    intent_id: str = "poison-1",
    mtime_ns: Optional[int] = None,
) -> None:
    """Reproduce the bug's rewrite of a canonical PBS task row onto a new task."""
    st = os.stat(guest / new_path.lstrip("/"))
    provenance = sources.SourceProvenance.parse(old_record.provenance)
    buggy = SourceIdentity(
        path=new_path,
        device=int(st.st_dev),
        inode=int(st.st_ino),
        size=int(st.st_size),
        mtime_ns=int(st.st_mtime_ns),
        allocated_bytes=int(st.st_blocks) * 512,
        compression="plain",
        profile="pbs",
        log_kind="task",
        is_active=False,
    )
    alias = {
        "path": new_path,
        "device": int(st.st_dev),
        "inode": int(st.st_ino),
        "size": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
    }
    store.record_source(
        KEY,
        old_id,
        buggy,
        provenance=provenance.with_verification(
            verified_raw_size=0, conflict=True
        ).as_dict(),
        aliases=[alias],
        in_initial_manifest=old_record.in_initial_manifest,
        capture_id=old_record.capture_id,
        blob_path=old_record.blob_path,
    )
    digest = "0" * 64 if proof == "mismatch" else old_record.digest
    intent = PruneIntent(
        intent_id=intent_id,
        key=KEY,
        path=old_path,
        quarantine_path=f"/var/tmp/fleet-housekeeping-quarantine/{intent_id}",
        device=old_record.device,
        inode=old_record.inode,
        size=provenance.complete_size,
        mtime_ns=old_record.mtime_ns if mtime_ns is None else mtime_ns,
        source_id=old_id,
        digest=digest,
        state="pending",
    )
    store.record_prune_intent(intent)
    if proof in ("done", "absent"):
        store.resolve_prune_intent(intent_id, proof)


@pytest.mark.parametrize("new_data", [b"unrelated-new-task\nsecond-line\n", b"old-task-alpha\nold-task-beta\n"])
def test_distinct_pbs_task_reusing_inode_gets_independent_identity(env, new_data: bytes) -> None:
    """A new task that re-used a reclaimed task's inode never borrows its ACK."""
    guest, _spool, executor, store = env
    old_path = _task_path("D4", OLD_UPID)
    old_data = b"old-task-alpha\nold-task-beta\n"
    new_path = _task_path("D7", NEW_UPID)
    _write(guest, old_path, old_data)

    with LokiServer() as server:
        first = _archive_one(executor, store, server.url, guest, old_path)
    assert first.failed is False
    old_id = hi.base_source_id("pbs", "task", old_path)
    old_record = store.source(KEY, old_id)
    assert old_record is not None and old_record.acknowledged
    assert old_record.digest == hashlib.sha256(old_data).hexdigest()
    assert {row["path"] for row in first.covered_files} == {old_path}

    # The old task is reclaimed, then a different task re-uses its inode.
    _reuse_inode(guest, old_path, new_path, new_data)

    with LokiServer() as second:
        result = _archive_one(executor, store, second.url, guest, new_path)
    assert result.failed is False

    new_id = hi.base_source_id("pbs", "task", new_path)
    assert new_id != old_id
    new_record = store.source(KEY, new_id)
    assert new_record is not None and new_record.acknowledged
    assert new_record.digest == hashlib.sha256(new_data).hexdigest()

    # The original canonical frozen/ACK record is retained, untouched.
    retained = store.source(KEY, old_id)
    assert retained.path == old_path
    assert retained.digest == old_record.digest
    assert sources.SourceProvenance.parse(retained.provenance).complete is True

    # Only the new task is covered, on its own full-content fingerprint.
    assert {row["path"] for row in result.covered_files} == {new_path}
    assert result.covered_files[0]["sha256"] == hashlib.sha256(new_data).hexdigest()
    # Its bytes are archived whole, from offset zero; the old prefix is not replayed.
    assert _reconstruct(_iter_entries(second)) == new_data


@pytest.mark.parametrize(("old_kind", "new_kind"), [("api", "task"), ("task", "api")])
def test_reused_inode_cannot_cross_log_namespaces(env, old_kind: str, new_kind: str) -> None:
    guest, _spool, executor, store = env
    paths = {
        "api": "/var/log/proxmox-backup/api/access.log.2",
        "task": _task_path("D4", OLD_UPID),
    }
    old_path, new_path = paths[old_kind], paths[new_kind]
    old_data, new_data = b"old namespace\n", b"independent new namespace\n"
    _write(guest, old_path, old_data)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="pbs",
            files=[_wire(guest, old_path, profile="pbs", log_kind=old_kind)],
            sleep=lambda _s: None,
        )
    assert not first.failed
    old_id = hi.base_source_id("pbs", old_kind, old_path)
    old_record = store.source(KEY, old_id)
    assert old_record is not None and old_record.acknowledged
    _reuse_inode(guest, old_path, new_path, new_data)
    with LokiServer() as server:
        second = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="pbs",
            files=[_wire(guest, new_path, profile="pbs", log_kind=new_kind)],
            sleep=lambda _s: None,
        )
    assert not second.failed
    new_id = hi.base_source_id("pbs", new_kind, new_path)
    new_record = store.source(KEY, new_id)
    assert new_record is not None and new_record.acknowledged
    assert new_record.digest == hashlib.sha256(new_data).hexdigest()
    assert _reconstruct(_iter_entries(server)) == new_data
    retained = store.source(KEY, old_id)
    assert retained.path == old_path
    assert retained.digest == old_record.digest
    assert {row["path"] for row in second.covered_files} == {new_path}


def test_pbs_api_reused_inode_cannot_cross_access_and_auth_streams(env) -> None:
    """A reused inode never lends one PBS API stream's ACK to another stream."""
    guest, _spool, executor, store = env
    old_path = "/var/log/proxmox-backup/api/access.log.1"
    new_path = "/var/log/proxmox-backup/api/auth.log.3"
    old_data = b"access stream history\n"
    new_data = b"independent auth stream bytes\nsecond line\n"
    _write(guest, old_path, old_data)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="pbs",
            files=[_wire(guest, old_path, profile="pbs", log_kind="api")],
            sleep=lambda _s: None,
        )
    assert not first.failed
    old_record = next(record for record in store.sources(KEY) if record.path == old_path)
    old_id = old_record.source_id
    old_provenance = sources.SourceProvenance.parse(old_record.provenance)
    assert old_record.acknowledged and old_record.digest == hashlib.sha256(old_data).hexdigest()
    assert old_provenance.complete is True

    _reuse_inode(guest, old_path, new_path, new_data)
    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY, name="pbs",
            files=[_wire(guest, new_path, profile="pbs", log_kind="api")],
            sleep=lambda _s: None,
        )
    assert result.failed is False
    assert _reconstruct(_iter_entries(second)) == new_data
    replacement = next(record for record in store.sources(KEY) if record.path == new_path)
    replacement_provenance = sources.SourceProvenance.parse(replacement.provenance)
    assert replacement.source_id != old_id
    assert replacement_provenance.canonical_path == new_path
    assert replacement.acknowledged
    assert replacement.digest == hashlib.sha256(new_data).hexdigest()
    assert replacement_provenance.complete is True
    assert replacement_provenance.complete_size == len(new_data)
    # No acknowledgement, digest, frozen blob or lineage is borrowed.
    assert replacement.capture_id is None and replacement.blob_path is None
    assert replacement_provenance.blob_sha256 is None
    assert replacement_provenance.lineage_of is None
    assert {row["source_id"] for row in result.covered_files} == {replacement.source_id}
    assert {row["path"] for row in result.covered_files} == {new_path}

    retained = store.source(KEY, old_id)
    retained_provenance = sources.SourceProvenance.parse(retained.provenance)
    assert retained.path == old_path
    assert retained.digest == old_record.digest
    assert retained.acknowledged
    assert retained_provenance.complete is True
    assert retained_provenance.complete_size == old_provenance.complete_size
    assert retained_provenance.blob_sha256 == old_provenance.blob_sha256
    assert all(row["source_id"] != old_id for row in result.covered_files)


def test_pbs_live_to_closed_numeric_rotation_prefix_discontinuity_rearchives_whole(env) -> None:
    """An acknowledged live access.log closed as .1 with changed bytes is rearchived."""
    guest, _spool, executor, store = env
    old_path = "/var/log/proxmox-backup/api/access.log"
    new_path = "/var/log/proxmox-backup/api/access.log.1"
    old_data = b"live api access line\n"
    new_data = b"rotated api access replacement\nsecond line\nthird line\n"
    old_file = _write(guest, old_path, old_data)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="pbs-ct",
            files=[_wire(guest, old_path, profile="pbs", log_kind="api", is_active=True)],
            sleep=lambda _s: None,
        )
    assert first.failed is False
    old_record = next(record for record in store.sources(KEY) if record.path == old_path)
    old_id = old_record.source_id
    old_provenance = sources.SourceProvenance.parse(old_record.provenance)
    assert old_record.acknowledged
    assert old_record.digest == hashlib.sha256(old_data).hexdigest()
    assert old_provenance.complete is True

    # Native rotation closes the live file under a numeric name after its
    # bytes were replaced with a larger, unrelated body.
    old_file.write_bytes(new_data)
    old_file.rename(guest / new_path.lstrip("/"))
    wire = _wire(guest, new_path, profile="pbs", log_kind="api")
    assert (wire["device"], wire["inode"]) == (old_record.device, old_record.inode)

    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY, name="pbs-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is False
    assert result.pending is False
    assert _reconstruct(_iter_entries(second)) == new_data
    replacement = next(
        record for record in store.sources(KEY)
        if record.path == new_path and record.source_id != old_id
    )
    replacement_provenance = sources.SourceProvenance.parse(replacement.provenance)
    assert replacement_provenance.canonical_path == new_path
    assert replacement_provenance.generation > old_provenance.generation
    assert replacement.acknowledged
    assert replacement.digest == hashlib.sha256(new_data).hexdigest()
    assert replacement_provenance.complete is True
    assert replacement_provenance.complete_size == len(new_data)
    assert replacement.decoded_offset == len(new_data)
    assert replacement.capture_id is None and replacement.blob_path is None
    assert replacement_provenance.blob_sha256 is None
    assert replacement_provenance.lineage_of is None
    assert replacement.in_initial_manifest is False
    assert {row["source_id"] for row in result.covered_files} == {replacement.source_id}
    assert result.covered_files[0]["sha256"] == hashlib.sha256(new_data).hexdigest()

    historical = store.source(KEY, old_id)
    historical_provenance = sources.SourceProvenance.parse(historical.provenance)
    assert historical.digest == old_record.digest
    assert historical.decoded_offset == old_record.decoded_offset
    assert historical.acknowledged is True
    assert historical_provenance.canonical_path == old_path
    assert historical_provenance.generation == old_provenance.generation
    assert historical_provenance.complete is True
    assert historical_provenance.complete_size == old_provenance.complete_size
    assert historical_provenance.raw_sha256 == old_provenance.raw_sha256
    assert historical_provenance.blob_sha256 == old_provenance.blob_sha256
    assert historical_provenance.coverage_conflict is True
    assert historical.absent is False
    assert store.prune_intents(KEY) == []

    checkpoint = store.path
    store.close()
    with CheckpointStore.open(checkpoint) as resumed:
        with LokiServer() as repeated_server:
            repeated = hi.import_guest_logs(
                executor, _settings(repeated_server.url), resumed, KEY, name="pbs-ct",
                files=[wire], sleep=lambda _s: None,
            )
        assert repeated.failed is False
        assert repeated.bytes_archived == 0
        assert repeated.warnings == [] and repeated.notifying_warnings == []
        assert repeated_server.requests == []
        assert repeated.covered_files == result.covered_files
        assert len(
            [
                record for record in resumed.sources(KEY)
                if record.path == new_path and record.source_id != old_id
            ]
        ) == 1
        assert resumed.source(KEY, old_id).digest == old_record.digest


def test_pbs_same_task_rename_and_append_stays_one_source(env):
    """A legitimate same-UPID rename/append keeps lineage and is not replayed."""
    guest, _spool, executor, store = env
    path_a = _task_path("D4", OLD_UPID)
    initial = b"task-line-one\n"
    _write(guest, path_a, initial)
    with LokiServer() as server:
        first = _archive_one(executor, store, server.url, guest, path_a)
    assert first.failed is False
    source_id = hi.base_source_id("pbs", "task", path_a)

    path_b = _task_path("E4", OLD_UPID)
    (guest / path_b.lstrip("/")).parent.mkdir(parents=True, exist_ok=True)
    os.rename(guest / path_a.lstrip("/"), guest / path_b.lstrip("/"))
    with open(guest / path_b.lstrip("/"), "ab") as handle:
        handle.write(b"task-line-two\n")

    with LokiServer() as second:
        result = _archive_one(executor, store, second.url, guest, path_b)
    assert result.failed is False
    records = [r for r in store.sources(KEY) if r.profile == "pbs" and r.log_kind == "task"]
    assert len(records) == 1
    assert records[0].source_id == source_id
    # Only the appended tail is pushed; the acknowledged prefix is never replayed.
    assert _reconstruct(_iter_entries(second)) == b"task-line-two\n"
    assert {row["path"] for row in result.covered_files} == {path_b}
    assert result.covered_files[0]["sha256"] == hashlib.sha256(initial + b"task-line-two\n").hexdigest()


def test_pbs_same_task_prefix_mutation_blocks(env):
    """A rewritten prefix on the same task path stays fail-closed."""
    guest, _spool, executor, store = env
    path = _task_path("D4", OLD_UPID)
    _write(guest, path, b"alpha\nbeta\n")
    with LokiServer() as server:
        first = _archive_one(executor, store, server.url, guest, path)
    assert first.failed is False
    count = len(server.requests)

    _write(guest, path, b"REWRITTEN-prefix\nnew-tail\n")
    with LokiServer() as second:
        result = _archive_one(executor, store, second.url, guest, path)
    assert result.failed is True
    assert result.covered_files == []
    assert result.notifying_warnings == []
    assert any("prefix verification failed" in warning for warning in result.warnings)
    assert second.requests == [] and len(server.requests) == count


def test_resumed_poisoned_task_row_is_restored_from_durable_proof(env):
    """A row already rewritten to another task recovers only from exact proof."""
    guest, _spool, executor, store = env
    old_path = _task_path("D4", OLD_UPID)
    old_data = b"old-task\n"
    new_path = _task_path("D7", NEW_UPID)
    new_data = b"different-task-bytes\nline-two\n"
    _write(guest, old_path, old_data)
    with LokiServer() as server:
        first = _archive_one(executor, store, server.url, guest, old_path)
    assert first.failed is False

    old_id = hi.base_source_id("pbs", "task", old_path)
    old_record = store.source(KEY, old_id)
    assert old_record is not None and old_record.digest is not None
    _reuse_inode(guest, old_path, new_path, new_data)
    _poison_reassigned(
        guest, store, old_path=old_path, old_id=old_id, old_record=old_record,
        new_path=new_path, proof="done",
    )
    poisoned = store.source(KEY, old_id)
    assert poisoned is not None
    assert poisoned.path == new_path and poisoned.digest == old_record.digest
    assert sources.SourceProvenance.parse(poisoned.provenance).coverage_conflict is True

    with LokiServer() as second:
        result = _archive_one(executor, store, second.url, guest, new_path)
    assert result.failed is False

    restored = store.source(KEY, old_id)
    assert restored is not None
    assert restored.path == old_path
    assert restored.digest == old_record.digest
    provenance = sources.SourceProvenance.parse(restored.provenance)
    assert provenance.complete is True and provenance.coverage_conflict is False
    assert restored.absent is True

    new_id = hi.base_source_id("pbs", "task", new_path)
    assert new_id != old_id
    new_record = store.source(KEY, new_id)
    assert new_record is not None and new_record.acknowledged
    assert new_record.digest == hashlib.sha256(new_data).hexdigest()
    assert {row["path"] for row in result.covered_files} == {new_path}
    assert _reconstruct(_iter_entries(second)) == new_data


@pytest.mark.parametrize("proof", ["pending", "absent"])
def test_task_archive_capsule_repairs_without_inferring_owned_deletion(env, proof: str) -> None:
    """An archived generation can be proved without claiming who deleted it."""
    guest, _spool, executor, store = env
    old_path = _task_path("D4", OLD_UPID)
    new_path = _task_path("D7", NEW_UPID)
    new_data = b"pending-proof-task\n"
    _write(guest, old_path, b"old-task\n")
    with LokiServer() as server:
        first = _archive_one(executor, store, server.url, guest, old_path)
    assert first.failed is False

    old_id = hi.base_source_id("pbs", "task", old_path)
    old_record = store.source(KEY, old_id)
    assert old_record is not None and old_record.digest is not None
    _reuse_inode(guest, old_path, new_path, new_data)
    _poison_reassigned(
        guest, store, old_path=old_path, old_id=old_id, old_record=old_record,
        new_path=new_path, proof=proof,
    )

    with LokiServer() as second:
        result = _archive_one(executor, store, second.url, guest, new_path)
    assert result.failed is False  # reachable, not blocked

    restored = store.source(KEY, old_id)
    assert restored is not None
    assert restored.path == old_path
    assert restored.digest == old_record.digest
    assert sources.SourceProvenance.parse(restored.provenance).complete is True
    assert restored.absent is False
    assert store.prune_intent("poison-1").state == proof

    new_id = hi.base_source_id("pbs", "task", new_path)
    assert new_id != old_id
    new_record = store.source(KEY, new_id)
    assert new_record is not None and new_record.acknowledged
    assert new_record.digest == hashlib.sha256(new_data).hexdigest()
    assert _reconstruct(_iter_entries(second)) == new_data


def test_multiple_reassigned_task_rows_repair_independently(env):
    """Two poisoned PBS task rows recover from their own capsules in one pass.

    Also pins the capsule-selection contract: a later duplicate capsule for the
    same canonical path still resolves to the first encountered capsule, so the
    one-pass index cannot change recovered identity.
    """
    guest, _spool, executor, store = env
    first_path = _task_path("D4", OLD_UPID)
    second_path = _task_path("D5", OTHER_UPID)
    first_data = b"first-old-task\nline-two\n"
    second_data = b"second-old-task\n"
    _write(guest, first_path, first_data)
    _write(guest, second_path, second_data)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="pbs-ct",
            files=[
                _wire(guest, first_path, profile="pbs", log_kind="task"),
                _wire(guest, second_path, profile="pbs", log_kind="task"),
            ],
            sleep=lambda _s: None,
        )
    assert first.failed is False

    first_id = hi.base_source_id("pbs", "task", first_path)
    second_id = hi.base_source_id("pbs", "task", second_path)
    first_old = store.source(KEY, first_id)
    second_old = store.source(KEY, second_id)
    assert first_old is not None and first_old.digest is not None
    assert second_old is not None and second_old.digest is not None

    new_first_path = _task_path("E7", NEW_UPID)
    new_second_path = _task_path("E8", LATER_UPID)
    new_first_data = b"impostor-one\n"
    new_second_data = b"impostor-two\nsecond-line\n"
    _reuse_inode(guest, first_path, new_first_path, new_first_data)
    _reuse_inode(guest, second_path, new_second_path, new_second_data)
    _poison_reassigned(
        guest, store, old_path=first_path, old_id=first_id, old_record=first_old,
        new_path=new_first_path, proof="done", intent_id="poison-1",
    )
    _poison_reassigned(
        guest, store, old_path=second_path, old_id=second_id, old_record=second_old,
        new_path=new_second_path, proof="pending", intent_id="poison-2",
    )
    # Deliberately identical identity proof, only the mtime differs and it was
    # recorded later: encounter order must keep the original capsule.
    store.record_prune_intent(
        PruneIntent(
            intent_id="poison-1-decoy",
            key=KEY,
            path=first_path,
            quarantine_path="/var/tmp/fleet-housekeeping-quarantine/poison-1-decoy",
            device=first_old.device,
            inode=first_old.inode,
            size=sources.SourceProvenance.parse(first_old.provenance).complete_size,
            mtime_ns=first_old.mtime_ns + 1,
            source_id=first_id,
            digest=first_old.digest,
            state="pending",
        )
    )

    with LokiServer() as server:
        repaired = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="pbs-ct",
            files=[
                _wire(guest, new_first_path, profile="pbs", log_kind="task"),
                _wire(guest, new_second_path, profile="pbs", log_kind="task"),
            ],
            sleep=lambda _s: None,
        )
    assert repaired.failed is False

    restored_first = store.source(KEY, first_id)
    restored_second = store.source(KEY, second_id)
    for restored, canonical, original, expect_absent in (
        (restored_first, first_path, first_old, True),
        (restored_second, second_path, second_old, False),
    ):
        assert restored is not None
        assert restored.path == canonical
        assert restored.digest == original.digest
        provenance = sources.SourceProvenance.parse(restored.provenance)
        assert provenance.complete is True and provenance.coverage_conflict is False
        assert restored.absent is expect_absent
    assert restored_first.mtime_ns == first_old.mtime_ns
    assert store.prune_intent("poison-1").state == "done"
    assert store.prune_intent("poison-2").state == "pending"
    assert store.prune_intent("poison-1-decoy").state == "pending"

    first_new_id = hi.base_source_id("pbs", "task", new_first_path)
    second_new_id = hi.base_source_id("pbs", "task", new_second_path)
    assert first_new_id != first_id and second_new_id != second_id
    for source_id, data in ((first_new_id, new_first_data), (second_new_id, new_second_data)):
        record = store.source(KEY, source_id)
        assert record is not None and record.acknowledged
        assert record.digest == hashlib.sha256(data).hexdigest()

    assert {row["path"] for row in repaired.covered_files} == {new_first_path, new_second_path}
    # Group by filename and compare byte-exactly: each impostor is archived
    # whole under its own identity, with no swapped or duplicated content.
    grouped: Dict[str, bytearray] = {}
    for entry in _iter_entries(server):
        grouped.setdefault(entry["filename"], bytearray()).extend(_reconstruct([entry]))
    assert {path: bytes(data) for path, data in grouped.items()} == {
        new_first_path: new_first_data,
        new_second_path: new_second_data,
    }


def test_poisoned_task_row_with_mismatching_proof_stays_blocked(env):
    """A mismatching capsule is not proof: the row is never guessed at."""
    guest, _spool, executor, store = env
    old_path = _task_path("D4", OLD_UPID)
    new_path = _task_path("D7", NEW_UPID)
    new_data = b"cannot-trust-me\n"
    _write(guest, old_path, b"old-task\n")
    with LokiServer() as server:
        first = _archive_one(executor, store, server.url, guest, old_path)
    assert first.failed is False

    old_id = hi.base_source_id("pbs", "task", old_path)
    old_record = store.source(KEY, old_id)
    assert old_record is not None and old_record.digest is not None
    _reuse_inode(guest, old_path, new_path, new_data)
    _poison_reassigned(
        guest, store, old_path=old_path, old_id=old_id, old_record=old_record,
        new_path=new_path, proof="mismatch",
    )

    with LokiServer() as second:
        result = _archive_one(executor, store, second.url, guest, new_path)
    assert result.failed is True
    # The known row is not mutated on a guess; the new task is still archived
    # under its own identity, from zero, on its own fingerprint.
    untrusted = store.source(KEY, old_id)
    assert untrusted is not None and untrusted.path == new_path
    assert store.prune_intent("poison-1").state == "pending"
    new_id = hi.base_source_id("pbs", "task", new_path)
    new_record = store.source(KEY, new_id)
    assert new_record is not None and new_record.acknowledged
    assert new_record.digest == hashlib.sha256(new_data).hexdigest()
    assert _reconstruct(_iter_entries(second)) == new_data
    # An unrepairable row must not shadow the independently acknowledged task.
    with LokiServer() as repeated:
        resumed = _archive_one(executor, store, repeated.url, guest, new_path)
    assert resumed.failed
    assert repeated.requests == []
    assert store.source(KEY, new_id).acknowledged
    assert store.source(KEY, new_id).digest == hashlib.sha256(new_data).hexdigest()
    audited = hi.import_guest_logs(
        executor, _settings(repeated.url), store, KEY, name="pbs",
        files=[_wire(guest, new_path, profile="pbs", log_kind="task")],
        dry_run=True, sleep=lambda _s: None,
    )
    assert {row["path"] for row in audited.covered_files} == {new_path}


# --------------------------------------------------------------------------- #
# Completed-prune inode reuse (numeric NPM rotations)
# --------------------------------------------------------------------------- #

NPM_CANONICAL_ROTATION = "/data/logs/letsencrypt.log.1"
NPM_OLD_ROTATION = "/data/logs/letsencrypt.log.48"
NPM_NEW_ROTATION = "/data/logs/letsencrypt.log.31"
NPM_LATER_ROTATION = "/data/logs/letsencrypt.log.33"


def _record_terminal_prune(
    store: CheckpointStore,
    record: Any,
    *,
    intent_id: str = "prune-1",
    state: str = "done",
    digest: Optional[str] = None,
    path: Optional[str] = None,
    source_id: Optional[str] = None,
) -> PruneIntent:
    """Record the durable prune proof production left for an archived file."""
    provenance = sources.SourceProvenance.parse(record.provenance)
    intent = PruneIntent(
        intent_id=intent_id,
        key=record.key,
        path=path or provenance.canonical_path or record.path,
        quarantine_path=f"/var/tmp/fleet-housekeeping-quarantine/{intent_id}",
        device=record.device,
        inode=record.inode,
        size=provenance.complete_size,
        mtime_ns=record.mtime_ns,
        source_id=record.source_id if source_id is None else source_id,
        digest=record.digest if digest is None else digest,
        state="pending",
    )
    store.record_prune_intent(intent)
    if state != "pending":
        store.resolve_prune_intent(intent_id, state)
    return intent


def _poison_numeric_reuse(
    guest: Path,
    store: CheckpointStore,
    old_record: Any,
    *,
    new_path: str,
    wire: Dict[str, Any],
) -> None:
    """Persist the earlier build's wrong-path row after a failed prefix proof."""
    store.record_source(
        KEY,
        old_record.source_id,
        SourceIdentity(**wire),
        provenance=sources.SourceProvenance.parse(old_record.provenance).with_verification(
            verified_raw_size=old_record.size, conflict=True
        ).as_dict(),
        aliases=[wire],
        in_initial_manifest=old_record.in_initial_manifest,
        capture_id=old_record.capture_id,
        blob_path=old_record.blob_path,
    )
    poisoned = store.source(KEY, old_record.source_id)
    assert poisoned is not None and poisoned.path == new_path


def _suffix_source_id(store: CheckpointStore, source_id: str, suffix: str = ".g2.g2.g2") -> str:
    """Mirror a production row whose prior renames suffixed its source id."""
    renamed = source_id + suffix
    conn = sqlite3.connect(str(store.path))
    try:
        conn.execute(
            "UPDATE source SET source_id = ? WHERE cluster = ? AND node = ? AND lxc_id = ? AND source_id = ?",
            (renamed, *KEY.tuple, source_id),
        )
        conn.commit()
    finally:
        conn.close()
    return renamed


@pytest.mark.parametrize(
    ("archive_path", "prune_path"),
    [
        (NPM_OLD_ROTATION, NPM_OLD_ROTATION),
        (NPM_CANONICAL_ROTATION, NPM_OLD_ROTATION),
    ],
)
def test_completed_prune_inode_reuse_starts_independent_generation(
    env, archive_path: str, prune_path: str
):
    """A replacement on a pruned inode is imported once, not appended to history."""
    guest, _spool, executor, store = env
    old_data = b"certificate one\nline two\n"
    new_data = b"renewed certificate for another host\nsecond line\nthird line\n"
    _write(guest, archive_path, old_data)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, archive_path)], sleep=lambda _s: None,
        )
    assert first.failed is False

    old_record = next(record for record in store.sources(KEY) if record.path == archive_path)
    old_id = old_record.source_id
    assert old_record.acknowledged
    assert old_record.digest == hashlib.sha256(old_data).hexdigest()
    _record_terminal_prune(store, old_record, path=prune_path)
    _reuse_inode(guest, archive_path, NPM_NEW_ROTATION, new_data)
    wire = _wire(guest, NPM_NEW_ROTATION)

    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is False
    assert len(result.notifying_warnings) == 1
    warning = result.notifying_warnings[0]
    assert warning in result.warnings
    assert archive_path in warning and NPM_NEW_ROTATION in warning
    assert "completed-prune-inode-reuse" in warning
    assert _reconstruct(_iter_entries(server)) == new_data

    retained = store.source(KEY, old_id)
    assert retained is not None
    retained_provenance = sources.SourceProvenance.parse(retained.provenance)
    assert retained.path == prune_path
    assert retained.digest == old_record.digest
    assert retained.acknowledged
    assert retained_provenance.complete is True
    assert retained_provenance.coverage_conflict is False
    assert retained.absent is True
    assert store.prune_intent("prune-1").state == "done"

    replacement = next(record for record in store.sources(KEY) if record.path == NPM_NEW_ROTATION)
    replacement_provenance = sources.SourceProvenance.parse(replacement.provenance)
    assert replacement.source_id != old_id
    assert replacement.acknowledged
    assert replacement.digest == hashlib.sha256(new_data).hexdigest()
    assert replacement_provenance.complete is True
    assert replacement_provenance.complete_size == len(new_data)
    assert replacement_provenance.coverage_conflict is False
    assert replacement.capture_id is None and replacement.blob_path is None
    assert replacement_provenance.blob_sha256 is None
    assert replacement_provenance.lineage_of is None
    assert replacement.in_initial_manifest is False
    assert {row["source_id"] for row in result.covered_files} == {replacement.source_id}
    assert all(row["source_id"] != old_id for row in result.covered_files)

    with LokiServer() as repeated_server:
        repeated = hi.import_guest_logs(
            executor, _settings(repeated_server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert repeated.failed is False
    assert repeated.bytes_archived == 0
    assert repeated.warnings == [] and repeated.notifying_warnings == []
    assert repeated_server.requests == []
    assert {row["source_id"] for row in repeated.covered_files} == {replacement.source_id}
    assert store.source(KEY, old_id).digest == old_record.digest


def test_poisoned_completed_prune_inode_reuse_row_recovers(env):
    """The production row (canonical .1, prune .48, poisoned .31 then .33) heals."""
    guest, _spool, executor, store = env
    old_data = b"first archived letsencrypt rotation\n" * 2
    new_data = b"new letsencrypt rotation content\n" * 3
    _write(guest, NPM_CANONICAL_ROTATION, old_data)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, NPM_CANONICAL_ROTATION)], sleep=lambda _s: None,
        )
    assert first.failed is False

    old_record = next(
        record for record in store.sources(KEY) if record.path == NPM_CANONICAL_ROTATION
    )
    old_id = _suffix_source_id(store, old_record.source_id)
    old_record = store.source(KEY, old_id)
    assert old_record is not None
    assert old_id.endswith(".g2.g2.g2")
    provenance = sources.SourceProvenance.parse(old_record.provenance)
    assert provenance.canonical_path == NPM_CANONICAL_ROTATION

    # An unrelated done capsule on the same inode, digest, size and canonical
    # path but a different source id was recorded first.  It must not mask the
    # row's own completed deletion under the rotation name.
    unrelated = PruneIntent(
        intent_id="prune-unrelated",
        key=KEY,
        path=NPM_CANONICAL_ROTATION,
        quarantine_path="/var/tmp/fleet-housekeeping-quarantine/prune-unrelated",
        device=old_record.device,
        inode=old_record.inode,
        size=provenance.complete_size,
        mtime_ns=old_record.mtime_ns,
        source_id="unrelated-source-id",
        digest=old_record.digest,
        state="pending",
    )
    store.record_prune_intent(unrelated)
    store.resolve_prune_intent("prune-unrelated", "done")
    _record_terminal_prune(store, old_record, path=NPM_OLD_ROTATION)

    _reuse_inode(guest, NPM_CANONICAL_ROTATION, NPM_NEW_ROTATION, new_data)
    wire = _wire(guest, NPM_NEW_ROTATION)
    _poison_numeric_reuse(guest, store, old_record, new_path=NPM_NEW_ROTATION, wire=wire)
    observed_at_31 = store.source(KEY, old_id)
    assert observed_at_31 is not None and observed_at_31.path == NPM_NEW_ROTATION
    (guest / NPM_NEW_ROTATION.lstrip("/")).rename(guest / NPM_LATER_ROTATION.lstrip("/"))
    wire = _wire(guest, NPM_LATER_ROTATION)
    _poison_numeric_reuse(guest, store, old_record, new_path=NPM_LATER_ROTATION, wire=wire)
    poisoned = store.source(KEY, old_id)
    assert poisoned is not None
    assert poisoned.path == NPM_LATER_ROTATION
    assert poisoned.digest == old_record.digest
    assert sources.SourceProvenance.parse(poisoned.provenance).coverage_conflict is True

    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is False
    assert len(result.notifying_warnings) == 1
    assert result.notifying_warnings[0] in result.warnings
    assert NPM_CANONICAL_ROTATION in result.notifying_warnings[0]
    assert NPM_LATER_ROTATION in result.notifying_warnings[0]
    assert _reconstruct(_iter_entries(server)) == new_data

    restored = store.source(KEY, old_id)
    assert restored is not None
    restored_provenance = sources.SourceProvenance.parse(restored.provenance)
    assert restored.path == NPM_OLD_ROTATION
    assert restored.digest == old_record.digest
    assert restored_provenance.complete is True
    assert restored_provenance.complete_size == provenance.complete_size
    assert restored_provenance.coverage_conflict is False
    assert restored.absent is True
    assert restored.aliases == []
    assert store.prune_intent("prune-1").state == "done"
    assert store.prune_intent("prune-unrelated").state == "done"

    replacement = next(
        record for record in store.sources(KEY) if record.path == NPM_LATER_ROTATION
    )
    replacement_provenance = sources.SourceProvenance.parse(replacement.provenance)
    assert replacement.source_id != old_id
    assert replacement.acknowledged
    assert replacement.digest == hashlib.sha256(new_data).hexdigest()
    assert replacement.decoded_offset == len(new_data)
    assert replacement.capture_id is None and replacement.blob_path is None
    assert replacement_provenance.complete_size == len(new_data)
    assert replacement_provenance.blob_sha256 is None
    assert {row["source_id"] for row in result.covered_files} == {replacement.source_id}

    with LokiServer() as repeated_server:
        repeated = hi.import_guest_logs(
            executor, _settings(repeated_server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert repeated.failed is False
    assert repeated.bytes_archived == 0
    assert repeated.warnings == [] and repeated.notifying_warnings == []
    assert repeated_server.requests == []
    assert store.source(KEY, old_id).digest == old_record.digest


def test_closed_numeric_rotation_prefix_discontinuity_rearchives_whole(env) -> None:
    """A changed larger letsencrypt.log.2 re-used as .30 is fully rearchived."""
    guest, _spool, executor, store = env
    old_path = "/data/logs/letsencrypt.log.2"
    new_path = "/data/logs/letsencrypt.log.30"
    old_data = b"first certificate rotation\n"
    new_data = b"unrelated replacement rotation\nsecond line\nthird line\n"
    old_file = _write(guest, old_path, old_data)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, old_path)], sleep=lambda _s: None,
        )
    assert first.failed is False
    old_record = next(record for record in store.sources(KEY) if record.path == old_path)
    old_id = old_record.source_id
    old_provenance = sources.SourceProvenance.parse(old_record.provenance)
    assert old_record.acknowledged
    assert old_record.digest == hashlib.sha256(old_data).hexdigest()
    assert old_provenance.complete is True

    # The same inode is rewritten larger and renamed into a later numeric
    # rotation, disproving append continuity with the acknowledged prefix.
    old_file.write_bytes(new_data)
    old_file.rename(guest / new_path.lstrip("/"))
    wire = _wire(guest, new_path)
    assert (wire["device"], wire["inode"]) == (old_record.device, old_record.inode)

    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is False
    assert result.pending is False
    assert _reconstruct(_iter_entries(second)) == new_data
    replacement = next(
        record for record in store.sources(KEY)
        if record.path == new_path and record.source_id != old_id
    )
    replacement_provenance = sources.SourceProvenance.parse(replacement.provenance)
    assert replacement_provenance.canonical_path == new_path
    assert replacement_provenance.generation > old_provenance.generation
    assert replacement.acknowledged
    assert replacement.digest == hashlib.sha256(new_data).hexdigest()
    assert replacement_provenance.complete is True
    assert replacement_provenance.complete_size == len(new_data)
    assert replacement.decoded_offset == len(new_data)
    # Nothing is inherited from the historical generation.
    assert replacement.capture_id is None and replacement.blob_path is None
    assert replacement_provenance.blob_sha256 is None
    assert replacement_provenance.lineage_of is None
    assert replacement.in_initial_manifest is False
    assert {row["source_id"] for row in result.covered_files} == {replacement.source_id}
    assert result.covered_files[0]["sha256"] == hashlib.sha256(new_data).hexdigest()

    historical = store.source(KEY, old_id)
    historical_provenance = sources.SourceProvenance.parse(historical.provenance)
    assert historical.digest == old_record.digest
    assert historical.decoded_offset == old_record.decoded_offset
    assert historical.acknowledged is True
    assert historical_provenance.canonical_path == old_path
    assert historical_provenance.generation == old_provenance.generation
    assert historical_provenance.complete is True
    assert historical_provenance.complete_size == old_provenance.complete_size
    assert historical_provenance.raw_sha256 == old_provenance.raw_sha256
    assert historical_provenance.blob_sha256 == old_provenance.blob_sha256
    assert historical_provenance.coverage_conflict is True
    assert historical.absent is False
    # A prefix discontinuity never invents an inode-reuse or deletion proof.
    assert store.prune_intents(KEY) == []
    assert all(row["source_id"] != old_id for row in result.covered_files)

    checkpoint = store.path
    store.close()
    with CheckpointStore.open(checkpoint) as resumed:
        with LokiServer() as repeated_server:
            repeated = hi.import_guest_logs(
                executor, _settings(repeated_server.url), resumed, KEY, name="npm-ct",
                files=[wire], sleep=lambda _s: None,
            )
        assert repeated.failed is False
        assert repeated.bytes_archived == 0
        assert repeated.warnings == [] and repeated.notifying_warnings == []
        assert repeated_server.requests == []
        assert repeated.covered_files == result.covered_files
        assert len(
            [
                record for record in resumed.sources(KEY)
                if record.path == new_path and record.source_id != old_id
            ]
        ) == 1
        assert resumed.source(KEY, old_id).digest == old_record.digest


def test_poisoned_numeric_discontinuity_row_still_rearchives_full_content(env) -> None:
    """The earlier build's wrong-path conflict row is healed by a fresh archive."""
    guest, _spool, executor, store = env
    old_data = b"archived rotation\n"
    new_data = b"different replacement contents\nsecond line\n"
    _write(guest, NPM_OLD_ROTATION, old_data)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, NPM_OLD_ROTATION)], sleep=lambda _s: None,
        )
    assert first.failed is False
    old_record = next(record for record in store.sources(KEY) if record.path == NPM_OLD_ROTATION)
    old_id = old_record.source_id
    old_provenance = sources.SourceProvenance.parse(old_record.provenance)

    _reuse_inode(guest, NPM_OLD_ROTATION, NPM_NEW_ROTATION, new_data)
    wire = _wire(guest, NPM_NEW_ROTATION)
    _poison_numeric_reuse(guest, store, old_record, new_path=NPM_NEW_ROTATION, wire=wire)
    poisoned = store.source(KEY, old_id)
    assert poisoned is not None and poisoned.path == NPM_NEW_ROTATION
    assert sources.SourceProvenance.parse(poisoned.provenance).coverage_conflict is True

    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is False
    assert _reconstruct(_iter_entries(server)) == new_data
    replacement = next(
        record for record in store.sources(KEY)
        if record.path == NPM_NEW_ROTATION and record.source_id != old_id
    )
    replacement_provenance = sources.SourceProvenance.parse(replacement.provenance)
    assert replacement_provenance.canonical_path == NPM_NEW_ROTATION
    assert replacement_provenance.generation > old_provenance.generation
    assert replacement.acknowledged
    assert replacement.digest == hashlib.sha256(new_data).hexdigest()
    assert replacement_provenance.complete is True
    assert replacement_provenance.complete_size == len(new_data)
    assert replacement.decoded_offset == len(new_data)
    assert replacement.capture_id is None and replacement.blob_path is None
    assert replacement_provenance.blob_sha256 is None
    assert replacement_provenance.lineage_of is None
    assert {row["source_id"] for row in result.covered_files} == {replacement.source_id}

    historical = store.source(KEY, old_id)
    historical_provenance = sources.SourceProvenance.parse(historical.provenance)
    assert historical.digest == old_record.digest
    assert historical.decoded_offset == old_record.decoded_offset
    assert historical.acknowledged is True
    assert historical_provenance.complete is True
    assert historical_provenance.complete_size == old_provenance.complete_size
    assert historical_provenance.coverage_conflict is True
    assert historical.absent is False
    assert store.prune_intents(KEY) == []


def test_closed_numeric_discontinuity_upload_failure_resumes_from_zero(env) -> None:
    """A failed replacement upload never borrows the old offset or forks again."""
    guest, _spool, executor, store = env
    old_data = b"archived rotation\n"
    new_data = b"replacement contents after disconnect\nsecond line\nthird line\n"
    _write(guest, NPM_OLD_ROTATION, old_data)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, NPM_OLD_ROTATION)], sleep=lambda _s: None,
        )
    assert first.failed is False
    old_record = next(record for record in store.sources(KEY) if record.path == NPM_OLD_ROTATION)
    old_id = old_record.source_id
    old_provenance = sources.SourceProvenance.parse(old_record.provenance)

    _reuse_inode(guest, NPM_OLD_ROTATION, NPM_NEW_ROTATION, new_data)
    wire = _wire(guest, NPM_NEW_ROTATION)
    with LokiServer(script=[(503, None)] * 3) as failing:
        blocked = hi.import_guest_logs(
            executor, _settings(failing.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert blocked.failed is True and blocked.pending is True
    assert blocked.covered_files == []
    assert len(failing.requests) == 3
    pending = store.pending_batch(KEY)
    assert pending is not None
    saved_body = pending.body

    replacement = next(
        record for record in store.sources(KEY)
        if record.path == NPM_NEW_ROTATION and record.source_id != old_id
    )
    replacement_provenance = sources.SourceProvenance.parse(replacement.provenance)
    assert replacement_provenance.generation > old_provenance.generation
    # The fresh generation starts at zero with no historical digest or blob.
    assert replacement.decoded_offset == 0
    assert replacement.digest is None
    assert replacement.acknowledged is False
    assert replacement_provenance.complete is False
    assert replacement_provenance.complete_size == 0
    assert replacement.capture_id is None and replacement.blob_path is None
    assert replacement_provenance.blob_sha256 is None
    assert replacement_provenance.lineage_of is None

    checkpoint = store.path
    store.close()
    with CheckpointStore.open(checkpoint) as resumed:
        assert resumed.pending_batch(KEY) is not None
        with LokiServer() as resumed_server:
            result = hi.import_guest_logs(
                executor, _settings(resumed_server.url), resumed, KEY, name="npm-ct",
                files=[wire], sleep=lambda _s: None,
            )
        assert result.failed is False and result.pending is False
        assert resumed_server.requests[0][1] == saved_body
        assert _reconstruct(_iter_entries(resumed_server)) == new_data
        replacement_rows = [
            record for record in resumed.sources(KEY)
            if record.path == NPM_NEW_ROTATION and record.source_id != old_id
        ]
        assert len(replacement_rows) == 1
        same = resumed.source(KEY, replacement.source_id)
        assert same is not None
        assert same.decoded_offset == len(new_data)
        assert same.digest == hashlib.sha256(new_data).hexdigest()
        assert same.acknowledged is True
        assert {row["source_id"] for row in result.covered_files} == {replacement.source_id}
        assert result.covered_files[0]["sha256"] == hashlib.sha256(new_data).hexdigest()
        assert resumed.source(KEY, old_id).digest == old_record.digest
        assert resumed.source(KEY, old_id).acknowledged is True
        assert resumed.prune_intents(KEY) == []


@pytest.mark.parametrize(
    ("proof_state", "proof_digest", "proof_source_id"),
    [
        (None, None, None),
        ("pending", None, None),
        ("absent", None, None),
        ("done", "0" * 64, None),
        ("done", None, "unrelated-source-id"),
    ],
)
def test_numeric_inode_reuse_without_completed_prune_proof_gets_independent_rearchive(
    env,
    proof_state: Optional[str],
    proof_digest: Optional[str],
    proof_source_id: Optional[str],
) -> None:
    """A missing or mismatched capsule is never read as deletion proof."""
    guest, _spool, executor, store = env
    old_data = b"archived rotation\n"
    new_data = b"different replacement contents\nsecond line\n"
    _write(guest, NPM_OLD_ROTATION, old_data)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, NPM_OLD_ROTATION)], sleep=lambda _s: None,
        )
    assert first.failed is False

    old_record = next(record for record in store.sources(KEY) if record.path == NPM_OLD_ROTATION)
    old_id = old_record.source_id
    old_provenance = sources.SourceProvenance.parse(old_record.provenance)
    capsule = None
    before = None
    if proof_state is not None:
        capsule = _record_terminal_prune(
            store,
            old_record,
            state=proof_state,
            digest=proof_digest,
            source_id=proof_source_id,
        )
        before = store.prune_intent(capsule.intent_id)
        assert before is not None
    _reuse_inode(guest, NPM_OLD_ROTATION, NPM_NEW_ROTATION, new_data)
    wire = _wire(guest, NPM_NEW_ROTATION)

    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is False
    assert result.pending is False
    assert not any(
        "completed-prune-inode-reuse" in warning
        for warning in result.notifying_warnings
    )
    assert _reconstruct(_iter_entries(server)) == new_data
    replacement = next(
        record for record in store.sources(KEY)
        if record.path == NPM_NEW_ROTATION and record.source_id != old_id
    )
    replacement_provenance = sources.SourceProvenance.parse(replacement.provenance)
    assert replacement_provenance.canonical_path == NPM_NEW_ROTATION
    assert replacement_provenance.generation > old_provenance.generation
    assert replacement.acknowledged
    assert replacement.digest == hashlib.sha256(new_data).hexdigest()
    assert replacement_provenance.complete is True
    assert replacement_provenance.complete_size == len(new_data)
    assert replacement.decoded_offset == len(new_data)
    assert replacement.capture_id is None and replacement.blob_path is None
    assert replacement_provenance.blob_sha256 is None
    assert replacement_provenance.lineage_of is None
    assert replacement.in_initial_manifest is False
    assert {row["source_id"] for row in result.covered_files} == {replacement.source_id}

    historical = store.source(KEY, old_id)
    historical_provenance = sources.SourceProvenance.parse(historical.provenance)
    assert historical.digest == old_record.digest
    assert historical.decoded_offset == old_record.decoded_offset
    assert historical.acknowledged is True
    assert historical_provenance.canonical_path == NPM_OLD_ROTATION
    assert historical_provenance.generation == old_provenance.generation
    assert historical_provenance.complete is True
    assert historical_provenance.complete_size == old_provenance.complete_size
    assert historical_provenance.raw_sha256 == old_provenance.raw_sha256
    assert historical_provenance.blob_sha256 == old_provenance.blob_sha256
    assert historical_provenance.coverage_conflict is True
    # Neither a missing, pending, absent nor mismatched capsule is upgraded
    # into an owned-deletion or inode-reuse claim.
    assert historical.absent is False
    if capsule is None:
        assert store.prune_intents(KEY) == []
    else:
        assert store.prune_intent(capsule.intent_id) == before

    checkpoint = store.path
    store.close()
    with CheckpointStore.open(checkpoint) as resumed:
        with LokiServer() as repeated_server:
            repeated = hi.import_guest_logs(
                executor, _settings(repeated_server.url), resumed, KEY, name="npm-ct",
                files=[wire], sleep=lambda _s: None,
            )
        assert repeated.failed is False
        assert repeated.bytes_archived == 0
        assert repeated_server.requests == []
        assert repeated.covered_files == result.covered_files
        assert len(
            [
                record for record in resumed.sources(KEY)
                if record.path == NPM_NEW_ROTATION and record.source_id != old_id
            ]
        ) == 1
        assert resumed.source(KEY, old_id).digest == old_record.digest
        if capsule is not None:
            assert resumed.prune_intent(capsule.intent_id) == before


def test_legacy_split_digest_and_verification_tuple_resumes_append_without_fork(env) -> None:
    """An old split digest/completion write resumes the tail instead of forking."""
    guest, _spool, executor, store = env
    path = "/data/logs/access.log.1"
    head = b"acknowledged head line\n"
    tail = b"legitimately appended tail line\n"
    log = _write(guest, path, head)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, path)], sleep=lambda _s: None,
        )
    assert first.failed is False
    record = next(record for record in store.sources(KEY) if record.path == path)
    provenance = sources.SourceProvenance.parse(record.provenance)
    head_digest = hashlib.sha256(head).hexdigest()
    assert provenance.complete is True
    assert provenance.complete_size == len(head)
    assert provenance.raw_sha256 == head_digest
    assert record.digest == head_digest

    with log.open("ab") as handle:
        handle.write(tail)
    wire = _wire(guest, path)
    # Simulate an older build's crash between transactions: the larger verified
    # size was saved, but record.digest and the immutable completion provenance
    # still describe only the acknowledged head.
    store.record_source(
        KEY,
        record.source_id,
        SourceIdentity(**wire),
        provenance=provenance.with_verification(
            verified_raw_size=len(head) + len(tail), conflict=False
        ).as_dict(),
        in_initial_manifest=record.in_initial_manifest,
        capture_id=record.capture_id,
        blob_path=record.blob_path,
        digest=record.digest,
    )

    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is False
    assert _reconstruct(_iter_entries(second)) == tail
    assert {row["path"] for row in result.covered_files} == {path}
    assert result.covered_files[0]["sha256"] == hashlib.sha256(head + tail).hexdigest()
    rows = [current for current in store.sources(KEY) if current.path == path]
    assert len(rows) == 1 and rows[0].source_id == record.source_id
    final_provenance = sources.SourceProvenance.parse(store.source(KEY, record.source_id).provenance)
    assert final_provenance.complete_size == len(head) + len(tail)
    assert final_provenance.verified_raw_size == len(head) + len(tail)
    assert final_provenance.coverage_conflict is False

    checkpoint = store.path
    store.close()
    with CheckpointStore.open(checkpoint) as resumed:
        with LokiServer() as repeated_server:
            repeated = hi.import_guest_logs(
                executor, _settings(repeated_server.url), resumed, KEY, name="npm-ct",
                files=[wire], sleep=lambda _s: None,
            )
        assert repeated.failed is False
        assert repeated.bytes_archived == 0
        assert repeated_server.requests == []
        assert repeated.covered_files == result.covered_files
        assert len(
            [current for current in resumed.sources(KEY) if current.path == path]
        ) == 1


@pytest.mark.parametrize(
    ("path", "profile", "log_kind", "initial_active", "replacement_active", "seeded"),
    [
        ("/data/logs/access.log.1", "npm", "application", False, True, True),
        ("/var/log/proxmox-backup/api/access.log", "pbs", "api", True, False, False),
    ],
)
def test_prefix_discontinuity_rearchive_rejects_active_and_current_paths(
    env, path: str, profile: str, log_kind: str,
    initial_active: bool, replacement_active: bool, seeded: bool,
) -> None:
    """Only a closed numeric archive may take the independent-rearchive path."""
    guest, _spool, executor, store = env
    old_data = b"acknowledged archive\n"
    new_data = b"replacement with changed, larger bytes\nsecond line\n"
    if seeded:
        # A closed archive discovered after the initial manifest has no frozen
        # blob, so the active probe reaches prefix verification rather than
        # being skipped as a live tail.
        _write(guest, "/data/logs/bootstrap.log.1", b"initial manifest seed\n")
        with LokiServer() as server:
            seeded_first = hi.import_guest_logs(
                executor, _settings(server.url), store, KEY, name="guest",
                files=[_wire(guest, "/data/logs/bootstrap.log.1")],
                sleep=lambda _s: None,
            )
        assert seeded_first.failed is False
    _write(guest, path, old_data)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="guest",
            files=[_wire(
                guest, path, profile=profile, log_kind=log_kind,
                is_active=initial_active,
            )],
            sleep=lambda _s: None,
        )
    assert first.failed is False
    old_record = next(record for record in store.sources(KEY) if record.path == path)
    old_id = old_record.source_id

    (guest / path.lstrip("/")).write_bytes(new_data)
    wire = _wire(
        guest, path, profile=profile, log_kind=log_kind,
        is_active=replacement_active,
    )
    with LokiServer() as second:
        result = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY, name="guest",
            files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is True
    assert result.covered_files == []
    assert second.requests == []
    historical = store.source(KEY, old_id)
    assert historical is not None
    assert historical.digest == old_record.digest
    assert historical.decoded_offset == old_record.decoded_offset
    assert historical.acknowledged is True
    assert sources.SourceProvenance.parse(historical.provenance).coverage_conflict is True
    assert not any(
        record.source_id != old_id and record.path == path
        for record in store.sources(KEY)
    )


def test_cross_cluster_task_identity_is_isolated(env):
    """Identical node/LXC ids in another cluster keep independent task rows."""
    guest, _spool, executor, store = env
    path = _task_path("D4", OLD_UPID)
    _write(guest, path, b"cluster-a task\n")
    other = GuestKey("cluster-b", "node-1", "120")
    with LokiServer() as server:
        _archive_one(executor, store, server.url, guest, path)
    with LokiServer() as second:
        _archive_one(executor, store, second.url, guest, path, key=other)
    source_id = hi.base_source_id("pbs", "task", path)
    assert store.source(KEY, source_id) is not None
    assert store.source(other, source_id) is not None
    assert store.source(KEY, source_id).key == KEY
    assert store.source(other, source_id).key == other


@pytest.mark.parametrize(
    ("suffix", "compression"),
    [(".gz", "gzip"), (".zst", "zstd"), (".zstd", "zstd")],
)
def test_pbs_task_compression_preserves_logical_identity_without_replay(
    env, suffix: str, compression: str,
) -> None:
    guest, _spool, executor, store = env
    path = _task_path("D4", OLD_UPID)
    payload = b"task started\ntask completed\n"
    plain = _write(guest, path, payload)
    with LokiServer() as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="pbs",
            files=[_wire(guest, path, profile="pbs", log_kind="task")],
            sleep=lambda _s: None,
        )
    assert not first.failed
    assert first.bytes_archived == len(payload)
    old = next(record for record in store.sources(KEY) if record.path == path)
    assert old.acknowledged
    encoded = (
        gzip.compress(payload) if compression == "gzip"
        else zstandard.ZstdCompressor().compress(payload)
    )
    compressed_path = path + suffix
    _write(guest, compressed_path, encoded)
    plain.unlink()
    with LokiServer() as server:
        second = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="pbs",
            files=[_wire(
                guest, compressed_path, compression=compression, profile="pbs", log_kind="task",
            )],
            sleep=lambda _s: None,
        )
    assert not second.failed
    assert server.requests == []
    assert store.source(KEY, old.source_id).acknowledged
    covered = next(item for item in second.covered_files if item["path"] == compressed_path)
    assert covered["sha256"] == hashlib.sha256(encoded).hexdigest()


# --------------------------------------------------------------------------- #
# Run deadline: bounded time, deferred (never failed) progress
# --------------------------------------------------------------------------- #


def test_run_deadline_defers_then_resumes_without_gap_or_duplicates(env):
    """An expired run stops between pushed batches; the next run continues."""
    guest, _spool, executor, store = env
    payload = b"".join(f"deadline-line-{i:06d}-{'z' * 70}\n".encode() for i in range(20000))
    _write(guest, "/data/logs/access.log.1", payload)
    wire = _wire(guest, "/data/logs/access.log.1")
    clock = FakeMonotonic()

    with LokiServer(on_request=lambda: clock.advance(1000.0)) as server:
        deferred = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None, deadline=10.0, monotonic=clock,
        )
    assert deferred.failed is False
    assert deferred.pending is True
    assert deferred.covered_files == []
    assert any("deadline" in warning for warning in deferred.warnings)
    # Durable progress is exactly the acknowledged prefix: no unsent body is
    # left behind and no unacknowledged offset moved.
    assert 0 < deferred.bytes_archived < len(payload)
    assert store.pending_batch(KEY) is None
    assert store.initial_manifest_state(KEY).acknowledged == 0
    partial = next(record for record in store.sources(KEY) if record.path == "/data/logs/access.log.1")
    assert 0 < partial.decoded_offset < len(payload)
    assert partial.acknowledged is False
    first_pass = _reconstruct(_iter_entries(server))
    assert first_pass and payload.startswith(first_pass)
    assert len(first_pass) == partial.decoded_offset

    with LokiServer() as server2:
        done = hi.import_guest_logs(
            executor, _settings(server2.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert done.failed is False and done.pending is False
    # Concatenating both runs reproduces the file exactly: no gap, no replay.
    assert first_pass + _reconstruct(_iter_entries(server2)) == payload
    final = next(record for record in store.sources(KEY) if record.path == "/data/logs/access.log.1")
    assert final.decoded_offset == len(payload)
    assert final.acknowledged is True
    assert final.digest == hashlib.sha256(payload).hexdigest()
    assert {row["path"] for row in done.covered_files} == {"/data/logs/access.log.1"}


def test_run_deadline_preserves_pending_body_for_exact_resume(env):
    """An expiry during retry keeps the saved body byte-identical and unACKed."""
    guest, _spool, executor, store = env
    payload = b"alpha\nbeta\ngamma\n"
    _write(guest, "/data/logs/access.log.1", payload)
    wire = _wire(guest, "/data/logs/access.log.1")
    with LokiServer(script=[(503, None), (503, None), (503, None)]) as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert first.pending is True and first.failed is True
    saved = store.pending_batch(KEY)
    assert saved is not None

    clock = FakeMonotonic()
    with LokiServer(script=[(503, None)], on_request=lambda: clock.advance(1000.0)) as server2:
        deferred = hi.import_guest_logs(
            executor, _settings(server2.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None, deadline=10.0, monotonic=clock,
        )
    assert deferred.failed is False
    assert deferred.pending is True
    assert any("deadline" in warning for warning in deferred.warnings)
    assert len(server2.requests) == 1  # the expired retry never reaches Loki
    retained = store.pending_batch(KEY)
    assert retained is not None
    assert retained.batch_id == saved.batch_id
    assert retained.body == saved.body
    assert retained.progress == saved.progress
    assert retained.created_ns == saved.created_ns
    assert store.initial_manifest_state(KEY).acknowledged == 0
    assert deferred.covered_files == []

    with LokiServer() as server3:
        done = hi.import_guest_logs(
            executor, _settings(server3.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert done.failed is False and done.pending is False
    assert server3.requests[0][1] == saved.body  # exact body resumed first
    assert _reconstruct(_iter_entries(server3)) == payload
    assert store.pending_batch(KEY) is None
    assert store.initial_manifest_state(KEY).acknowledged == 1
    assert {row["path"] for row in done.covered_files} == {"/data/logs/access.log.1"}


def test_expired_run_defers_before_capture_and_leaves_no_state(env):
    """An already-spent deadline starts nothing, then the next run catches up."""
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\n")
    wire = _wire(guest, "/data/logs/access.log.1")
    with LokiServer() as server:
        deferred = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None, deadline=0.0, monotonic=lambda: 5.0,
        )
    assert deferred.failed is False
    assert deferred.pending is True
    assert deferred.bytes_archived == 0
    assert deferred.covered_files == []
    assert any("deadline" in warning for warning in deferred.warnings)
    assert executor.capture_calls == 0
    assert server.requests == []
    assert store.capture_intent(KEY) is None
    assert store.pending_batch(KEY) is None
    assert list(store.sources(KEY)) == []

    with LokiServer() as server2:
        done = hi.import_guest_logs(
            executor, _settings(server2.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert done.failed is False and done.pending is False
    assert _reconstruct(_iter_entries(server2)) == b"alpha\n"
    assert {row["path"] for row in done.covered_files} == {"/data/logs/access.log.1"}


def test_final_deadline_capped_attempt_defers_pending(env):
    """Exhausting retries on a deadline-capped timeout defers the exact body."""
    guest, _spool, executor, store = env
    payload = b"alpha\nbeta\ngamma\n"
    _write(guest, "/data/logs/access.log.1", payload)
    wire = _wire(guest, "/data/logs/access.log.1")
    clock = FakeMonotonic()
    attempts: List[int] = []

    def expire_on_final_attempt() -> None:
        attempts.append(1)
        if len(attempts) == hi.PUSH_MAX_ATTEMPTS:
            clock.advance(1000.0)

    with LokiServer(
        script=[(503, None)] * hi.PUSH_MAX_ATTEMPTS,
        on_request=expire_on_final_attempt,
    ) as server:
        deferred = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None, deadline=10.0, monotonic=clock,
        )
    assert deferred.failed is False
    assert deferred.pending is True
    assert any("deadline" in warning for warning in deferred.warnings)
    assert len(attempts) == hi.PUSH_MAX_ATTEMPTS
    saved = store.pending_batch(KEY)
    assert saved is not None
    # Every attempt re-sent the identical saved body and none was acknowledged.
    assert {body for _path, body, _headers in server.requests} == {saved.body}
    assert store.initial_manifest_state(KEY).acknowledged == 0
    assert deferred.covered_files == []

    with LokiServer() as second:
        done = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert done.failed is False and done.pending is False
    assert second.requests[0][1] == saved.body
    assert _reconstruct(_iter_entries(second)) == payload
    assert store.pending_batch(KEY) is None
    assert store.initial_manifest_state(KEY).acknowledged == 1


def test_all_acknowledged_release_expiry_is_not_pending(env):
    """Optional spool cleanup must not turn a complete run into pending work."""
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\n")
    wire = _wire(guest, "/data/logs/access.log.1")
    clock = FakeMonotonic()

    with LokiServer(on_request=lambda: clock.advance(1000.0)) as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None, deadline=10.0, monotonic=clock,
        )
    # A 204 that lands after the clock crossed still commits, and the completed
    # suite is not reported as unfinished backfill just because cleanup expired.
    assert result.failed is False
    assert result.pending is False
    assert {row["path"] for row in result.covered_files} == {"/data/logs/access.log.1"}
    assert store.initial_manifest_state(KEY).acknowledged == 1
    intent = store.capture_intent(KEY)
    assert intent is not None
    blobs = store.captured_blobs(KEY, intent.capture_id)
    assert blobs and all(blob.released is False for blob in blobs)
    assert all(Path(blob.blob_path).exists() for blob in blobs)

    with LokiServer() as second:
        repeated = hi.import_guest_logs(
            executor, _settings(second.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert repeated.failed is False and repeated.pending is False
    assert second.requests == []  # nothing replayed
    assert all(blob.released for blob in store.captured_blobs(KEY, intent.capture_id))
    assert _reconstruct(_iter_entries(server)) == b"alpha\n"


def test_real_4xx_remains_failure_when_clock_expires(env):
    """A genuine rejection stays a failure even after the fake clock expires."""
    guest, _spool, executor, store = env
    _write(guest, "/data/logs/access.log.1", b"alpha\n")
    wire = _wire(guest, "/data/logs/access.log.1")
    clock = FakeMonotonic()
    with LokiServer(script=[(400, None)], on_request=lambda: clock.advance(1000.0)) as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None, deadline=10.0, monotonic=clock,
        )
    assert result.failed is True
    assert result.pending is False
    assert result.covered_files == []
    assert len(server.requests) == 1
    assert store.pending_batch(KEY) is not None  # exact body retained for repair
    assert store.initial_manifest_state(KEY).acknowledged == 0


# --------------------------------------------------------------------------- #
# Legacy tombstone purge + permanently retained capture manifest
# --------------------------------------------------------------------------- #

def _legacy_purge_initial_sources(store: CheckpointStore) -> None:
    """Delete source rows exactly like the pre-fix 30-day purge did.

    The checkpoint now retains initial-manifest rows, but deployed databases
    were already purged. Removing only the source rows preserves the guest,
    the frozen capture manifest and the released blob ownership that the bug
    left behind.
    """
    conn = sqlite3.connect(str(store.path))
    try:
        conn.execute(
            "DELETE FROM source WHERE cluster = ? AND node = ? AND lxc_id = ?", KEY.tuple
        )
        conn.commit()
    finally:
        conn.close()


def _released_initial_capture(store: CheckpointStore, path: str):
    intent = store.capture_intent(KEY)
    assert intent is not None and intent.state == "complete"
    entry = next(item for item in intent.manifest if item["path"] == path)
    blob = store.captured_blob(KEY, entry["capture_id"], entry["blob_path"])
    assert blob is not None and blob.released and blob.sha256
    return entry, blob


def _resurrect_initial_row(
    store: CheckpointStore,
    path: str,
    *,
    identity: Optional[SourceIdentity] = None,
    provenance: Optional[Dict[str, Any]] = None,
):
    """Recreate the ack-zero row the old second manifest loop wrote."""
    entry, blob = _released_initial_capture(store, path)
    record = store.record_source(
        KEY,
        blob.source_id,
        hi._identity(entry) if identity is None else identity,
        provenance=(
            sources.SourceProvenance.fresh(entry, blob.capture_id).as_dict()
            if provenance is None
            else provenance
        ),
        in_initial_manifest=True,
        capture_id=blob.capture_id,
        blob_path=blob.blob_path,
    )
    return record, entry, blob


def _import_initial_released(guest: Path, executor: FakeExecutor, store: CheckpointStore, path: str, payload: bytes):
    _write(guest, path, payload)
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, path)], sleep=lambda _s: None,
        )
    assert result.failed is False and result.pending is False
    intent = store.capture_intent(KEY)
    assert intent is not None and intent.state == "complete"
    blobs = store.captured_blobs(KEY, intent.capture_id)
    assert blobs and all(blob.released for blob in blobs)
    return next(record for record in store.sources(KEY) if record.path == path)


def test_purged_released_initial_source_empty_probe_never_reads_or_recreates(env):
    guest, _spool, executor, store = env
    path = "/data/logs/access.log.1"
    _import_initial_released(guest, executor, store, path, b"alpha\nbeta\n")
    _legacy_purge_initial_sources(store)

    assert store.sources(KEY) == []
    snapshots = executor.snapshot_calls
    releases = executor.release_calls
    captures = executor.capture_calls
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[], sleep=lambda _s: None,
        )
    assert result.failed is False
    assert result.pending is False
    assert result.covered_files == []
    assert server.requests == []
    assert executor.snapshot_calls == snapshots
    assert executor.release_calls == releases
    assert executor.capture_calls == captures
    # The terminal released blob must not resurrect a fresh ack-zero row.
    assert store.sources(KEY) == []
    state = store.initial_manifest_state(KEY)
    assert state.remaining == 0 and state.acknowledged == 0
    assert not any("conflict" in warning or "missing" in warning.lower() for warning in result.warnings)


def test_resurrected_ack_zero_initial_row_recovers_released_capture_ack(env):
    guest, _spool, executor, store = env
    path = "/data/logs/access.log.1"
    _import_initial_released(guest, executor, store, path, b"alpha\nbeta\n")
    _legacy_purge_initial_sources(store)
    resurrected, _entry, blob = _resurrect_initial_row(store, path)
    assert resurrected.acknowledged is False and resurrected.digest is None
    assert sources.SourceProvenance.parse(resurrected.provenance).complete is False
    assert store.initial_manifest_state(KEY).remaining == 1

    snapshots = executor.snapshot_calls
    releases = executor.release_calls
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[], sleep=lambda _s: None,
        )
    assert result.failed is False and result.pending is False
    assert result.covered_files == []
    assert server.requests == []
    assert executor.snapshot_calls == snapshots
    assert executor.release_calls == releases

    restored = store.source(KEY, blob.source_id)
    assert restored is not None
    assert restored.acknowledged is True
    # ACK-only recovery: no reconstructed digest, completed prefix, decoded
    # identity or progress.  Current-file coverage is therefore impossible.
    assert restored.digest is None
    provenance = sources.SourceProvenance.parse(restored.provenance)
    assert provenance.complete is False
    assert provenance.raw_sha256 is None
    assert provenance.blob_sha256 is None
    assert provenance.decoded_sha256 is None
    assert provenance.decoded_bytes == 0
    assert restored.decoded_offset == 0
    assert sources.is_prefix_complete(restored) is False
    assert sources.current_coverage(restored, None) is None
    state = store.initial_manifest_state(KEY)
    assert state.remaining == 0 and state.acknowledged == 1


def test_resurrected_initial_row_contradictory_release_stays_blocked(env):
    guest, _spool, executor, store = env
    path = "/data/logs/access.log.1"
    _import_initial_released(guest, executor, store, path, b"alpha\nbeta\n")
    _legacy_purge_initial_sources(store)
    entry, blob = _released_initial_capture(store, path)
    contradictory = replace(hi._identity(entry), size=entry["size"] + 1)
    _resurrect_initial_row(store, path, identity=contradictory)

    snapshots = executor.snapshot_calls
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[], sleep=lambda _s: None,
        )
    assert result.failed is True
    assert result.covered_files == []
    assert server.requests == []
    assert executor.snapshot_calls == snapshots  # released bytes are never read
    assert any("released capture" in warning for warning in result.warnings)

    blocked = store.source(KEY, blob.source_id)
    assert blocked is not None
    assert blocked.acknowledged is False
    assert blocked.digest is None
    assert sources.SourceProvenance.parse(blocked.provenance).complete is False
    assert store.initial_manifest_state(KEY).remaining == 1


def test_resurrected_initial_row_unreleased_capture_is_not_an_ack_proof(env):
    guest, spool, executor, store = env
    path = "/data/logs/access.log.1"
    log = _write(guest, path, b"alpha\nbeta\n")
    wire = _wire(guest, path)
    with LokiServer(script=[(400, None)], default=400) as server:
        first = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert first.failed is True
    pending = store.pending_batch(KEY)
    assert pending is not None
    assert store.discard_pending_batch(KEY, pending.batch_id) is True

    record = next(item for item in store.sources(KEY) if item.path == path)
    assert record.acknowledged is False
    intent = store.capture_intent(KEY)
    assert intent is not None
    blob = store.captured_blob(KEY, intent.capture_id, record.blob_path)
    assert blob is not None and blob.captured and not blob.released

    # The source and its still-unreleased spool bytes are both gone: only an
    # actual read could acknowledge it, so the row must stay unresolved.
    log.unlink()
    spool_capture = Path(spool) / intent.capture_id
    for child in spool_capture.rglob("*"):
        if child.is_file():
            child.unlink()
    snapshots = executor.snapshot_calls
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[], sleep=lambda _s: None,
        )
    assert result.failed is True
    assert result.covered_files == []
    assert server.requests == []
    assert executor.snapshot_calls > snapshots  # a real read was attempted
    unchanged = store.source(KEY, record.source_id)
    assert unchanged is not None
    assert unchanged.acknowledged is False
    assert unchanged.digest is None
    assert sources.SourceProvenance.parse(unchanged.provenance).complete is False
    assert store.initial_manifest_state(KEY).remaining == 1


@pytest.mark.parametrize("resurrected", [False, True])
@pytest.mark.parametrize("mutation", ["grown", "replaced"])
def test_purged_initial_source_present_live_file_is_read_from_live_bytes(
    env, mutation, resurrected
):
    guest, _spool, executor, store = env
    path = "/data/logs/access.log.1"
    original = b"alpha\nbeta\n"
    first_record = _import_initial_released(guest, executor, store, path, original)
    old_digest = first_record.digest
    _legacy_purge_initial_sources(store)
    if resurrected:
        _resurrect_initial_row(store, path)
    else:
        assert store.sources(KEY) == []

    log = guest / path.lstrip("/")
    if mutation == "grown":
        before = os.stat(log)
        with log.open("ab") as handle:
            handle.write(b"gamma\n")
        after = os.stat(log)
        assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
        current = original + b"gamma\n"
    else:
        before = os.stat(log)
        replacement = log.with_name(log.name + ".tmp")
        replacement.write_bytes(b"replacement\ndata\n")
        os.replace(replacement, log)
        after = os.stat(log)
        assert (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
        current = b"replacement\ndata\n"
    wire = _wire(guest, path)
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[wire], sleep=lambda _s: None,
        )
    assert result.failed is False and result.pending is False
    assert server.requests
    assert _reconstruct(_iter_entries(server)) == current
    assert _reconstruct(_iter_entries(server)) == log.read_bytes()

    complete_records = [
        item for item in store.sources(KEY)
        if item.path == path and sources.is_prefix_complete(item)
    ]
    assert len(complete_records) == 1
    record = complete_records[0]
    assert record.acknowledged is True
    assert record.digest == hashlib.sha256(current).hexdigest()
    assert record.digest != old_digest
    assert {entry["path"] for entry in result.covered_files} == {path}
    if resurrected and mutation == "replaced":
        # The absent original identity only restored its historical ACK; the
        # replacement is archived as its own generation.
        original_row = store.source(KEY, hi.base_source_id("npm", "application", path))
        assert original_row is not None
        assert original_row.acknowledged is True
        assert original_row.digest is None
        assert sources.is_prefix_complete(original_row) is False
    assert store.initial_manifest_state(KEY).remaining == 0


def test_stale_pending_never_reads_released_initial_blob(env):
    guest, _spool, executor, store = env
    path = "/data/logs/access.log.1"
    record = _import_initial_released(guest, executor, store, path, b"alpha\n")
    store.save_pending_batch(
        KEY,
        "stale-released",
        b'{"streams":[]}',
        [
            ProgressDelta(
                source_id=record.source_id,
                decoded_offset=record.decoded_offset,
                line_number=record.line_number or 1,
                fragment_index=record.fragment_index,
                stream_ts_ns=1,
                acknowledged=True,
                digest=record.digest,
            )
        ],
        created_ns=1,
    )
    snapshots = executor.snapshot_calls
    with LokiServer() as server:
        result = hi.import_guest_logs(
            executor, _settings(server.url), store, KEY, name="npm-ct",
            files=[_wire(guest, path)], sleep=lambda _s: None,
        )
    assert result.failed is True
    assert executor.snapshot_calls == snapshots  # no released-blob read
    assert server.requests == []
    assert store.pending_batch(KEY) is not None  # exact stale body retained
