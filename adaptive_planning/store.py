from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import os
import random
import shutil
import sqlite3
import stat
import threading
import time
import uuid
import weakref
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, TypeVar

from adaptive_planning.schema import SCHEMA_VERSION, ensure_indexes, initialize_schema
from adaptive_planning.types import Clock, DomainError, Epoch

T = TypeVar("T")

# Process-wide lock to serialize temporary umask mutations across threads
_UMASK_LOCK = threading.Lock()
GATE_FILENAME = ".planning-operation.lock"
MANIFEST_FILENAME = ".planning-maintenance.json"
LOCK_SECONDS = 2.0


def store_is_held(connection: sqlite3.Connection) -> bool:
    """Every unresolved durable reason applies, including historical epochs."""
    return bool(connection.execute('SELECT store_hold OR EXISTS(SELECT 1 FROM store_hold_reasons WHERE resolved=0) FROM installation WHERE id=1').fetchone()[0])


def _descriptor(path: Path, *, directory: bool = False) -> int:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    if directory:
        flags |= getattr(os, "O_DIRECTORY", 0)
    try:
        descriptor = os.open(path, flags)
        info = os.fstat(descriptor)
        if (directory and not stat.S_ISDIR(info.st_mode)) or (not directory and not stat.S_ISREG(info.st_mode)):
            os.close(descriptor)
            raise DomainError("invalid", "Coordination inode has the wrong type")
        return descriptor
    except OSError as error:
        raise DomainError("invalid", "Installation coordination is unavailable") from error


_FLOCK_BACKOFF_BASE = 0.00015
_FLOCK_BACKOFF_FACTOR = 1.5
_FLOCK_BACKOFF_CAP = 0.002
_FLOCK_BACKOFF_LONG_WAIT = 0.04
_FLOCK_BACKOFF_LONG_CAP = 0.01


def _flock(descriptor: int, mode: int, seconds: float = LOCK_SECONDS) -> None:
    start = time.monotonic()
    deadline = start + seconds
    delay = _FLOCK_BACKOFF_BASE
    rng: random.Random | None = None
    while True:
        try:
            fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError as error:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                raise DomainError("busy", "Installation coordination is busy") from error
            if rng is None:
                rng = random.Random(os.urandom(8))
            time.sleep(min(delay * rng.uniform(0.5, 1.0), remaining))
            after = time.monotonic()
            if after >= deadline:
                raise DomainError("busy", "Installation coordination is busy") from error
            cap = _FLOCK_BACKOFF_CAP if (after - start) < _FLOCK_BACKOFF_LONG_WAIT else _FLOCK_BACKOFF_LONG_CAP
            delay = min(cap, delay * _FLOCK_BACKOFF_FACTOR)
        except OSError as error:
            raise DomainError("unsupported_filesystem", "Filesystem does not support required flock coordination") from error


@contextmanager
def maintenance_ownership(directory: Path):
    """Cold maintenance owns the same installation inode as every Store."""
    directory = Path(directory).resolve()
    descriptor = _descriptor(directory, directory=True)
    gate_fd = None
    try:
        _flock(descriptor, fcntl.LOCK_EX, seconds=0)
        info = directory.stat()
        held = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) != (held.st_dev, held.st_ino):
            raise DomainError("fenced", "Installation directory changed")
        gate = directory / GATE_FILENAME
        if gate.exists():
            gate_fd = _descriptor(gate)
            _flock(gate_fd, fcntl.LOCK_EX, seconds=0)
        yield
    finally:
        if gate_fd is not None:
            os.close(gate_fd)
        os.close(descriptor)


def _file_digest(path: Path) -> str:
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


@functools.cache
def _reference_table_info(schema_version: int) -> tuple[tuple[str, tuple[tuple[Any, ...], ...]], ...]:
    if schema_version != SCHEMA_VERSION:
        return ()
    with closing(sqlite3.connect(':memory:')) as reference:
        initialize_schema(reference)
        tables: list[tuple[str, tuple[tuple[Any, ...], ...]]] = []
        for (table,) in reference.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ):
            quoted = '"' + table.replace('"', '""') + '"'
            columns = tuple(reference.execute(f'PRAGMA table_info({quoted})').fetchall())
            tables.append((table, columns))
        return tuple(tables)


