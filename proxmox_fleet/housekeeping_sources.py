"""Durable source provenance and current-coverage invariants for log import.

This module is the single home for the *identity* slice of the acknowledged
log-housekeeping feature:

* :class:`SourceProvenance` -- the typed, tolerant view over a source's durable
  provenance JSON (frozen-prefix completion, generation, lineage);
* :class:`CurrentCoverage` -- complete archive coverage of a source's *current*
  identity, the only prune authorisation produced for a guest file;
* the pure predicates that decide whether two probes are the same logical
  generation, whether an immutable frozen prefix is complete, and which
  predecessor a compression successor may reuse.

It owns no transport, HTTP, checkpoint *mutation* or pruning policy: the
importer orchestrates upload/capture and the parent policy decides deletion.
Parsing keeps the exact persisted provenance keys (there is no second success
column) and stays tolerant of missing/foreign keys.
"""
from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, replace
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from proxmox_fleet.housekeeping_checkpoint import SourceRecord
from proxmox_fleet.housekeeping_io import NPM_ARCHIVE_RE, PBS_API_ARCHIVE_RE

__all__ = [
    "CurrentCoverage",
    "SourceProvenance",
    "current_coverage",
    "current_log_name",
    "identity_compatible",
    "is_prefix_complete",
    "lineage_predecessor",
    "logical_identity",
    "next_generation",
    "plain_numeric_rotation",
    "prefix_complete_for_current",
    "same_generation",
    "same_logical_source",
]

