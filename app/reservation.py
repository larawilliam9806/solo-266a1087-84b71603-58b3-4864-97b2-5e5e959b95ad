"""Emergency disk-space reservation for a log volume.

The service only manages files it creates itself inside one dedicated
directory on the configured log volume.  It never deletes or modifies other
files on the volume.

A reservation consists of *ready* files whose real disk usage
(``st_blocks * 512``) is the reserved amount.  A top-up allocates a new file
only for the current shortfall.  Allocation happens without the main state
lock held, so a concurrent release always completes even while an allocation
is blocked in the kernel.

Crash/restart behaviour is encoded in the file-name prefixes:

* ``gsb-reserve-ready-*.reserve``    completed reservations, restored on start
* ``gsb-reserve-pending-*.reserve``  incomplete top-ups, removed on start
"""

from __future__ import annotations

import errno
import os
import stat
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

BLOCK_UNIT_BYTES = 512
READY_PREFIX = "gsb-reserve-ready-"
PENDING_PREFIX = "gsb-reserve-pending-"
RESERVE_SUFFIX = ".reserve"
MAX_ALLOCATION_ATTEMPTS = 4
# Ownership marker written into every file this service creates.  Files with a
# colliding name but without this marker are never counted, released, or
# removed: the service only manages files it created itself.
FILE_MAGIC = b"GSB-EMERGENCY-RESERVATION-V1\n"

DEFAULT_VOLUME_ENV_NAMES = (
    "RESERVATION_VOLUME",
    "EMERGENCY_RESERVE_VOLUME",
    "RESERVE_VOLUME",
    "LOG_VOLUME",
    "DEMO_MOUNTPOINT",
)
DEFAULT_DIRECTORY_ENV_NAMES = (
    "RESERVATION_DIR",
    "RESERVATION_DIRECTORY",
    "EMERGENCY_RESERVE_DIR",
    "EMERGENCY_RESERVE_DIRECTORY",
    "RESERVE_DIR",
    "RESERVE_DIRECTORY",
)
DEFAULT_VOLUME = "/var/log/demo"
DEFAULT_DIRECTORY_NAME = ".emergency-reserve"

_STATUS_ACTIONS = {
    "status",
    "state",
    "query",
    "info",
    "ready",
    "usage",
    "get",
    "show",
    "capacity",
    "available",
    "查询",
    "状态",
}
_RELEASE_ACTIONS = {
    "release",
    "free",
    "clear",
    "purge",
    "deallocate",
    "unreserve",
    "drop",
    "delete",
    "释放",
    "清空",
}
_TOPUP_ACTIONS = {
    "topup",
    "top-up",
    "top_up",
    "replenish",
    "fill",
    "reserve",
    "allocate",
    "grow",
    "extend",
    "increase",
    "add",
    "补足",
    "预留",
    "增加到",
}