def _immutable_target_path(path: Path) -> Path:
    raw = os.fspath(path)
    parent, name = os.path.split(raw)
    if not name or name in (".", ".."):
        raise DomainError("invalid", "Installation image is not a nonempty regular file")
    resolved = Path(os.path.realpath(parent or ".")) / name
    if resolved.is_symlink() or not resolved.is_file():
        raise DomainError("invalid", "Installation image is not a nonempty regular file")
    return resolved


def _inspect_clone(clone: Path, versions, authority_kind, host_id, *, immutable: bool = False) -> dict:
    if immutable:
        target: Path | str = _immutable_target_path(clone).as_uri() + "?immutable=1"
        conn = sqlite3.connect(target, uri=True)
    else:
        conn = sqlite3.connect(clone)
    with closing(conn) as db:
        db.execute("PRAGMA cache_size = -65536")
        db.execute("PRAGMA mmap_size = 268435456")
        db.execute("PRAGMA temp_store = MEMORY")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise DomainError("invalid", "Installation integrity check failed")
        if db.execute("PRAGMA foreign_key_check").fetchall():
            raise DomainError("invalid", "Installation foreign key check failed")
        rows = db.execute("SELECT id,epoch,schema_version,host_id,authority_kind,"
                          "store_hold,restore_cutoff FROM installation").fetchall()
        if (len(rows) != 1 or rows[0][0] != 1 or
                not all(isinstance(rows[0][i], str) and rows[0][i] for i in (1, 3)) or
                type(rows[0][2]) is not int or rows[0][5] not in (0, 1)):
            raise DomainError("invalid", "Installation singleton metadata is malformed")
        _, epoch, version, host, kind, hold, cutoff = rows[0]
        if version not in versions:
            code = "schema_newer" if version > max(versions) else "schema_old"
            raise DomainError(code, "Installation schema is unsupported")
        if kind != authority_kind:
            raise DomainError("backup_source" if kind == "backup" else "invalid",
                              "Installation image has the wrong authority kind")
        if host_id is not None and host != host_id:
            raise DomainError("invalid", "Installation host does not match")
        if version == SCHEMA_VERSION:
            # A supported marker cannot authorize rebuilding missing authority
            # tables during ordinary startup.
            for table, expected_columns in _reference_table_info(version):
                quoted = '"' + table.replace('"', '""') + '"'
                if tuple(db.execute(f'PRAGMA table_info({quoted})').fetchall()) != expected_columns:
                    raise DomainError('invalid', 'Installation authority layout is incomplete or unsupported')
        sequence = db.execute("SELECT coalesce(max(sequence),0) FROM events").fetchone()[0]
        return dict(epoch=epoch, schema_version=version, host_id=host,
                    authority_kind=kind, store_hold=bool(hold), restore_cutoff=cutoff,
                    sequence=sequence)