# Plain ``.log.N`` names only: no timestamped or compressed rotation may join
# the recovery path that forks a new generation without a terminal prune proof.
_NPM_NUMERIC_RE = re.compile(r"\A.+\.log\.\d+\Z")
_PBS_API_NUMERIC_RE = re.compile(r"\A(?:access|auth)\.log\.\d+\Z")
_PBS_API_LOG_RE = re.compile(r"\A(access|auth)\.log(?:\.\d+)?\Z")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class SourceProvenance:
    """Typed view over a source's durable provenance JSON.

    The recorded keys are the existing provenance keys (there is no second
    success column): ``complete``/``complete_size`` are the immutable
    frozen-prefix completion, ``blob_sha256``/``blob_decoded_bytes`` record the
    frozen bytes that were acknowledged, and ``active_at_capture``/``generation``
    preserve logical identity across appends, renames and replacement
    generations.  Parsing is tolerant of missing/foreign keys.
    """

    canonical_path: str = ""
    profile: str = ""
    log_kind: str = ""
    active_at_capture: bool = False
    generation: int = 1
    complete: bool = False
    complete_size: int = 0
    capture_id: Optional[str] = None
    raw_sha256: Optional[str] = None
    decoded_sha256: Optional[str] = None
    decoded_bytes: int = 0
    blob_sha256: Optional[str] = None
    blob_decoded_bytes: Optional[int] = None
    lineage_of: Optional[str] = None
    verified_raw_size: int = 0
    coverage_conflict: bool = False

    @classmethod
    def parse(cls, raw: Optional[Mapping[str, Any]]) -> "SourceProvenance":
        if not isinstance(raw, Mapping):
            return cls()

        def _nonneg(name: str, default: int) -> int:
            value = raw.get(name, default)
            return value if _is_int(value) and value >= 0 else default

        def _text(name: str) -> Optional[str]:
            value = raw.get(name)
            return value if isinstance(value, str) and value else None

        return cls(
            canonical_path=str(raw.get("canonical_path") or ""),
            profile=str(raw.get("profile") or ""),
            log_kind=str(raw.get("log_kind") or ""),
            active_at_capture=raw.get("active_at_capture") is True,
            generation=max(_nonneg("generation", 1), 1),
            complete=raw.get("complete") is True,
            complete_size=_nonneg("complete_size", 0),
            capture_id=_text("capture_id"),
            raw_sha256=_text("raw_sha256"),
            decoded_sha256=_text("decoded_sha256"),
            decoded_bytes=_nonneg("decoded_bytes", 0),
            blob_sha256=_text("blob_sha256"),
            blob_decoded_bytes=(
                None if raw.get("blob_decoded_bytes") is None else _nonneg("blob_decoded_bytes", 0)
            ),
            lineage_of=_text("lineage_of"),
            verified_raw_size=_nonneg("verified_raw_size", 0),
            coverage_conflict=raw.get("coverage_conflict") is True,
        )

    @classmethod
    def fresh(cls, wire: Dict[str, Any], capture_id: Optional[str], *, generation: int = 1) -> "SourceProvenance":
        return cls(
            canonical_path=str(wire["path"]),
            profile=str(wire["profile"]),
            log_kind=str(wire["log_kind"]),
            active_at_capture=bool(wire["is_active"]),
            generation=max(int(generation), 1),
            capture_id=capture_id,
        )

    def as_dict(self) -> Dict[str, Any]:
        return {
            "canonical_path": self.canonical_path,
            "profile": self.profile,
            "log_kind": self.log_kind,
            "active_at_capture": self.active_at_capture,
            "generation": self.generation,
            "complete": self.complete,
            "complete_size": self.complete_size,
            "capture_id": self.capture_id,
            "raw_sha256": self.raw_sha256,
            "decoded_sha256": self.decoded_sha256,
            "decoded_bytes": self.decoded_bytes,
            "blob_sha256": self.blob_sha256,
            "blob_decoded_bytes": self.blob_decoded_bytes,
            "lineage_of": self.lineage_of,
            "verified_raw_size": self.verified_raw_size,
            "coverage_conflict": self.coverage_conflict,
        }

    def with_completion(
        self,
        *,
        size: int,
        raw_sha256: str,
        decoded_sha256: Optional[str],
        decoded_bytes: int,
        frozen: bool,
        lineage: Optional[str] = None,
    ) -> "SourceProvenance":
        """Record that the immutable frozen prefix is fully acknowledged."""
        return replace(
            self,
            complete=True,
            complete_size=max(int(size), 0),
            raw_sha256=raw_sha256,
            decoded_sha256=decoded_sha256,
            decoded_bytes=max(int(decoded_bytes), 0),
            blob_sha256=raw_sha256 if frozen else self.blob_sha256,
            blob_decoded_bytes=max(int(decoded_bytes), 0) if frozen else self.blob_decoded_bytes,
            lineage_of=lineage if lineage is not None else self.lineage_of,
            # The complete raw digest is the newly verified prefix; carrying an
            # older verified length would split the durable (size, digest) pair.
            verified_raw_size=max(int(size), 0),
        )

    def with_verification(self, *, verified_raw_size: int, conflict: bool) -> "SourceProvenance":
        return replace(
            self,
            verified_raw_size=max(int(verified_raw_size), 0),
            coverage_conflict=conflict,
        )


@dataclass(frozen=True)
class CurrentCoverage:
    """Complete acknowledged archive coverage of a source's *current* identity.

    This is the only prune authorisation produced for a guest file.  The wire
    keeps the current probe's exact identity (device/inode/size/mtime) so a
    consumer can cross-check it against the durable source record before
    deleting.
    """

    wire: Dict[str, Any]
    source_id: str
    sha256: str
    provenance_path: str

    def to_wire(self) -> Dict[str, Any]:
        entry = dict(self.wire)
        entry["sha256"] = self.sha256
        entry["source_id"] = self.source_id
        entry["provenance_path"] = self.provenance_path
        return entry


def current_log_name(profile: str, log_kind: str, path: str) -> bool:
    """True when *path* names a live/current log that native rotation owns.

    NPM application logs and the PBS access/auth logs are written in place and
    only become archive inputs once rotation renames them, so a current name is
    never prune-eligible even when no writer currently holds an fd.  The archive
    regexes are the same ones the retention policy uses.
    """
    name = posixpath.basename(path)
    if profile == "npm" and log_kind == "application":
        return NPM_ARCHIVE_RE.match(name) is None
    if profile == "pbs" and log_kind == "api":
        return PBS_API_ARCHIVE_RE.match(name) is None
    return False