class ReservationError(Exception):
    """API-facing reservation error."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass
class ReadyFile:
    name: str
    path: str
    allocated_bytes: int
    allocated_blocks_512: int
    logical_size_bytes: int
    created_at: str
    creation_epoch: int
    topup_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "file_name": self.name,
            "allocated_bytes": self.allocated_bytes,
            "bytes": self.allocated_bytes,
            "allocated_blocks_512": self.allocated_blocks_512,
            "logical_size_bytes": self.logical_size_bytes,
            "created_at": self.created_at,
            "creation_epoch": self.creation_epoch,
            "topup_id": self.topup_id,
            "ready": True,
        }


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass
class ReservationManager:
    """State for one (log volume, dedicated directory) pair."""

    volume: str
    directory: str
    ready: dict[str, ReadyFile] = field(default_factory=dict)
    # Bumped by every release.  A top-up remembers the generation it started
    # in and must not promote its new blocks if a release happened meanwhile.
    epoch: int = 0
    initialized: bool = False
    lock: threading.RLock = field(default_factory=threading.RLock)
    # Serialises allocation/promotion between concurrent top-ups only.  The
    # release path deliberately never takes this lock, so it can always finish
    # while an allocation is blocked waiting for disk space.
    topup_lock: threading.Lock = field(default_factory=threading.Lock)

    # ------------------------------------------------------------------
    # Initialisation and restart recovery
    # ------------------------------------------------------------------
    def _make_directory(self) -> None:
        try:
            os.makedirs(self.directory, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise ReservationError(
                500,
                "reservation_directory_unavailable",
                f"无法创建应急预留专用目录 {self.directory}：{exc}",
                {"volume": self.volume, "directory": self.directory, "error": str(exc)},
            ) from exc
        try:
            st = os.stat(self.directory)
        except OSError as exc:
            raise ReservationError(
                500,
                "reservation_directory_unavailable",
                f"无法读取应急预留专用目录 {self.directory}：{exc}",
                {"volume": self.volume, "directory": self.directory, "error": str(exc)},
            ) from exc
        if not stat.S_ISDIR(st.st_mode):
            raise ReservationError(
                500,
                "reservation_directory_unavailable",
                f"应急预留路径不是目录：{self.directory}",
                {"volume": self.volume, "directory": self.directory},
            )

    @staticmethod
    def _regular_stat(entry: os.DirEntry[str]) -> os.stat_result | None:
        """Return lstat data only when the entry is a regular file.

        Symlinks and directories are ignored, so a foreign entry with a
        colliding name can never be counted or removed.
        """
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            return None
        return st if stat.S_ISREG(st.st_mode) else None

    @staticmethod
    def _has_ownership_marker(path: str) -> bool:
        try:
            with open(path, "rb") as handle:
                return handle.read(len(FILE_MAGIC)) == FILE_MAGIC
        except OSError:
            return False

    def _fsync_directory(self) -> None:
        try:
            fd = os.open(self.directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _entries(self) -> list[os.DirEntry[str]]:
        try:
            with os.scandir(self.directory) as scanner:
                return list(scanner)
        except OSError as exc:
            raise ReservationError(
                500,
                "reservation_directory_unreadable",
                f"无法读取应急预留专用目录 {self.directory}：{exc}",
                {"volume": self.volume, "directory": self.directory, "error": str(exc)},
            ) from exc

    def _cleanup_pending_locked(self) -> list[str]:
        removed: list[str] = []
        for entry in self._entries():
            if not entry.name.startswith(PENDING_PREFIX):
                continue
            if self._regular_stat(entry) is None:
                continue
            # Pending files are, by construction, this service's incomplete
            # top-ups (the dedicated directory is only written by it).  A
            # crash may have happened before the marker was durable, so remove
            # them by prefix rather than requiring the marker.
            try:
                os.unlink(entry.path)
                removed.append(entry.name)
            except FileNotFoundError:
                continue
            except OSError:
                # Best effort: pending files are never counted as ready, so a
                # permission problem cannot silently inflate the reservation.
                continue
        if removed:
            self._fsync_directory()
        return removed

    @staticmethod
    def _created_at_from_stat(st: os.stat_result) -> str:
        try:
            return (
                datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z")
            )
        except (OverflowError, OSError, ValueError):
            return iso_now()

    def _restore_ready_locked(self) -> None:
        self.ready.clear()
        for entry in self._entries():
            if not entry.name.startswith(READY_PREFIX):
                continue
            st = self._regular_stat(entry)
            if st is None:
                continue
            if not self._has_ownership_marker(entry.path):
                # Do not count a foreign file that happens to share the name
                # prefix, and do not delete it on a later release.
                continue
            blocks = int(st.st_blocks)
            self.ready[entry.name] = ReadyFile(
                name=entry.name,
                path=entry.path,
                allocated_bytes=blocks * BLOCK_UNIT_BYTES,
                allocated_blocks_512=blocks,
                logical_size_bytes=int(st.st_size),
                created_at=self._created_at_from_stat(st),
                creation_epoch=0,
            )

    def _ensure_initialized_locked(self) -> None:
        if self.initialized and os.path.isdir(self.directory):
            return
        self._make_directory()
        # Every pending file is an incomplete top-up from a previous process
        # generation.  Remove it before restoring the ready reservation.
        self._cleanup_pending_locked()
        self._restore_ready_locked()
        self.initialized = True

    def initialize(self) -> "ReservationManager":
        """Create the directory, drop incomplete top-ups, restore ready files."""
        with self.lock:
            self._ensure_initialized_locked()
        return self

    def recover(self) -> dict[str, Any]:
        """Re-run startup recovery on the existing directory.

        Ready files on disk become the reservation and pending files (top-ups
        that never completed) are removed.  Useful after an external process
        generation touched the same dedicated directory.
        """
        with self.lock:
            self._make_directory()
            removed = self._cleanup_pending_locked()
            self._restore_ready_locked()
            self.initialized = True
            statement = self._statement_locked()
        return {
            **statement,
            "recovered": True,
            "removed_pending_files": removed,
            "message": (
                f"已恢复 {statement['ready_file_count']} 个就绪预留文件、"
                f"清理 {len(removed)} 个未完成补足文件。"
            ),
        }

    restart = recover
    reinitialize = recover

    # ------------------------------------------------------------------
    # State helpers (caller holds self.lock)
    # ------------------------------------------------------------------
    def _refresh_ready_locked(self) -> None:
        for name, record in list(self.ready.items()):
            try:
                st = os.stat(record.path, follow_symlinks=False)
            except FileNotFoundError:
                del self.ready[name]
                continue
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                del self.ready[name]
                continue
            record.allocated_blocks_512 = int(st.st_blocks)
            record.allocated_bytes = record.allocated_blocks_512 * BLOCK_UNIT_BYTES
            record.logical_size_bytes = int(st.st_size)

    def _rescan_ready_locked(self) -> None:
        """Make in-memory state match the dedicated directory exactly.

        Only the service's own ready-prefixed regular files are considered.
        This also picks up ready files restored by another process generation
        without needing a restart of this object.
        """
        seen: dict[str, ReadyFile] = {}
        for entry in self._entries():
            if not entry.name.startswith(READY_PREFIX):
                continue
            st = self._regular_stat(entry)
            if st is None:
                continue
            if not self._has_ownership_marker(entry.path):
                continue
            blocks = int(st.st_blocks)
            previous = self.ready.get(entry.name)
            seen[entry.name] = ReadyFile(
                name=entry.name,
                path=entry.path,
                allocated_bytes=blocks * BLOCK_UNIT_BYTES,
                allocated_blocks_512=blocks,
                logical_size_bytes=int(st.st_size),
                created_at=previous.created_at if previous else self._created_at_from_stat(st),
                creation_epoch=previous.creation_epoch if previous else 0,
                topup_id=previous.topup_id if previous else self._topup_id_from_name(entry.name),
            )
        self.ready = seen

    @staticmethod
    def _topup_id_from_name(name: str) -> str | None:
        if not name.startswith(READY_PREFIX):
            return None
        middle = name[len(READY_PREFIX) :]
        if middle.endswith(RESERVE_SUFFIX):
            middle = middle[: -len(RESERVE_SUFFIX)]
        return middle.split("-", 1)[0] or None

    def _ready_bytes_locked(self) -> int:
        return sum(record.allocated_bytes for record in self.ready.values())

    def _ready_blocks_locked(self) -> int:
        return sum(record.allocated_blocks_512 for record in self.ready.values())

    def _filesystem_locked(self) -> dict[str, Any]:
        try:
            vfs = os.statvfs(self.directory)
        except OSError:
            try:
                vfs = os.statvfs(self.volume)
            except OSError as exc:
                raise ReservationError(
                    500,
                    "volume_unreadable",
                    f"无法读取日志卷 {self.volume} 的可用空间：{exc}",
                    {"volume": self.volume, "error": str(exc)},
                ) from exc

        fragment = int(vfs.f_frsize or vfs.f_bsize or 1)
        total = int(vfs.f_blocks) * fragment
        free = int(vfs.f_bfree) * fragment
        available = int(vfs.f_bavail) * fragment
        return {
            "fragment_size_bytes": fragment,
            "block_size_bytes": int(vfs.f_bsize),
            "total_bytes": total,
            "free_bytes": free,
            "available_bytes": available,
            "available_to_unprivileged_bytes": available,
            "used_bytes": max(0, total - free),
            "disk_usage": {
                "total": total,
                "used": max(0, total - free),
                # shutil.disk_usage() reports f_bavail as free.
                "free": available,
            },
        }

    def _statement_locked(self) -> dict[str, Any]:
        self._refresh_ready_locked()
        filesystem = self._filesystem_locked()
        ready_bytes = self._ready_bytes_locked()
        ready_blocks = self._ready_blocks_locked()
        files = [record.to_dict() for record in sorted(self.ready.values(), key=lambda item: item.name)]
        statement = {
            "volume": self.volume,
            "mountpoint": self.volume,
            "volume_path": self.volume,
            "log_volume": self.volume,
            "directory": self.directory,
            "reservation_directory": self.directory,
            "reservation_dir": self.directory,
            "reserved_bytes": ready_bytes,
            "ready_reserved_bytes": ready_bytes,
            "reserved_ready_bytes": ready_bytes,
            "ready_bytes": ready_bytes,
            "reservation_bytes": ready_bytes,
            "ready_reservation_bytes": ready_bytes,
            "reserved_blocks_512": ready_blocks,
            "ready_reserved_blocks_512": ready_blocks,
            "ready_file_count": len(self.ready),
            "files": files,
            "block_unit_bytes": BLOCK_UNIT_BYTES,
            "allocation_measure": "st_blocks*512",
            "measured_by": "st_blocks*512",
            "generation": self.epoch,
            "epoch": self.epoch,
            "status": "ok",
            "ok": True,
            **filesystem,
            "volume_available_bytes": filesystem["available_bytes"],
            "volume_free_bytes": filesystem["free_bytes"],
            "disk_available_bytes": filesystem["available_bytes"],
            "available_space_bytes": filesystem["available_bytes"],
            "available_disk_bytes": filesystem["available_bytes"],
            "usable_bytes": filesystem["available_bytes"],
            "free_disk_bytes": filesystem["free_bytes"],
            "free_space_bytes": filesystem["available_bytes"],
        }
        statement["reservation"] = {
            "ready_bytes": ready_bytes,
            "reserved_bytes": ready_bytes,
            "blocks_512": ready_blocks,
            "file_count": len(self.ready),
            "directory": self.directory,
        }
        statement["volume_status"] = {
            "path": self.volume,
            "available_bytes": filesystem["available_bytes"],
            "free_bytes": filesystem["free_bytes"],
            "total_bytes": filesystem["total_bytes"],
        }
        statement["disk"] = {
            "volume": self.volume,
            "available_bytes": filesystem["available_bytes"],
            "free_bytes": filesystem["free_bytes"],
            "total_bytes": filesystem["total_bytes"],
            "used_bytes": filesystem["used_bytes"],
        }
        return statement

    def _available_bytes(self) -> int:
        return int(self._filesystem_locked()["available_bytes"])

    # ------------------------------------------------------------------
    # Allocation
    # ------------------------------------------------------------------
    @staticmethod
    def _write_zero_blocks(fd: int, length: int) -> None:
        chunk = b"\0" * (1024 * 1024)
        remaining = length
        while remaining > 0:
            piece = chunk if remaining >= len(chunk) else chunk[:remaining]
            written = os.write(fd, piece)
            if written <= 0:
                raise OSError(errno.ENOSPC, "short write while allocating reservation")
            remaining -= written

    def _allocate_pending_file(self, gap_bytes: int) -> tuple[str, int, int]:
        """Allocate a real, non-sparse file of at least ``gap_bytes``.

        Returns ``(path, allocated_bytes, logical_size_bytes)`` using the real
        block count reported by the kernel.  On any failure the partial file
        is removed and already-ready reservation files are left untouched.
        """
        token = uuid.uuid4().hex
        path = os.path.join(self.directory, f"{PENDING_PREFIX}{token}{RESERVE_SUFFIX}")
        target_size = max(int(gap_bytes), len(FILE_MAGIC))
        fd = -1
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            # Ownership marker lives in the first bytes of the reservation
            # file itself, so the allocated size still reflects the space.
            written = 0
            while written < len(FILE_MAGIC):
                written += os.write(fd, FILE_MAGIC[written:])
            allocated = False
            try:
                os.posix_fallocate(fd, 0, target_size)
                allocated = True
            except OSError as exc:
                unsupported = {
                    getattr(errno, "EOPNOTSUPP", errno.EINVAL),
                    getattr(errno, "ENOSYS", errno.EINVAL),
                    getattr(errno, "ENOTSUP", errno.EINVAL),
                    errno.EINVAL,
                }
                if exc.errno not in unsupported:
                    raise
            if not allocated:
                # Filesystems without fallocate: write real zeroes so the
                # blocks are actually allocated rather than sparse.  Start
                # after the marker so the final file size is target_size and
                # no block is freed by the following truncate.
                self._write_zero_blocks(fd, target_size - len(FILE_MAGIC))
            try:
                os.ftruncate(fd, target_size)
            except OSError:
                pass
            os.fsync(fd)
            st = os.fstat(fd)
            allocated_bytes = int(st.st_blocks) * BLOCK_UNIT_BYTES
            logical_size = int(st.st_size)
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            fd = -1
            try:
                os.unlink(path)
            except OSError:
                pass
            raise ReservationError(
                507,
                "reservation_allocation_failed",
                (
                    f"应急预留补足失败，无法在 {self.directory} 分配 {gap_bytes} 字节；"
                    "已有预留保持不变。"
                ),
                {
                    "volume": self.volume,
                    "directory": self.directory,
                    "requested_bytes": gap_bytes,
                    "error": str(exc),
                    "errno": exc.errno,
                },
            ) from exc
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

        if gap_bytes > 0 and allocated_bytes <= 0:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise ReservationError(
                507,
                "reservation_allocation_failed",
                (
                    "应急预留补足失败：文件系统未实际分配磁盘块；"
                    f"已有预留保持不变。目录：{self.directory}"
                ),
                {
                    "volume": self.volume,
                    "directory": self.directory,
                    "requested_bytes": gap_bytes,
                },
            )
        # Guarantee the caller always gets at least the requested amount, even
        # on filesystems whose block granularity rounds oddly.
        if allocated_bytes < gap_bytes:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise ReservationError(
                507,
                "reservation_allocation_short",
                (
                    f"应急预留补足失败：仅分配 {allocated_bytes} 字节，"
                    f"未达到请求的 {gap_bytes} 字节；已有预留保持不变。"
                ),
                {
                    "volume": self.volume,
                    "directory": self.directory,
                    "requested_bytes": gap_bytes,
                    "allocated_bytes": allocated_bytes,
                },
            )
        return path, allocated_bytes, logical_size

    # ------------------------------------------------------------------
    # Public operations
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self.lock:
            self._ensure_initialized_locked()
            self._rescan_ready_locked()
            return self._statement_locked()

    def topup(
        self,
        target_bytes: int | None = None,
        *,
        delta_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Top the ready reservation up to ``target_bytes``.

        Only the shortfall is allocated.  A failed allocation leaves the
        existing ready reservation untouched.  If a release begins while an
        allocation is in progress, the newly allocated blocks are returned and
        never become part of the reservation.
        """
        with self.topup_lock:
            with self.lock:
                self._ensure_initialized_locked()
                # Base the shortfall on what is actually on disk, including
                # ready files left by a previous process generation.
                self._rescan_ready_locked()
                before_bytes = self._ready_bytes_locked()
                if target_bytes is None:
                    target = before_bytes + int(delta_bytes or 0)
                else:
                    target = int(target_bytes)
                if target < 0:
                    raise ReservationError(
                        422,
                        "invalid_target_bytes",
                        "预留容量必须是非负整数",
                        {"target_bytes": target_bytes, "delta_bytes": delta_bytes},
                    )
                epoch = self.epoch
                topup_id = uuid.uuid4().hex
                gap = max(0, target - before_bytes)
                available_before = self._available_bytes()

            if gap <= 0:
                with self.lock:
                    result = self._statement_locked()
                return {
                    **result,
                    "status": "ok",
                    "ok": True,
                    "topup_id": topup_id,
                    "target_bytes": target,
                    "requested_target_bytes": target,
                    "capacity_bytes": target,
                    "shortfall_bytes": 0,
                    "requested_bytes": 0,
                    "newly_allocated_bytes": 0,
                    "newly_reserved_bytes": 0,
                    "allocated_bytes": 0,
                    "added_bytes": 0,
                    "reserved_before_bytes": before_bytes,
                    "reserved_after_bytes": result["ready_reserved_bytes"],
                    "available_before_bytes": available_before,
                    "target_reached": True,
                    "discarded_due_to_release": False,
                    "discarded": False,
                    "returned_bytes": 0,
                    "message": "当前已就绪的应急预留已达到目标容量，无需补足。",
                }

            allocated_total = 0
            released_during_topup = False
            remaining = gap
            attempts = 0
            # Allocate everything into pending files first.  Nothing in the
            # ready reservation is changed until the whole shortfall has been
            # allocated, so a failed allocation cannot alter existing space.
            pending: list[tuple[str, int, int]] = []
            try:
                while remaining > 0 and attempts < MAX_ALLOCATION_ATTEMPTS:
                    attempts += 1
                    temp_path, allocated_bytes, logical_size = self._allocate_pending_file(remaining)
                    pending.append((temp_path, allocated_bytes, logical_size))
                    allocated_total += allocated_bytes
                    remaining = gap - allocated_total
            except ReservationError:
                for temp_path, _bytes, _size in pending:
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass
                if pending:
                    self._fsync_directory()
                raise
            except OSError as exc:
                # Defensive: an unexpected raw OS error from the allocator
                # must not change the existing ready reservation either.
                for temp_path, _bytes, _size in pending:
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass
                if pending:
                    self._fsync_directory()
                raise ReservationError(
                    507,
                    "reservation_allocation_failed",
                    "应急预留补足失败；已有预留保持不变。",
                    {
                        "volume": self.volume,
                        "directory": self.directory,
                        "requested_bytes": gap,
                        "error": str(exc),
                        "errno": exc.errno,
                    },
                ) from exc

            with self.lock:
                if epoch != self.epoch:
                    # A release started before this allocation completed.  The
                    # new blocks must never increase the reservation; return
                    # every one of them.
                    released_during_topup = True
                    for temp_path, _bytes, _size in pending:
                        try:
                            os.unlink(temp_path)
                        except FileNotFoundError:
                            pass
                        except OSError:
                            # Still pending-prefixed, so it is never counted;
                            # restart cleanup will remove it.
                            pass
                    self._fsync_directory()
                    pending.clear()

                for index, (temp_path, allocated_bytes, logical_size) in enumerate(pending, start=1):
                    ready_name = f"{READY_PREFIX}{topup_id}-{index}{RESERVE_SUFFIX}"
                    ready_path = os.path.join(self.directory, ready_name)
                    try:
                        os.replace(temp_path, ready_path)
                    except OSError as exc:
                        # Promotion failed after allocation succeeded.  Roll
                        # back this top-up's already-promoted files so the
                        # reservation remains exactly as it was before the
                        # failed call; never leave a half-applied top-up.
                        for name in [f"{READY_PREFIX}{topup_id}-{n}{RESERVE_SUFFIX}" for n in range(1, index)]:
                            record = self.ready.pop(name, None)
                            if record is not None:
                                try:
                                    os.unlink(record.path)
                                except OSError:
                                    pass
                        try:
                            os.unlink(temp_path)
                        except OSError:
                            pass
                        for leftover_path, _bytes, _size in pending[index:]:
                            try:
                                os.unlink(leftover_path)
                            except OSError:
                                pass
                        self._fsync_directory()
                        raise ReservationError(
                            500,
                            "reservation_promotion_failed",
                            f"应急预留已分配但无法标记为就绪：{exc}；已有预留保持不变。",
                            {
                                "volume": self.volume,
                                "directory": self.directory,
                                "requested_bytes": gap,
                                "error": str(exc),
                            },
                        ) from exc

                    self.ready[ready_name] = ReadyFile(
                        name=ready_name,
                        path=ready_path,
                        allocated_bytes=allocated_bytes,
                        allocated_blocks_512=allocated_bytes // BLOCK_UNIT_BYTES,
                        logical_size_bytes=logical_size,
                        created_at=iso_now(),
                        creation_epoch=epoch,
                        topup_id=topup_id,
                    )
                if pending:
                    self._fsync_directory()

                result = self._statement_locked()
                after_bytes = result["ready_reserved_bytes"]
                response: dict[str, Any] = {
                    **result,
                    "status": "discarded" if released_during_topup else "ok",
                    "ok": True,
                    "topup_id": topup_id,
                    "target_bytes": target,
                    "requested_target_bytes": target,
                    "capacity_bytes": target,
                    "shortfall_bytes": gap,
                    "requested_bytes": gap,
                    "newly_allocated_bytes": 0 if released_during_topup else allocated_total,
                    "newly_reserved_bytes": 0 if released_during_topup else allocated_total,
                    "allocated_bytes": 0 if released_during_topup else allocated_total,
                    "added_bytes": 0 if released_during_topup else allocated_total,
                    "allocated_new_bytes": 0 if released_during_topup else allocated_total,
                    "reserved_before_bytes": before_bytes,
                    "reserved_after_bytes": after_bytes,
                    "ready_reserved_after_bytes": after_bytes,
                    "available_before_bytes": available_before,
                    "available_after_bytes": result["available_bytes"],
                    "target_reached": after_bytes >= target,
                    "discarded_due_to_release": released_during_topup,
                    "discarded": released_during_topup,
                    "returned_bytes": allocated_total if released_during_topup else 0,
                    "generation": self.epoch,
                    "epoch": self.epoch,
                    "attempts": attempts,
                }
                if released_during_topup:
                    response["message"] = (
                        "本次补足开始后已发生释放，新分配的块不再计入预留并已全部归还。"
                    )
                else:
                    response["message"] = (
                        f"应急预留已补足 {allocated_total} 字节"
                        f"（按 st_blocks×512 实际分配块计量），"
                        f"当前已就绪 {after_bytes} 字节。"
                    )
                return response

    def release(self) -> dict[str, Any]:
        """Remove every ready reservation file and return actually freed bytes."""
        with self.lock:
            self._ensure_initialized_locked()
            # Release everything ready that is actually on disk, including
            # files restored from a previous process generation.
            self._rescan_ready_locked()
            # Bumping the generation first invalidates any top-up that read an
            # older generation.  A blocked allocation holds no lock here, so
            # this call never waits for disk allocation to finish.
            self.epoch += 1
            before_bytes = self._ready_bytes_locked()
            before_blocks = self._ready_blocks_locked()
            available_before = self._available_bytes()
            released_bytes = 0
            released_blocks = 0
            released_files: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []

            for name, record in sorted(self.ready.items(), key=lambda item: item[0]):
                try:
                    st = os.stat(record.path, follow_symlinks=False)
                except FileNotFoundError:
                    st = None
                except OSError as exc:
                    errors.append({"name": name, "path": record.path, "error": str(exc)})
                    continue
                if st is not None and not stat.S_ISREG(st.st_mode):
                    # Never delete a non-regular entry, even under our prefix.
                    errors.append(
                        {
                            "name": name,
                            "path": record.path,
                            "error": "not a regular file; left untouched",
                        }
                    )
                    continue

                actual_blocks = int(st.st_blocks) if st is not None else 0
                actual_bytes = actual_blocks * BLOCK_UNIT_BYTES
                try:
                    os.unlink(record.path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    errors.append({"name": name, "path": record.path, "error": str(exc)})
                    continue

                released_bytes += actual_bytes
                released_blocks += actual_blocks
                released_files.append(
                    {
                        "name": name,
                        "path": record.path,
                        "released_bytes": actual_bytes,
                        "released_blocks_512": actual_blocks,
                    }
                )

            self.ready.clear()
            self._fsync_directory()
            result = self._statement_locked()
            response: dict[str, Any] = {
                **result,
                "status": "released",
                "ok": not errors,
                "released_bytes": released_bytes,
                "released_reserved_bytes": released_bytes,
                "released_ready_bytes": released_bytes,
                "actual_released_bytes": released_bytes,
                "freed_bytes": released_bytes,
                "released_blocks_512": released_blocks,
                "released_file_count": len(released_files),
                "released_files": released_files,
                "reserved_before_bytes": before_bytes,
                "reserved_before_blocks_512": before_blocks,
                "reserved_after_bytes": result["ready_reserved_bytes"],
                "available_before_bytes": available_before,
                "available_after_bytes": result["available_bytes"],
                "generation": self.epoch,
                "epoch": self.epoch,
                "errors": errors,
                "message": (
                    f"已释放 {released_bytes} 字节应急预留"
                    f"（按 st_blocks×512 实际分配块计量）；"
                    f"当前已就绪预留 {result['ready_reserved_bytes']} 字节。"
                ),
            }
            return response

    def perform(
        self,
        action: str,
        *,
        target_bytes: int | None = None,
        delta_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Dispatch ``status`` / ``topup`` / ``release`` (with aliases)."""
        normalized = (action or "").strip().lower()
        if normalized in _STATUS_ACTIONS:
            return self.status()
        if normalized in _RELEASE_ACTIONS:
            return self.release()
        if normalized in _TOPUP_ACTIONS:
            if target_bytes is None and delta_bytes is None:
                raise ReservationError(
                    422,
                    "missing_target_bytes",
                    "请提供要补足到的目标容量 target_bytes（或增量 delta_bytes / additional_bytes）。",
                    {"volume": self.volume, "directory": self.directory},
                )
            return self.topup(target_bytes, delta_bytes=delta_bytes)
        raise ReservationError(
            422,
            "invalid_action",
            f"未知的应急预留操作：{action!r}；支持 status、topup、release。",
            {"action": action},
        )


# ----------------------------------------------------------------------
# Request parsing / manager registry
# ----------------------------------------------------------------------
def _first(mapping: Any, keys: tuple[str, ...]) -> Any:
    if not hasattr(mapping, "get"):
        return None
    for key in keys:
        try:
            value = mapping.get(key)
        except Exception:
            continue
        if value is not None and value != "":
            return value
    return None


def _env_first(names: tuple[str, ...]) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


def _to_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise ReservationError(422, f"invalid_{field_name}", f"{field_name} 必须是整数")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise ReservationError(422, f"invalid_{field_name}", f"{field_name} 必须是整数")
    if isinstance(value, str):
        text = value.strip().replace("_", "").replace(",", "")
        lowered = text.lower()
        units = (
            ("gib", 1024**3),
            ("gb", 1024**3),
            ("g", 1024**3),
            ("mib", 1024**2),
            ("mb", 1024**2),
            ("m", 1024**2),
            ("kib", 1024),
            ("kb", 1024),
            ("k", 1024),
            ("bytes", 1),
            ("byte", 1),
            ("b", 1),
        )
        for suffix, multiplier in units:
            if lowered.endswith(suffix):
                number_text = lowered[: -len(suffix)].strip()
                if not number_text:
                    break
                try:
                    number = float(number_text)
                except ValueError:
                    break
                return int(number * multiplier)
        try:
            return int(lowered, 10)
        except ValueError:
            pass
    raise ReservationError(
        422,
        f"invalid_{field_name}",
        f"{field_name} 必须是整数字节数",
        {field_name: value},
    )


def _to_mib(value: Any, field_name: str) -> int:
    multiplier = 1024 * 1024
    if isinstance(value, str):
        text = value.strip().lower()
        for suffix in ("mib", "mb", "m"):
            if text.endswith(suffix):
                text = text[: -len(suffix)].strip()
                break
        try:
            number = float(text)
        except ValueError as exc:
            raise ReservationError(
                422, f"invalid_{field_name}", f"{field_name} 必须是数字（MiB）", {field_name: value}
            ) from exc
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
    else:
        raise ReservationError(
            422, f"invalid_{field_name}", f"{field_name} 必须是数字（MiB）", {field_name: value}
        )
    return int(number * multiplier)


def parse_request(body: Any, query: Any | None = None) -> dict[str, Any]:
    body = body if isinstance(body, dict) else {}
    query = query if hasattr(query, "get") else {}

    def first(*keys: str) -> Any:
        for source in (body, query):
            value = _first(source, tuple(keys))
            if value is not None:
                return value
        return None

    raw_action = first(
        "action",
        "operation",
        "op",
        "command",
        "cmd",
        "mode",
        "request",
        "do",
        "操作",
    )
    action = str(raw_action).strip().lower() if raw_action is not None else None
    if action in {"", "none", "default", "auto"}:
        action = None

    volume = first(
        "volume",
        "volume_path",
        "volumePath",
        "log_volume",
        "logVolume",
        "mountpoint",
        "mount_point",
        "mountPoint",
        "mount_path",
        "mountPath",
        "path",
        "disk",
        "日志卷",
        "卷",
    )
    if volume is None:
        volume = _env_first(DEFAULT_VOLUME_ENV_NAMES) or DEFAULT_VOLUME

    directory = first(
        "reservation_directory",
        "reservation_dir",
        "reservationDirectory",
        "reservation_path",
        "reservationPath",
        "reserve_directory",
        "reserve_dir",
        "reserve_path",
        "reserveDir",
        "reservePath",
        "dedicated_directory",
        "dedicated_dir",
        "subdir",
        "subdirectory",
        "dir",
        "directory",
        "预留目录",
        "专用目录",
    )
    if directory is None:
        directory = _env_first(DEFAULT_DIRECTORY_ENV_NAMES)
    if directory is None:
        directory = DEFAULT_DIRECTORY_NAME

    raw_target = first(
        "target_bytes",
        "targetBytes",
        "target_capacity_bytes",
        "targetCapacityBytes",
        "capacity_bytes",
        "capacityBytes",
        "reserve_to_bytes",
        "reserveToBytes",
        "reserve_to",
        "top_up_to_bytes",
        "topup_to_bytes",
        "reserve_bytes",
        "reserved_bytes",
        "desired_bytes",
        "required_bytes",
        "size_bytes",
        "bytes",
        "amount_bytes",
        "amount",
        "target",
        "capacity",
        "size",
        "目标容量",
        "目标字节",
        "容量",
        "预留字节",
    )
    raw_target_mib = first(
        "target_mib", "targetMiB", "target_mb", "targetMB", "capacity_mib", "capacity_mb"
    )
    raw_delta = first(
        "delta_bytes",
        "deltaBytes",
        "additional_bytes",
        "additionalBytes",
        "extra_bytes",
        "add_bytes",
        "addBytes",
        "increment_bytes",
        "incrementBytes",
        "grow_bytes",
        "growBytes",
        "topup_bytes",
        "top_up_bytes",
        "increase_bytes",
        "增量",
    )
    raw_delta_mib = first(
        "delta_mib", "deltaMiB", "delta_mb", "additional_mib", "additional_mb"
    )

    target_bytes: int | None = None
    delta_bytes: int | None = None
    if raw_target is not None:
        target_bytes = _to_int(raw_target, "target_bytes")
    elif raw_target_mib is not None:
        target_bytes = _to_mib(raw_target_mib, "target_mib")
    if raw_delta is not None:
        delta_bytes = _to_int(raw_delta, "delta_bytes")
    elif raw_delta_mib is not None:
        delta_bytes = _to_mib(raw_delta_mib, "delta_mib")

    if action is None:
        release_flag = first("release", "clear", "purge", "free")
        if isinstance(release_flag, bool) and release_flag:
            action = "release"
        elif isinstance(release_flag, str) and release_flag.strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
            "释放",
        }:
            action = "release"
        elif target_bytes is not None or delta_bytes is not None:
            action = "topup"

    return {
        "volume": str(volume),
        "directory": str(directory),
        "action": action,
        "target_bytes": target_bytes,
        "delta_bytes": delta_bytes,
    }


_MANAGERS_LOCK = threading.Lock()
_MANAGERS: dict[tuple[str, str], ReservationManager] = {}


def resolve_paths(volume: str, directory: str) -> tuple[str, str]:
    """Resolve and validate the volume plus its dedicated reservation dir."""
    volume_real = os.path.realpath(os.path.abspath(os.path.expanduser(str(volume))))
    try:
        st = os.stat(volume_real)
    except FileNotFoundError as exc:
        raise ReservationError(
            404,
            "volume_not_found",
            f"日志卷不存在或当前容器不可见：{volume}",
            {"volume": volume},
        ) from exc
    except OSError as exc:
        raise ReservationError(
            400,
            "volume_unreadable",
            f"无法访问日志卷 {volume}：{exc}",
            {"volume": volume, "error": str(exc)},
        ) from exc
    if not stat.S_ISDIR(st.st_mode):
        raise ReservationError(
            400,
            "volume_not_directory",
            f"日志卷必须是目录：{volume}",
            {"volume": volume},
        )

    if not directory:
        raise ReservationError(
            400,
            "invalid_reservation_directory",
            "请提供日志卷上的专用预留目录名。",
            {"volume": volume},
        )
    if os.path.isabs(directory):
        directory_real = os.path.realpath(os.path.abspath(os.path.expanduser(directory)))
    else:
        if any(part == ".." for part in directory.split(os.sep)):
            raise ReservationError(
                400,
                "invalid_reservation_directory",
                "专用预留目录必须是日志卷内的相对路径，且不能包含 ..。",
                {"volume": volume, "directory": directory},
            )
        directory_real = os.path.realpath(os.path.join(volume_real, directory))

    try:
        common = os.path.commonpath([volume_real, directory_real])
    except ValueError:
        common = ""
    if common != volume_real:
        raise ReservationError(
            400,
            "invalid_reservation_directory",
            "专用预留目录必须位于指定日志卷内。",
            {"volume": volume, "directory": directory},
        )
    if directory_real == volume_real:
        raise ReservationError(
            400,
            "invalid_reservation_directory",
            "专用预留目录不能是日志卷根目录本身。",
            {"volume": volume, "directory": directory},
        )
    return volume_real, directory_real


def get_manager(volume: str, directory: str) -> ReservationManager:
    volume_real, directory_real = resolve_paths(volume, directory)
    key = (volume_real, directory_real)
    with _MANAGERS_LOCK:
        manager = _MANAGERS.get(key)
        if manager is None:
            manager = ReservationManager(volume=volume_real, directory=directory_real)
            _MANAGERS[key] = manager
    manager.initialize()
    return manager


def manager_for(params: Any, **overrides: Any) -> ReservationManager:
    payload: dict[str, Any] = dict(params) if isinstance(params, dict) else {}
    payload.update({key: value for key, value in overrides.items() if value is not None})
    parsed = parse_request(payload, {})
    if "volume" not in parsed:
        raise ReservationError(422, "missing_volume", "请提供日志卷 volume。")
    if not parsed.get("directory"):
        parsed["directory"] = DEFAULT_DIRECTORY_NAME
    return get_manager(parsed["volume"], parsed["directory"])


def status(params: Any = None, **overrides: Any) -> dict[str, Any]:
    return manager_for(params or {}, **overrides).status()


def topup(
    params: Any = None,
    *,
    target_bytes: int | None = None,
    delta_bytes: int | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    manager = manager_for(params or {}, **overrides)
    if target_bytes is None and delta_bytes is None and isinstance(params, dict):
        target_bytes = params.get("target_bytes")
        delta_bytes = params.get("delta_bytes")
    return manager.topup(target_bytes, delta_bytes=delta_bytes)


def release(params: Any = None, **overrides: Any) -> dict[str, Any]:
    return manager_for(params or {}, **overrides).release()


def perform(action: str, params: Any = None, **overrides: Any) -> dict[str, Any]:
    manager = manager_for(params or {}, **overrides)
    target = overrides.get("target_bytes")
    delta = overrides.get("delta_bytes")
    if isinstance(params, dict):
        target = target if target is not None else params.get("target_bytes")
        delta = delta if delta is not None else params.get("delta_bytes")
    return manager.perform(action, target_bytes=target, delta_bytes=delta)


def warm_up_default() -> None:
    """Best-effort startup recovery for the configured volume.

    Failure must not stop the web service; the first API request retries the
    same restore/cleanup work lazily.
    """
    try:
        volume = _env_first(DEFAULT_VOLUME_ENV_NAMES) or DEFAULT_VOLUME
        directory = _env_first(DEFAULT_DIRECTORY_ENV_NAMES) or DEFAULT_DIRECTORY_NAME
        get_manager(volume, directory)
    except Exception:
        pass


class ReservationService:
    """High-level facade used by tests and by the HTTP layer.

    ``volume`` and ``directory`` may be supplied explicitly; otherwise the
    environment defaults (``RESERVATION_VOLUME`` / ``RESERVATION_DIR``) or
    ``/var/log/demo`` with ``.emergency-reserve`` are used.
    """

    def __init__(self, volume: str | None = None, directory: str | None = None) -> None:
        self.volume = volume or _env_first(DEFAULT_VOLUME_ENV_NAMES) or DEFAULT_VOLUME
        self.directory = (
            directory
            or _env_first(DEFAULT_DIRECTORY_ENV_NAMES)
            or DEFAULT_DIRECTORY_NAME
        )

    def manager(self) -> ReservationManager:
        return get_manager(self.volume, self.directory)

    def status(self) -> dict[str, Any]:
        return self.manager().status()

    def query(self) -> dict[str, Any]:
        return self.status()

    def get_status(self) -> dict[str, Any]:
        return self.status()

    def topup(self, target_bytes: int | None = None, *, delta_bytes: int | None = None) -> dict[str, Any]:
        return self.manager().topup(target_bytes, delta_bytes=delta_bytes)

    def reserve(self, target_bytes: int | None = None, *, delta_bytes: int | None = None) -> dict[str, Any]:
        return self.topup(target_bytes, delta_bytes=delta_bytes)

    def release(self) -> dict[str, Any]:
        return self.manager().release()

    def free(self) -> dict[str, Any]:
        return self.release()

    def perform(
        self,
        action: str,
        *,
        target_bytes: int | None = None,
        delta_bytes: int | None = None,
    ) -> dict[str, Any]:
        return self.manager().perform(action, target_bytes=target_bytes, delta_bytes=delta_bytes)


EmergencyReservationService = ReservationService
