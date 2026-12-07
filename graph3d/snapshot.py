# Generic, concurrency-safe multi-file snapshot publisher.
#
# This is a reusable primitive, not a graph3d-specific export format: it knows
# nothing about nodes, edges, or communities. Any producer that needs to
# publish a *coherent* set of named files - graph.json + GRAPH_REPORT.md +
# .graph3d_analysis.json here, or a legacy HP11D nodes/edges/meta/slices/
# inventory + rendered HTML bundle from an external adapter - can call
# publish_bundle() instead of inventing its own ad hoc multi-file write
# sequence. graph3d's own export/report/analysis writers remain free to keep
# writing their individual flat files directly (unchanged, proven code paths);
# this module adds a shared identity (generation id + bundle hash + manifest)
# on top, and is the one mechanism offered to external callers so a duplicate,
# parallel publisher implementation is never needed.
#
# What this is NOT: a cross-file filesystem transaction. The immutable
# generation directory + manifest.json + atomically-swapped current.json
# pointer is the durable, atomically-visible unit of truth. The flat
# compatibility copies written directly under output_dir (for legacy direct
# readers that only know how to open "graph3d-out/graph.json") are each
# written with their own atomic temp-write + os.replace, which is a
# best-effort per-file guarantee - not an all-or-nothing group commit. Callers
# that need a single atomically-visible multi-file view should read the
# generation directory pointed to by current.json, not the flat mirror.
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

_STATE_DIRNAME = ".graph3d"
_GENERATIONS_DIRNAME = "generations"
_CURRENT_FILENAME = "current.json"
_MANIFEST_FILENAME = "manifest.json"
_LOCK_FILENAME = "bundle.lock"
_LOCK_ACQUIRE_TIMEOUT_S = 30.0

# Sentinel distinguishing "expected_files has no entry for this path" from an
# explicit expected_files[path] = None (which asserts the path is absent).
# Never equal to any real value a caller could pass.
_NOT_PROVIDED = object()

# Manifest/current-pointer keys publish_bundle itself always sets. extra_manifest
# cannot override these - see publish_bundle's extra_manifest parameter.
_RESERVED_MANIFEST_KEYS = frozenset({"generation_id", "bundle_hash", "published_at", "files", "previous_generation"})


class SnapshotConcurrencyError(RuntimeError):
    """Raised when a publish_bundle() compare-and-swap guard fails.

    Covers three distinct checks, all evaluated under the same bundle lock
    before any write happens:
      - expected_current_hash does not match the actual current generation
        (or expected_current_hash="" but a generation already exists).
      - an expected_files[path] assertion does not match that path's actual
        current on-disk state.
      - a flat file publish_bundle previously published itself (recorded in
        the previous generation's manifest) has drifted - its current
        on-disk hash no longer matches what was recorded - and the caller
        did not explicitly acknowledge that exact drifted state via
        expected_files.

    In every case this signals that another writer (another graph3d process,
    an external adapter such as a PowerShell HP11D inventory pass driving its
    own thin publisher wrapper, or a human hand-edit) changed output_dir
    since this caller last observed it. publish_bundle raises BEFORE writing
    anything, so a failed call never partially mutates output_dir. The caller
    decides whether to retry against the new current state, merge, adopt via
    expected_files, or abort - this module never guesses on the caller's
    behalf.
    """


@dataclass(frozen=True)
class PublishResult:
    """Outcome of a successful publish_bundle() call."""

    generation_id: str
    bundle_hash: str
    output_dir: Path
    generation_dir: Path
    files_written: tuple[str, ...]
    flat_files_written: tuple[str, ...]
    previous_generation_id: "str | None"
    stale_flat_files_removed: tuple[str, ...] = ()


@dataclass(frozen=True)
class PublicationBaseline:
    current_hash: str
    expected_files: "dict[str, str | None]"


def capture_publication_baseline(
    output_dir: "str | Path", filenames: tuple[str, ...]
) -> PublicationBaseline:
    """Capture before reading inputs; managed-file drift remains protected."""
    root = Path(output_dir).resolve()
    current = read_current_generation(root)
    managed = set(current["files"]) if current else set()
    expected = {
        name: _file_sha256_or_none(root / _normalize_filename(name))
        for name in filenames if name not in managed
    }
    return PublicationBaseline(current["bundle_hash"] if current else "", expected)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _to_bytes(content: "str | bytes", name: str) -> bytes:
    if isinstance(content, bytes):
        return content
    if isinstance(content, str):
        return content.encode("utf-8")
    raise TypeError(
        f"publish_bundle: content for {name!r} must be str or bytes, got {type(content).__name__}"
    )