def _plain_log_path(path: str) -> str:
    for suffix in (".gz", ".zst", ".zstd"):
        if path.endswith(suffix):
            return path[:-len(suffix)]
    return path


def logical_identity(profile: str, log_kind: str, path: str) -> Optional[str]:
    """Filename identity: a PBS task UPID, PBS API stream or NPM rotation family.

    Filesystem inode reuse never joins distinct tasks, PBS access/auth streams or
    NPM streams. Numeric, timestamped and compressed rotations retain their
    directory and base ``.log`` name, so proxy-host-3 and proxy-host-5 (or
    ``api/access.log`` and ``api/auth.log``, or two API directories) cannot share
    coverage. Other kinds have no filename-embedded identity and return ``None``.
    """
    plain = _plain_log_path(path)
    if profile == "pbs" and log_kind == "task":
        return posixpath.basename(plain)
    if profile == "pbs" and log_kind == "api":
        # Archive names are ``access.log.N``/``auth.log.N``; the current stream
        # name is the same base. Keep the observed parent so the log directory
        # is part of the identity, not just the basename.
        match = _PBS_API_LOG_RE.match(posixpath.basename(plain))
        if match is not None:
            return posixpath.join(posixpath.dirname(plain), f"{match.group(1)}.log")
        return None
    if profile == "npm" and log_kind == "application":
        if plain.endswith(".log") or NPM_ARCHIVE_RE.match(posixpath.basename(plain)):
            return plain[:plain.rfind(".log") + len(".log")]
    return None


def plain_numeric_rotation(profile: str, log_kind: str, path: str) -> bool:
    """True for a plain (uncompressed, untimestamped) numeric rotation name.

    Only NPM application logs and PBS API ``access``/``auth`` logs use native
    numeric rotation. Timestamped NPM archives, compressed names and current
    live names are excluded; callers still check the probe's ``is_active`` and
    ``current_log_name`` before treating the file as a closed rotation.
    """
    name = posixpath.basename(path)
    if profile == "npm" and log_kind == "application":
        return _NPM_NUMERIC_RE.match(name) is not None
    if profile == "pbs" and log_kind == "api":
        return _PBS_API_NUMERIC_RE.match(name) is not None
    return False


def same_logical_source(profile: str, log_kind: str, path_a: str, path_b: str) -> bool:
    """True unless *path_a* carries an identity that *path_b* does not share.

    Numeric rotations and appends stay in the same family; distinct NPM streams,
    PBS task UPIDs and PBS API access/auth streams (or the same stream name in
    different directories) cannot inherit each other's records. Once an NPM
    file has a timestamped archive name, only compression may change that name.
    """
    identified = logical_identity(profile, log_kind, path_a)
    if identified is None:
        return True
    if identified != logical_identity(profile, log_kind, path_b):
        return False
    plain = _plain_log_path(path_a)
    if profile == "npm" and log_kind == "application" and plain.startswith(identified + "-"):
        # Timestamped names identify immutable rotations, unlike numeric names
        # that shift during native rotation. Their freed inodes may be reused
        # by later rotations of the very same stream.
        return plain == _plain_log_path(path_b)
    return True


def identity_compatible(record: SourceRecord, wire: Optional[Dict[str, Any]]) -> bool:
    """True when *wire* may belong to *record*'s logical source.

    Uses the record's *canonical* path from its durable provenance as well as
    its observed path. This preserves an original task/archive identity even
    after a buggy reassignment, and pins a captured live stream to its first
    timestamped rotation once that rename has been observed.
    """
    if wire is None:
        return True
    if record.profile != wire["profile"] or record.log_kind != wire["log_kind"]:
        return False
    canonical = SourceProvenance.parse(record.provenance).canonical_path or record.path
    path = str(wire["path"])
    return (
        same_logical_source(record.profile, record.log_kind, canonical, path)
        and same_logical_source(record.profile, record.log_kind, record.path, path)
    )