@contextmanager
def admitted_image(path: Path, *, versions: tuple[int, ...] = (SCHEMA_VERSION,),
                   authority_kind: str = "authority", host_id: str | None = None,
                   compute_digest: bool = True):
    """Retain the same recovered, admitted private snapshot for materialization.

    The caller must quiesce the original file set. SHM is bound as original
    evidence but never copied as authority: SQLite rebuilds its private cache.
    Source bindings describe the bytes before recovery touches the clone.
    """
    path = Path(path)
    with TemporaryDirectory(prefix="planning-admission-") as name:
        directory = Path(name)
        clone = directory / "image.sqlite"
        try:
            os.chmod(directory, 0o700)
            if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
                raise DomainError("invalid", "Installation image is not a nonempty regular file")
            files = []
            for suffix in ('', '-journal', '-shm', '-wal'):
                source = Path(str(path) + suffix)
                if source.is_symlink():
                    raise DomainError("invalid", "Installation image or sidecar cannot be a symlink")
                if not source.exists():
                    continue
                if not source.is_file():
                    raise DomainError("invalid", "Installation sidecar is not regular")
                if suffix != '-shm':
                    target = Path(str(clone) + suffix)
                    shutil.copyfile(source, target)
                    os.chmod(target, 0o600)
                else:
                    target = source
                if compute_digest:
                    files.append(dict(suffix=suffix, bytes=target.stat().st_size, sha256=_file_digest(target)))
            if not compute_digest:
                source_digest = None
                binding = None
            elif len(files) == 1:
                source_digest = files[0]['sha256']
                binding = dict(encoding='raw-main-sha256', files=files)
            else:
                encoded = json.dumps(files, sort_keys=True, separators=(',', ':')).encode()
                source_digest = hashlib.sha256(b'adaptive-planning-source-file-set-v1\0' + encoded).hexdigest()
                binding = dict(encoding='file-set-v1', files=files)
            metadata = _inspect_clone(clone, versions, authority_kind, host_id)
        except (OSError, sqlite3.DatabaseError) as error:
            raise DomainError("invalid", "Installation image cannot be admitted") from error
        yield clone, metadata, source_digest, binding


def inspect_image(path: Path, *, versions: tuple[int, ...] = (SCHEMA_VERSION,),
                  authority_kind: str = "authority", host_id: str | None = None) -> dict:
    """Inspect a quiesced image directly when sidecar-free, or via a disposable clone."""
    path = Path(path)
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
            raise DomainError("invalid", "Installation image is not a nonempty regular file")
        has_sidecar = False
        for suffix in ('-journal', '-shm', '-wal'):
            sidecar = Path(str(path) + suffix)
            if sidecar.is_symlink() or sidecar.exists():
                has_sidecar = True
                break
        if not has_sidecar:
            return _inspect_clone(path, versions, authority_kind, host_id, immutable=True)
    except (OSError, sqlite3.DatabaseError) as error:
        raise DomainError("invalid", "Installation image cannot be admitted") from error
    with admitted_image(path, versions=versions, authority_kind=authority_kind,
                        host_id=host_id, compute_digest=False) as (_, metadata, _, _):
        return metadata