def _normalize_filename(name: str) -> str:
    rel = Path(name)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise ValueError(
            f"publish_bundle: unsafe or empty filename {name!r} - must be a non-empty "
            f"relative path with no '..' components"
        )
    return rel.as_posix()


def _bundle_hash(file_hashes: dict) -> str:
    # Deterministic regardless of dict insertion order.
    canonical = json.dumps(file_hashes, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return _sha256_bytes(canonical.encode("utf-8"))


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    try:
        with open(tmp, "wb") as f:  # nosec
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)  # atomic replace on both POSIX and Windows (same volume)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _file_sha256_or_none(path: Path) -> "str | None":
    """SHA256 hex digest of path's current on-disk content, or None if absent/unreadable."""
    try:
        if not path.is_file():
            return None
        return _sha256_bytes(path.read_bytes())
    except OSError:
        return None


@contextlib.contextmanager
def _bundle_lock(output_dir: Path, *, timeout: float = _LOCK_ACQUIRE_TIMEOUT_S):
    """Cross-process, cross-platform exclusive lock scoped to output_dir/.graph3d/bundle.lock.

    publish_bundle() holds this for its entire read-validate-write sequence so
    expected_current_hash, expected_files, and the owned-file drift check all
    observe one consistent snapshot of output_dir, and no second writer -
    another graph3d process, or an external adapter such as a PowerShell-
    driven HP11D inventory pass sharing this output_dir through its own thin
    publish_bundle()-based wrapper - can write in between this caller's
    validation and its own write. Uses msvcrt record locking on Windows,
    fcntl.flock on POSIX; both release automatically if the holding process
    dies (including a hard kill), so no stale-lock cleanup is ever needed.

    Raises TimeoutError if the lock cannot be acquired within `timeout`
    seconds - a different failure mode than SnapshotConcurrencyError: it
    means another writer is still busy, not that this caller's CAS
    assumptions were stale.
    """
    state_dir = output_dir / _STATE_DIRNAME
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / _LOCK_FILENAME
    deadline = time.monotonic() + timeout
    fh = open(lock_path, "a+b")  # nosec - local advisory lock file, not sensitive content
    try:
        if sys.platform == "win32":
            import msvcrt

            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"publish_bundle: could not acquire {lock_path} within {timeout}s - "
                            f"another writer appears to be holding it"
                        )
                    time.sleep(0.05)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"publish_bundle: could not acquire {lock_path} within {timeout}s - "
                            f"another writer appears to be holding it"
                        )
                    time.sleep(0.05)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def read_current_generation(output_dir: "str | Path") -> "dict | None":
    """Return the current.json pointer contents, or None if nothing has been published yet.

    Shape: {"generation_id": str, "bundle_hash": str, "published_at": float,
    "files": [filename, ...]}. A caller that wants to CAS-protect its own
    future publish_bundle() call reads bundle_hash from here (or keeps the
    bundle_hash from its own prior PublishResult) and passes it as
    expected_current_hash next time.
    """
    current_path = Path(output_dir) / _STATE_DIRNAME / _CURRENT_FILENAME
    if not current_path.exists():
        return None
    try:
        return json.loads(current_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_generation_manifest(output_dir: "str | Path", generation_id: str) -> "dict | None":
    """Return manifest.json contents for a specific generation_id, or None if absent."""
    manifest_path = Path(output_dir) / _STATE_DIRNAME / _GENERATIONS_DIRNAME / generation_id / _MANIFEST_FILENAME
    if not manifest_path.exists():
        return None
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def publish_bundle(
    output_dir: "str | Path",
    files: "dict[str, str | bytes]",
    *,
    expected_current_hash: "str | None" = None,
    expected_files: "dict[str, str | None] | None" = None,
    write_flat_files: bool = True,
    clean_stale_flat_files: bool = True,
    extra_manifest: "dict | None" = None,
) -> PublishResult:
    """Publish a named set of files as one immutable, atomically-visible generation.

    output_dir: directory that will hold a hidden .graph3d/ state folder
        (generations/<id>/ + current.json + bundle.lock) plus, by default,
        flat compatibility copies of every file written directly under
        output_dir.
    files: mapping of relative filename -> content (str is encoded UTF-8,
        bytes is used as-is). Filenames must be simple relative paths with no
        ".." components and no leading "/" or drive letter.
    expected_current_hash: optional compare-and-swap guard, checked against
        whatever generation is currently active while this call holds the
        bundle lock (see below) - a stale value raises
        SnapshotConcurrencyError before any write happens.
            * None (default): no aggregate CAS check - publish unconditionally.
            * "" (empty string): assert that NO generation has been published
              to output_dir yet (read_current_generation() is None). Use this
              when a caller believes it is the first writer; if a second,
              independent "first writer" races it, only one can hold the
              lock first and see current still absent - the other observes a
              generation that now exists and raises, instead of both
              silently publishing and one clobbering the other's
              current.json pointer.
            * any other string: must equal the actual current bundle_hash
              (the original, pre-existing CAS behavior).
    expected_files: optional per-file compare-and-swap guard, checked
        alongside expected_current_hash while this call holds the bundle
        lock, before any write happens. Keys are relative flat filenames
        under output_dir (same namespace as `files`, but may name any path,
        including ones not part of this call's `files`); values are the
        SHA256 hex digest the caller expects that flat file to currently
        have, or None to assert the path does not currently exist. A
        mismatch raises SnapshotConcurrencyError. This is the mechanism for a
        deliberate, explicit caller contract around adopting pre-existing
        content that publish_bundle has no ownership history for - e.g. an
        HP11D adapter superseding legacy graph.json/sidecar files written by
        a raw, non-publish_bundle writer supplies their current real hashes
        here (proving it has accounted for exactly what is there), while
        passing expected_files={"wiki.html": None} for a brand new file that
        must not already exist. It is also the sanctioned way to explicitly
        acknowledge and accept an owned-file drift (next paragraph).
    write_flat_files: also mirror every file directly under output_dir (each
        via its own atomic temp-write + replace) for legacy direct readers
        that only know the flat path, not the generation scheme.
    clean_stale_flat_files: when True (default) and a previous generation
        existed, flat files that were present in the PREVIOUS generation's
        manifest but are absent from this call's `files` are removed from
        output_dir. The removal set comes only from the previous generation's
        recorded filename list - files never published through this
        mechanism (i.e. user- or other-tool-authored files that happen to
        live in output_dir) are never touched, even if clean_stale_flat_files
        is True and write_flat_files is True.
    extra_manifest: optional additional JSON-serializable metadata merged
        into manifest.json, e.g. {"source": "hp11d-inventory"}. Keys that
        collide with the fields publish_bundle itself sets (generation_id,
        bundle_hash, published_at, files, previous_generation) are ignored
        from extra_manifest - those fields are never caller-overridable.

    Owned-file drift protection (automatic, when write_flat_files=True - no
    parameter needed to enable it): before overwriting (a path in `files`) or
    stale-removing (a path dropped from `files`, with clean_stale_flat_files
    still True) any flat file that publish_bundle itself previously wrote -
    i.e. the path appears in the PREVIOUS generation's manifest - this call
    re-hashes that path's CURRENT on-disk content and compares it to the hash
    manifest.json recorded for it. A mismatch means something other than
    publish_bundle modified a file this mechanism owns (a human hand-edit, or
    an uncoordinated external writer) since the last publish, so that content
    must not be silently destroyed: publish_bundle raises
    SnapshotConcurrencyError before any write happens, unless expected_files
    explicitly supplies that exact path with its current (drifted) hash,
    acknowledging and deliberately accepting the drift. The protection is
    specifically against clobbering content that EXISTS with unexpected
    bytes: a previously-owned path that is already ABSENT (deleted by
    anything, for any reason, before this call observes it) has no currently-
    existing content to protect and is exempt from this check entirely - a
    caller is always free to (re)write or no-op-remove a path nothing is
    presently occupying. This is what lets a self-healing republish (e.g.
    regenerating a sidecar file that went missing) proceed without a
    separate adoption step. A path with NO previous-manifest entry (never
    owned by a prior publish_bundle call - this includes every path on the
    very first-ever call for a given output_dir) is likewise never subject to
    this automatic check, so upgrading an existing graph3d-out/ directory
    that predates this mechanism to a publish_bundle-authoritative writer
    needs no special migration step; deliberately adopting pre-existing,
    never-owned legacy content under informed consent is exactly what the
    explicit expected_files contract above is for.

    All checks above (expected_current_hash, expected_files, and owned-file
    drift) run while this call holds an exclusive, cross-process bundle lock
    on output_dir/.graph3d/bundle.lock (see _bundle_lock), so another
    publish_bundle caller sharing the same output_dir cannot write in
    between this call's validation and its own write.

    Returns a PublishResult. Raises SnapshotConcurrencyError on any failed
    CAS/drift check (nothing is written in that case). Raises ValueError for
    an empty `files` mapping or an unsafe/invalid filename (in `files` or
    `expected_files`), before any write or lock acquisition happens. Raises
    TimeoutError if the bundle lock cannot be acquired. A mid-write OSError
    leaves the previous current.json pointer untouched - current.json is
    only flipped, atomically, after every generation file and every flat file
    has been written successfully, so a failed publish never leaves
    current.json pointing at a partially written generation.
    """
    out_dir = Path(output_dir)
    if not files:
        raise ValueError("publish_bundle: files must be a non-empty mapping")

    normalized: dict[str, bytes] = {}
    for name, content in files.items():
        safe_name = _normalize_filename(name)
        normalized[safe_name] = _to_bytes(content, name)

    normalized_expected_files: dict[str, "str | None"] = {}
    if expected_files:
        for name, expected_hash in expected_files.items():
            safe_name = _normalize_filename(name)
            if expected_hash is not None and not isinstance(expected_hash, str):
                raise TypeError(
                    f"publish_bundle: expected_files[{name!r}] must be a SHA256 hex string or "
                    f"None, got {type(expected_hash).__name__}"
                )
            normalized_expected_files[safe_name] = expected_hash

    with _bundle_lock(out_dir):
        # --- All validation happens here, under the lock, before any write. ---
        current = read_current_generation(out_dir)
        current_hash = current.get("bundle_hash") if current else None

        if expected_current_hash is not None:
            if expected_current_hash == "":
                if current is not None:
                    raise SnapshotConcurrencyError(
                        f"publish_bundle({out_dir}): expected_current_hash='' asserts no "
                        f"generation has been published yet, but generation "
                        f"{current.get('generation_id')!r} (bundle_hash={current_hash!r}) already "
                        f"exists. Another writer published first - call read_current_generation() "
                        f"and retry against the real current state, or abort."
                    )
            elif expected_current_hash != current_hash:
                raise SnapshotConcurrencyError(
                    f"publish_bundle({out_dir}): expected_current_hash={expected_current_hash!r} "
                    f"but the actual current generation hash is {current_hash!r}. Another writer "
                    f"published a newer generation since this value was read - call "
                    f"read_current_generation() again and retry, merge, or abort."
                )

        for rel_name, expected_hash in normalized_expected_files.items():
            actual_hash = _file_sha256_or_none(out_dir / rel_name)
            if actual_hash != expected_hash:
                raise SnapshotConcurrencyError(
                    f"publish_bundle({out_dir}): expected_files[{rel_name!r}]={expected_hash!r} "
                    f"but the actual current on-disk state is {actual_hash!r} "
                    f"({'present' if actual_hash else 'absent'}). Re-read the current content and "
                    f"retry with a matching assertion, or abort."
                )

        if write_flat_files and current:
            prev_manifest = read_generation_manifest(out_dir, current["generation_id"])
            previous_manifest_hashes = (
                {name: info["sha256"] for name, info in (prev_manifest.get("files") or {}).items()}
                if prev_manifest
                else {}
            )
            if previous_manifest_hashes:
                protection_candidates = set(normalized.keys()) & set(previous_manifest_hashes)
                if clean_stale_flat_files:
                    protection_candidates |= set(previous_manifest_hashes) - set(normalized.keys())
                for rel_name in sorted(protection_candidates):
                    owned_hash = previous_manifest_hashes[rel_name]
                    actual_hash = _file_sha256_or_none(out_dir / rel_name)
                    if actual_hash == owned_hash:
                        continue  # unchanged since our last publish - safe to proceed
                    if actual_hash is None:
                        # Already absent: there is no currently-existing content to
                        # silently clobber. A prior external deletion (by anything -
                        # a human, git clean, a lost/crashed partial write) is an
                        # already-irreversible fact by the time this call observes
                        # it; recreating (write_flat_files) or no-op-removing
                        # (already gone) an absent owned path destroys nothing that
                        # is present right now. This also lets a caller's own
                        # self-healing republish (e.g. regenerating a sidecar that
                        # went missing) proceed without a separate adoption step -
                        # the protection this mechanism provides is specifically
                        # against overwriting/removing content that EXISTS with
                        # unexpected bytes, not against ever recreating a path once
                        # something else has deleted it.
                        continue
                    if normalized_expected_files.get(rel_name, _NOT_PROVIDED) == actual_hash:
                        continue  # caller explicitly acknowledged this exact drifted state
                    raise SnapshotConcurrencyError(
                        f"publish_bundle({out_dir}): owned flat file {rel_name!r} was published "
                        f"with hash {owned_hash!r} but its current on-disk content hashes to "
                        f"{actual_hash!r} instead - it was modified by something other than "
                        f"publish_bundle since the last publish, so it will not be silently "
                        f"overwritten or cleaned up. Pass expected_files={{{rel_name!r}: "
                        f"{actual_hash!r}}} to explicitly adopt/accept this state, or investigate "
                        f"the external modification first."
                    )

        # --- Validation passed - perform the actual write sequence. ---
        file_hashes = {name: _sha256_bytes(data) for name, data in normalized.items()}
        bundle_hash = _bundle_hash(file_hashes)
        timestamp_ms = time.time_ns() // 1_000_000
        generation_id = f"{timestamp_ms:013d}-{bundle_hash[:12]}"

        state_dir = out_dir / _STATE_DIRNAME
        gen_dir = state_dir / _GENERATIONS_DIRNAME / generation_id

        # Write every file into the new immutable generation directory first.
        for name, data in normalized.items():
            _atomic_write_bytes(gen_dir / name, data)

        published_at = time.time()
        manifest = {
            "generation_id": generation_id,
            "bundle_hash": bundle_hash,
            "published_at": published_at,
            "files": {name: {"sha256": h, "size": len(normalized[name])} for name, h in file_hashes.items()},
            "previous_generation": current.get("generation_id") if current else None,
        }
        if extra_manifest:
            for key, value in extra_manifest.items():
                if key not in _RESERVED_MANIFEST_KEYS:
                    manifest[key] = value
        _atomic_write_bytes(
            gen_dir / _MANIFEST_FILENAME,
            json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8"),
        )

        flat_written: tuple[str, ...] = ()
        stale_removed: tuple[str, ...] = ()
        if write_flat_files:
            for name, data in normalized.items():
                _atomic_write_bytes(out_dir / name, data)
            flat_written = tuple(sorted(normalized.keys()))

            if clean_stale_flat_files and current:
                previous_files = set(current.get("files") or [])
                stale_names = previous_files - set(normalized.keys())
                removed = []
                for name in sorted(stale_names):
                    target = out_dir / name
                    try:
                        if target.is_file():
                            target.unlink()
                            removed.append(name)
                    except OSError:
                        pass  # best-effort cleanup only; never fail the publish over this
                stale_removed = tuple(removed)

        # Flip the current pointer LAST, atomically, only once every generation
        # file and every flat file above has already landed successfully.
        current_payload = {
            "generation_id": generation_id,
            "bundle_hash": bundle_hash,
            "published_at": published_at,
            "files": sorted(normalized.keys()),
        }
        _atomic_write_bytes(
            state_dir / _CURRENT_FILENAME,
            json.dumps(current_payload, indent=2, ensure_ascii=False).encode("utf-8"),
        )

        return PublishResult(
            generation_id=generation_id,
            bundle_hash=bundle_hash,
            output_dir=out_dir,
            generation_dir=gen_dir,
            files_written=tuple(sorted(normalized.keys())),
            flat_files_written=flat_written,
            previous_generation_id=(current.get("generation_id") if current else None),
            stale_flat_files_removed=stale_removed,
        )