def current_coverage(
    record: Optional[SourceRecord], wire: Optional[Dict[str, Any]]
) -> Optional[CurrentCoverage]:
    """Prune authorisation iff the *current* identity is fully archived.

    Returns ``None`` unless the durable source is acknowledged with a digest,
    the immutable frozen prefix is complete, the current device/inode and size
    still match the probe, and the file is neither active, a current live log
    name, nor PBS task-index/control state.  A frozen-prefix acknowledgement on
    top of a grown (or renamed) live file never authorises deletion.
    """
    if record is None or wire is None or record.digest is None or not record.acknowledged:
        return None
    if record.log_kind == "task_index" or record.is_active:
        return None
    if current_log_name(record.profile, record.log_kind, record.path):
        return None
    if not prefix_complete_for_current(record, wire):
        return None
    return CurrentCoverage(
        wire=wire,
        source_id=record.source_id,
        sha256=record.digest,
        provenance_path=record.path,
    )


def is_prefix_complete(record: Optional[SourceRecord]) -> bool:
    """True when *record* has an acknowledged digest over a complete prefix."""
    if record is None or record.digest is None:
        return False
    return SourceProvenance.parse(record.provenance).complete


def next_generation(existing_ids: Sequence[str], base: str) -> Tuple[str, int]:
    """Next ``<base>.gN`` source id and generation for a replaced identity."""
    highest = 1
    prefix = f"{base}.g"
    for source_id in existing_ids:
        if source_id.startswith(prefix) and source_id[len(prefix):].isdigit():
            highest = max(highest, int(source_id[len(prefix):]))
    generation = highest + 1
    return f"{base}.g{generation}", generation


def same_generation(
    record: SourceRecord, wire: Optional[Dict[str, Any]],
    current_paths: Mapping[str, Tuple[int, int]],
) -> bool:
    """True when *wire* is the same logical source (rename or append), not a reset."""
    if wire is None:
        return True
    if not identity_compatible(record, wire):
        return False
    if wire["compression"] != record.compression:
        return False
    if (record.device, record.inode) != (wire["device"], wire["inode"]):
        return False
    if record.size == wire["size"] and record.mtime_ns == wire["mtime_ns"]:
        return True
    # A recreated live pathname does not mean its former inode stayed there.
    renamed = (
        record.path != wire["path"]
        and current_paths.get(record.path) != (record.device, record.inode)
    )
    if wire["compression"] == "plain" and wire["size"] > record.size and (record.path == wire["path"] or renamed):
        return True
    return False


def prefix_complete_for_current(record: SourceRecord, wire: Optional[Dict[str, Any]]) -> bool:
    """True when the acknowledged immutable prefix equals the current file.

    Uses only the typed provenance view: the frozen-prefix completion
    (``complete``/``complete_size``) must match the current identity's size, so a
    frozen prefix on a grown live file is never treated as complete.
    """
    if wire is None or not identity_compatible(record, wire) or not is_prefix_complete(record):
        return False
    provenance = SourceProvenance.parse(record.provenance)
    if (record.device, record.inode) != (wire["device"], wire["inode"]):
        return False
    return provenance.complete_size == wire["size"]


def lineage_predecessor(records: Sequence[SourceRecord], wire: Dict[str, Any]) -> Optional[SourceRecord]:
    """A plain predecessor in this rotation family; coverage is checked at use."""
    if wire["compression"] not in ("gzip", "zstd"):
        return None
    path = wire["path"]
    predecessor_path = _plain_log_path(path)
    if predecessor_path == path:
        return None
    candidates = (
        record for record in records
        if record.path == predecessor_path
        and record.profile == wire["profile"]
        and record.log_kind == wire["log_kind"]
        and record.compression == "plain"
    )
    return max(
        candidates,
        key=lambda record: (
            SourceProvenance.parse(record.provenance).generation, record.updated_ns,
        ),
        default=None,
    )