class _OperationConnection(sqlite3.Connection):
    """Finish outstanding statements before SQLite releases this operation's WAL locks."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cursors = weakref.WeakSet()

    def cursor(self, *args, **kwargs):
        cursor = super().cursor(*args, **kwargs)
        self._cursors.add(cursor)
        return cursor

    # The C convenience methods otherwise construct their own untracked cursors.
    def execute(self, *args, **kwargs):
        return self.cursor().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        return self.cursor().executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):
        return self.cursor().executescript(*args, **kwargs)

    def close(self):
        # A traceback can keep a partially consumed statement alive past close_v2.
        # Finalizing it after a fork could then unlink a fresh writer's WAL.
        try:
            for cursor in list(self._cursors):
                cursor.close()
        finally:
            self._cursors.clear()
            super().close()


class Store:
    """Atomic SQLite planning authority, epochs, and event projection."""

    def __init__(self, path: Path | str, clock: Clock, host_id: str | None = None, *,
                 require_existing: bool = False) -> None:
        if type(require_existing) is not bool:
            raise DomainError("invalid", "Existing authority selection must be boolean")
        self._require_existing = require_existing
        if Path(path).is_symlink():
            raise DomainError("invalid", "Installation main image cannot be a symlink")
        self.path = Path(path).resolve()
        self.clock = clock
        self._requested_host_id = host_id
        self._listeners: list[Callable[[int], None]] = []
        self._write_generation = 0
        self._measurement_ledgers: list = []
        self._lock = threading.Lock()
        self._closed = False
        self._closing = False
        self._active = 0
        self._lifecycle = threading.Condition()
        self._operation_local = threading.local()
        self._birth_pid = os.getpid()
        self._lease_fd = None
        if not self.path.parent.exists():
            if require_existing:
                raise DomainError("not_initialized", "An existing installation is required")
            self.path.parent.mkdir(mode=0o700, parents=True)
        try:
            # Bootstrap is serialized on the existing directory inode. Refuse
            # existing invalid images before introducing even the gate entry.
            bootstrap_deadline = time.monotonic() + LOCK_SECONDS
            while True:
                descriptor = _descriptor(self.path.parent, directory=True)
                self._lease_fd = descriptor
                gate = self.path.parent / GATE_FILENAME
                if not gate.exists():
                    try:
                        _flock(descriptor, fcntl.LOCK_EX, seconds=0)
                    except DomainError as error:
                        if error.code != 'busy':
                            raise
                        os.close(descriptor)
                        self._lease_fd = None
                        # Another bootstrap may have published the gate and
                        # already retained a shared lifetime lease. Restart
                        # admission instead of waiting behind that live Store.
                        if gate.exists():
                            continue
                        if time.monotonic() >= bootstrap_deadline:
                            raise
                        time.sleep(min(0.01, max(0, bootstrap_deadline - time.monotonic())))
                        continue
                    if not gate.exists():
                        self._directory_identity = (os.fstat(descriptor).st_dev, os.fstat(descriptor).st_ino)
                        self._check_identity()
                        self._admit_source()
                        try:
                            gate_fd = os.open(
                                gate,
                                os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                                getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                                0o600,
                            )
                        except FileExistsError:
                            if gate.is_symlink() or not gate.exists():
                                raise DomainError("invalid", "Installation coordination is unavailable") from None
                            os.close(descriptor)
                            self._lease_fd = None
                            continue
                        except OSError as error:
                            raise DomainError("invalid", "Installation coordination is unavailable") from error
                        try:
                            _flock(gate_fd, fcntl.LOCK_EX)
                            self._check_identity()
                            self._ensure_storage_environment()
                            self._init_installation()
                            # A flock conversion can drop the directory lock briefly.
                            # Keep the gate exclusive until the shared lease is held.
                            _flock(descriptor, fcntl.LOCK_SH)
                            self._check_identity()
                        finally:
                            os.close(gate_fd)
                        break
                    os.close(descriptor)
                    self._lease_fd = None
                    continue
                _flock(descriptor, fcntl.LOCK_SH)
                self._directory_identity = (os.fstat(descriptor).st_dev, os.fstat(descriptor).st_ino)
                gate_fd = _descriptor(gate)
                try:
                    _flock(gate_fd, fcntl.LOCK_EX)
                    self._check_identity()
                    self._admit_source()
                    self._ensure_storage_environment()
                    self._init_installation()
                finally:
                    os.close(gate_fd)
                break
        except BaseException:
            if self._lease_fd is not None:
                os.close(self._lease_fd)
                self._lease_fd = None
            self._closed = True
            raise

    def _admit_source(self) -> None:
        if (self.path.parent / ".planning-maintenance.json").exists():
            raise DomainError("maintenance_pending", "Explicit maintenance recovery is required")
        if self.path.is_symlink():
            raise DomainError("invalid", "Installation main image cannot be a symlink")
        if self.path.exists():
            inspect_image(self.path, host_id=self._requested_host_id)
        elif self._require_existing:
            raise DomainError("not_initialized", "An existing installation is required")
        elif any(Path(str(self.path) + suffix).is_symlink() or Path(str(self.path) + suffix).exists()
                 for suffix in ("-wal", "-shm", "-journal")):
            raise DomainError("invalid", "Installation main image is missing")

    def _check_open(self) -> None:
        if os.getpid() != self._birth_pid:
            raise DomainError("fenced", "Store belongs to another process")
        if self._closed or (self._closing and not getattr(self._operation_local, "depth", 0)):
            raise DomainError("closed", "Store is closed")

    def _check_identity(self) -> None:
        info = self.path.parent.stat()
        if (info.st_dev, info.st_ino) != self._directory_identity:
            raise DomainError("fenced", "Installation directory identity changed")

    @contextmanager
    def operation(self):
        with self._lifecycle:
            self._check_open()
            self._active += 1
            self._operation_local.depth = getattr(self._operation_local, "depth", 0) + 1
        descriptor = None
        try:
            self._check_identity()
            descriptor = _descriptor(self.path.parent / GATE_FILENAME)
            _flock(descriptor, fcntl.LOCK_SH)
            self._check_open()
            yield
        finally:
            if descriptor is not None:
                os.close(descriptor)
            with self._lifecycle:
                self._active -= 1
                self._operation_local.depth -= 1
                self._lifecycle.notify_all()

    @contextmanager
    def measurement_operation(self):
        with self._lifecycle:
            self._check_open()
            self._active += 1
            self._operation_local.depth = getattr(self._operation_local, "depth", 0) + 1
        try:
            yield
        finally:
            with self._lifecycle:
                self._active -= 1
                self._operation_local.depth -= 1
                self._lifecycle.notify_all()

    def register_measurement_ledger(self, ledger) -> None:
        with self._lifecycle:
            if self._closed or (self._closing and not getattr(self._operation_local, "depth", 0)):
                try:
                    ledger.close(permanent=True)
                except Exception:
                    pass
                raise DomainError("closed", "Store is closed")
            with self._lock:
                if ledger not in self._measurement_ledgers:
                    self._measurement_ledgers.append(ledger)

    def close(self) -> None:
        if os.getpid() != self._birth_pid:
            raise DomainError("fenced", "Store belongs to another process")
        if getattr(self._operation_local, "depth", 0):
            raise DomainError("busy", "Cannot close a Store from its own operation or callback")
        with self._lifecycle:
            if self._closed:
                return
            self._closing = True
            while self._active:
                self._lifecycle.wait()
            if self._closed:
                return
            with self._lock:
                ledgers = list(self._measurement_ledgers)
                self._measurement_ledgers.clear()
            for ledger in ledgers:
                try:
                    ledger.close(permanent=True)
                except Exception:
                    pass
            self._closed = True
            os.close(self._lease_fd)
            self._lease_fd = None

    def __enter__(self):
        self._check_open()
        return self

    def __exit__(self, *args):
        self.close()

    def _ensure_storage_environment(self) -> None:
        with _UMASK_LOCK:
            old_umask = os.umask(0o077)
            try:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    os.chmod(self.path.parent, 0o700)
                except OSError as e:
                    raise DomainError(
                        "invalid",
                        f"Failed to enforce private storage directory mode 0700 on {self.path.parent}: {e}",
                    ) from e
                if stat.S_IMODE(os.stat(self.path.parent).st_mode) != 0o700:
                    raise DomainError(
                        "invalid",
                        f"Directory permissions {oct(stat.S_IMODE(os.stat(self.path.parent).st_mode))} do not match 0700",
                    )
            finally:
                os.umask(old_umask)

    def _enforce_file_permissions(self) -> None:
        try:
            if self.path.parent.exists():
                os.chmod(self.path.parent, 0o700)
                if stat.S_IMODE(os.stat(self.path.parent).st_mode) != 0o700:
                    raise DomainError("invalid", f"Directory {self.path.parent} mode is not 0700")
        except OSError as e:
            raise DomainError("invalid", f"Failed to set directory mode 0700 on {self.path.parent}: {e}") from e

        for p, transient in (
            (self.path, False),
            (self.path.with_name(self.path.name + "-wal"), True),
            (self.path.with_name(self.path.name + "-shm"), True),
            (self.path.with_name(self.path.name + "-journal"), True),
        ):
            try:
                info = os.lstat(p)
            except FileNotFoundError as e:
                if transient:
                    continue
                raise DomainError("invalid", f"Failed to inspect file {p}: {e}") from e
            except OSError as e:
                raise DomainError("invalid", f"Failed to inspect file {p}: {e}") from e
            if stat.S_ISLNK(info.st_mode):
                raise DomainError("invalid", f"Installation file {p} cannot be a symlink")
            if not stat.S_ISREG(info.st_mode):
                raise DomainError("invalid", f"Installation file {p} is not a regular file")
            try:
                os.chmod(p, 0o600)
                after = os.lstat(p)
                if stat.S_ISLNK(after.st_mode):
                    raise DomainError("invalid", f"Installation file {p} cannot be a symlink")
                if stat.S_IMODE(after.st_mode) != 0o600:
                    raise DomainError("invalid", f"File {p} mode is not 0600")
            except FileNotFoundError as e:
                if not transient:
                    raise DomainError("invalid", f"Failed to set file mode 0600 on {p}: {e}") from e
            except OSError as e:
                raise DomainError("invalid", f"Failed to set file mode 0600 on {p}: {e}") from e

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = None
        umask_acquired = False
        old_umask: int | None = None
        try:
            if not read_only:
                _UMASK_LOCK.acquire()
                umask_acquired = True
                old_umask = os.umask(0o077)
            target = self.path.as_uri() + "?mode=rw" if self._require_existing else str(self.path)
            conn = sqlite3.connect(target, uri=self._require_existing, timeout=2.0,
                                   isolation_level=None, factory=_OperationConnection)
            if self._require_existing and conn.execute("SELECT 1 FROM installation WHERE id=1").fetchone() is None:
                raise DomainError("not_initialized", "An existing authority singleton is required")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 2000")
            if read_only:
                conn.execute("PRAGMA query_only = ON")
                conn.execute("PRAGMA cache_size = -65536")
                conn.execute("PRAGMA temp_store = MEMORY")
            else:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = FULL")
            return conn
        except sqlite3.OperationalError as e:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            if "locked" in str(e).lower() or "busy" in str(e).lower():
                raise DomainError("busy", f"Database is busy during connection setup: {e}") from e
            raise
        except BaseException:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            raise
        finally:
            if old_umask is not None:
                os.umask(old_umask)
            if umask_acquired:
                _UMASK_LOCK.release()

    def _open_read_connection(self) -> sqlite3.Connection:
        try:
            return self._connect(read_only=True)
        except TypeError as exc:
            if "read_only" not in str(exc) and "keyword argument" not in str(exc):
                raise
            return self._connect()

    def _init_installation(self) -> None:
        conn = self._connect()
        committed = False
        try:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() or "busy" in str(e).lower():
                    raise DomainError("busy", f"Database is busy during initialization: {e}") from e
                raise

            table_check = conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='installation'"
            ).fetchone()[0]

            if table_check == 0:
                # Atomically initialize schema and seed installation singleton
                initialize_schema(conn)
                epoch = f"epoch-{uuid.uuid4().hex}"
                actual_host_id = self._requested_host_id or str(uuid.uuid4())
                created_at = self.clock().isoformat()
                conn.execute(
                    "INSERT INTO installation (id, epoch, schema_version, host_id, authority_kind, created_at) "
                    "VALUES (1, ?, ?, ?, 'authority', ?)",
                    (epoch, SCHEMA_VERSION, actual_host_id, created_at),
                )
                self._enforce_file_permissions()
                conn.execute("COMMIT")
                committed = True
                self._epoch = epoch
                self._host_id = actual_host_id
                self._schema_version = SCHEMA_VERSION
            else:
                row = conn.execute(
                    "SELECT epoch, schema_version, host_id, authority_kind FROM installation WHERE id = 1"
                ).fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    raise DomainError("invalid", "Corrupt installation table: missing singleton row")
                epoch, schema_ver, stored_host_id, authority_kind = row
                if self._requested_host_id is not None and self._requested_host_id != stored_host_id:
                    conn.execute("ROLLBACK")
                    raise DomainError(
                        "invalid",
                        f"Host ID mismatch: stored {stored_host_id!r} != requested {self._requested_host_id!r}",
                    )
                if schema_ver == SCHEMA_VERSION and authority_kind == "authority":
                    try:
                        ensure_indexes(conn)
                    except sqlite3.OperationalError as e:
                        if "locked" in str(e).lower() or "busy" in str(e).lower():
                            raise DomainError("busy", f"Database is busy during index initialization: {e}") from e
                        raise
                self._enforce_file_permissions()
                conn.execute("COMMIT")
                committed = True
                self._epoch = epoch
                self._host_id = stored_host_id
                self._schema_version = schema_ver
        except Exception:
            if not committed and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def installation_epoch(self) -> Epoch:
        """Return the immutable installation epoch."""
        self._check_open()
        return self._epoch

    @property
    def host_id(self) -> str:
        """Return the host ID."""
        self._check_open()
        return self._host_id

    @property
    def schema_version(self) -> int:
        """Return the recorded schema version."""
        self._check_open()
        return self._schema_version

    @property
    def write_generation(self) -> int:
        """Invalidate local read caches even for writes that publish no event."""
        self._check_open()  # Fence an inherited store before touching its locks.
        with self._lock:
            return self._write_generation

    def add_listener(self, listener: Callable[[int], None]) -> None:
        """Register a post-commit sequence listener."""
        with self._lock:
            self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[int], None]) -> None:
        """Unregister a post-commit sequence listener."""
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _notify_listeners(self, sequence: int) -> None:
        with self._lock:
            self._write_generation += 1
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(sequence)
            except Exception:
                pass

    def get_store_sequence(self, connection: sqlite3.Connection | None = None) -> int:
        """Return MAX(events.sequence), or 0 for an empty store."""
        if connection is not None:
            row = connection.execute("SELECT COALESCE(MAX(sequence), 0) FROM events").fetchone()
            return row[0] if row else 0
        return self.read(lambda db: self.get_store_sequence(db))

    def write(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        with self.operation():
            return self._write(operation)

    def _write(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Execute a short write operation in an exclusive transaction."""
        conn: sqlite3.Connection | None = None
        committed = False
        try:
            # Enforce file permissions before opening or mutating the store
            self._enforce_file_permissions()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() or "busy" in str(e).lower():
                    raise DomainError("busy", f"Database is busy: {e}") from e
                raise

            # Refuse newer schema before any mutation
            ver_row = conn.execute("SELECT schema_version FROM installation WHERE id = 1").fetchone()
            current_ver = ver_row[0] if ver_row else self._schema_version
            if current_ver > SCHEMA_VERSION:
                conn.execute("ROLLBACK")
                raise DomainError(
                    "schema_newer",
                    f"Database schema version {current_ver} is newer than supported {SCHEMA_VERSION}",
                )

            result = operation(conn)

            # Enforce file permissions (for any newly created WAL/SHM files) before COMMIT
            self._enforce_file_permissions()

            # Read latest event sequence inside the transaction before COMMIT
            latest_seq = self.get_store_sequence(conn)

            conn.execute("COMMIT")
            committed = True
        except Exception as e:
            if conn is not None and not committed:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
            if not committed:
                if isinstance(e, sqlite3.OperationalError) and ("locked" in str(e).lower() or "busy" in str(e).lower()):
                    raise DomainError("busy", f"Database is busy: {e}") from e
                raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        # Post-commit sequence-only notification; post-commit cleanup/notification failures cannot replace result
        try:
            self._notify_listeners(latest_seq)
        except Exception:
            pass

        return result

    def read(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        with self.operation():
            return self._read(operation)

    def _read(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Execute a read operation in a single consistent SQLite snapshot."""
        conn: sqlite3.Connection | None = None
        try:
            conn = self._open_read_connection()
            try:
                conn.execute("BEGIN DEFERRED")
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() or "busy" in str(e).lower():
                    raise DomainError("busy", f"Database is busy: {e}") from e
                raise

            result = operation(conn)
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            return result
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() or "busy" in str(e).lower():
                raise DomainError("busy", f"Database is busy: {e}") from e
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
