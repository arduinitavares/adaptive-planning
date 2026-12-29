"""Focused tests for Store connection pooling, fast boot, admin streaming/migration, and CLI lazy imports."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from adaptive_planning import admin, store as store_mod
from adaptive_planning.config import Config
from adaptive_planning.store import GATE_FILENAME, Store, inspect_image, maintenance_ownership
from adaptive_planning.types import DomainError, Review
from tests.service_fixtures import FakeClock, checkpoint, make_service, step


def _open_fd_count() -> int | None:
    for fd_dir in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(fd_dir):
            return len(os.listdir(fd_dir))
    return None


def _reference_logical_identity(path: Path) -> str:
    with admin._clone_image(path) as clone, closing(sqlite3.connect(clone)) as db:
        schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
        data = []
        for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            quoted = '"' + name.replace('"', '""') + '"'
            data.append([name, db.execute(f"SELECT rowid,* FROM {quoted} ORDER BY rowid").fetchall()])
        return hashlib.sha256(json.dumps([schema, data], sort_keys=True).encode()).hexdigest()


class TestStorePoolingAndLifecycle(unittest.TestCase):
    def test_concurrent_readers_and_writers_then_zero_fd_close_and_maintenance(self) -> None:
        with TemporaryDirectory() as td:
            directory = Path(td)
            path = directory / "planning.sqlite"
            clock = FakeClock()
            fd_before = _open_fd_count()
            s = Store(path, clock)
            now = clock().isoformat()

            def read_worker(tid: int) -> int:
                total = 0
                for _ in range(40):
                    total += s.read(lambda db: db.execute("SELECT 1").fetchone()[0])
                return total

            def write_worker(tid: int) -> int:
                for i in range(15):
                    s.write(
                        lambda db, i=i, tid=tid: db.execute(
                            "INSERT INTO events(kind, actor, published_at, payload) VALUES('pool_test', ?, ?, '{}')",
                            (f"w-{tid}-{i}", now),
                        )
                    )
                return 15

            with ThreadPoolExecutor(max_workers=10) as pool:
                rfuts = [pool.submit(read_worker, i) for i in range(8)]
                wfuts = [pool.submit(write_worker, i) for i in range(2)]
                self.assertEqual([f.result() for f in rfuts], [40] * 8)
                self.assertEqual([f.result() for f in wfuts], [15] * 2)

            self.assertEqual(s.get_store_sequence(), 30)
            self.assertLessEqual(len(s._read_idle), store_mod._MAX_READ_POOL)
            self.assertGreaterEqual(len(s._all_conns), 2)

            # Pooled read connections must be query_only=1 and synchronous=FULL (2)
            pragmas = s.read(
                lambda db: (
                    db.execute("PRAGMA query_only").fetchone()[0],
                    db.execute("PRAGMA synchronous").fetchone()[0],
                    db.execute("PRAGMA foreign_keys").fetchone()[0],
                    db.execute("PRAGMA busy_timeout").fetchone()[0],
                )
            )
            self.assertEqual(pragmas, (1, 2, 1, 2000))

            # Attempting a write inside Store.read() fails and discards the connection cleanly
            with self.assertRaises(sqlite3.OperationalError):
                s.read(
                    lambda db: db.execute(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('bad', 'r', ?, '{}')",
                        (now,),
                    )
                )

            # Deterministic zero-FD close before maintenance_ownership
            s.close()
            self.assertEqual(len(s._all_conns), 0)
            self.assertEqual(len(s._read_idle), 0)
            self.assertIsNone(s._write_idle)
            self.assertIsNone(s._lease_fd)
            if fd_before is not None:
                fd_after = _open_fd_count()
                self.assertIsNotNone(fd_after)
                self.assertLessEqual(fd_after, fd_before)

            with maintenance_ownership(directory):
                # Clean WAL normalization works immediately after Store.close()
                admin._normalize_target(path)

    def test_idle_pooled_read_connections_do_not_block_wal_checkpoint(self) -> None:
        with TemporaryDirectory() as td:
            path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            now = clock().isoformat()
            with Store(path, clock) as s:
                for i in range(10):
                    s.write(
                        lambda db, i=i: db.execute(
                            "INSERT INTO events(kind, actor, published_at, payload) VALUES('evt', 'w', ?, ?)",
                            (now, f'{{"n":{i}}}'),
                        )
                    )
                # Populate multiple idle pooled read connections
                barrier = threading.Barrier(4)
                def hold_then_release() -> int:
                    def cb(db: sqlite3.Connection) -> int:
                        val = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                        barrier.wait(timeout=5.0)
                        return val
                    return s.read(cb)

                with ThreadPoolExecutor(max_workers=4) as pool:
                    counts = [f.result() for f in [pool.submit(hold_then_release) for _ in range(4)]]
                self.assertEqual(counts, [10, 10, 10, 10])
                self.assertEqual(len(s._read_idle), 4)

                # While all 4 read connections stay open in the pool, a WAL TRUNCATE checkpoint must not be blocked!
                with closing(sqlite3.connect(path, isolation_level=None)) as ckpt_conn:
                    busy, log_frames, checkpointed = ckpt_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                self.assertEqual(busy, 0)
                self.assertEqual(log_frames, checkpointed)

    def test_bounded_checkout_capacity_and_busy_timeout(self) -> None:
        """Finding 5: Checkout concurrency is strictly capped at _MAX_READ_POOL and _MAX_WRITE_POOL."""
        with TemporaryDirectory() as td:
            path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            now = clock().isoformat()
            with Store(path, clock) as s:
                # 1. 48 concurrent readers must never exceed _MAX_READ_POOL (32) simultaneous connections
                metrics_lock = threading.Lock()
                active_reads = 0
                peak_active_reads = 0
                opened_reads = 0
                peak_all_conns = 0
                real_open_read = s._open_read_connection

                def tracked_open_read() -> sqlite3.Connection:
                    nonlocal opened_reads
                    with metrics_lock:
                        opened_reads += 1
                    return real_open_read()

                def slow_read() -> int:
                    nonlocal active_reads, peak_active_reads, peak_all_conns
                    def cb(db: sqlite3.Connection) -> int:
                        nonlocal active_reads, peak_active_reads, peak_all_conns
                        with metrics_lock:
                            active_reads += 1
                            peak_active_reads = max(peak_active_reads, active_reads)
                            peak_all_conns = max(peak_all_conns, len(s._all_conns))
                        try:
                            val = db.execute("SELECT 1").fetchone()[0]
                            time.sleep(0.03)
                            return val
                        finally:
                            with metrics_lock:
                                active_reads -= 1
                    return s.read(cb)

                with patch.object(s, "_open_read_connection", side_effect=tracked_open_read):
                    with ThreadPoolExecutor(max_workers=48) as pool:
                        results = [f.result() for f in [pool.submit(slow_read) for _ in range(48)]]
                self.assertEqual(results, [1] * 48)
                self.assertLessEqual(peak_active_reads, store_mod._MAX_READ_POOL)
                self.assertLessEqual(opened_reads, store_mod._MAX_READ_POOL)
                self.assertLessEqual(peak_all_conns, store_mod._MAX_READ_POOL)
                self.assertEqual(s._read_checked_out, 0)

                # 2. 8 concurrent writers must never exceed _MAX_WRITE_POOL (1) simultaneous connection
                active_writes = 0
                peak_active_writes = 0
                opened_writes = 0
                real_open_write = s._open_write_connection

                def tracked_open_write() -> sqlite3.Connection:
                    nonlocal opened_writes
                    with metrics_lock:
                        opened_writes += 1
                    return real_open_write()

                def slow_write(idx: int) -> None:
                    nonlocal active_writes, peak_active_writes
                    def cb(db: sqlite3.Connection) -> None:
                        nonlocal active_writes, peak_active_writes
                        with metrics_lock:
                            active_writes += 1
                            peak_active_writes = max(peak_active_writes, active_writes)
                        try:
                            db.execute(
                                "INSERT INTO events(kind, actor, published_at, payload) VALUES('cap_w', ?, ?, '{}')",
                                (f"w-{idx}", now),
                            )
                            time.sleep(0.01)
                        finally:
                            with metrics_lock:
                                active_writes -= 1
                    s.write(cb)

                with patch.object(s, "_open_write_connection", side_effect=tracked_open_write):
                    with ThreadPoolExecutor(max_workers=8) as pool:
                        for fut in [pool.submit(slow_write, i) for i in range(8)]:
                            fut.result()
                self.assertEqual(peak_active_writes, 1)
                self.assertEqual(opened_writes, 1)
                self.assertEqual(s._write_checked_out, 0)
                self.assertEqual(s.get_store_sequence(), 8)

                # 3. Exhausting capacity past timeout raises DomainError("busy") cleanly
                with patch.object(store_mod, "_MAX_READ_POOL", 2), patch.object(store_mod, "LOCK_SECONDS", 0.15):
                    holders_ready = threading.Barrier(3)
                    release_holders = threading.Event()

                    def hold_read() -> None:
                        def cb(db: sqlite3.Connection) -> None:
                            holders_ready.wait(timeout=5.0)
                            release_holders.wait(timeout=5.0)
                        s.read(cb)

                    t1 = threading.Thread(target=hold_read)
                    t2 = threading.Thread(target=hold_read)
                    t1.start()
                    t2.start()
                    try:
                        holders_ready.wait(timeout=5.0)
                        with self.assertRaises(DomainError) as err:
                            s.read(lambda db: db.execute("SELECT 1").fetchone()[0])
                        self.assertEqual(err.exception.code, "busy")
                    finally:
                        release_holders.set()
                        t1.join(timeout=5.0)
                        t2.join(timeout=5.0)
                    self.assertEqual(s._read_checked_out, 0)

                with patch.object(store_mod, "LOCK_SECONDS", 0.15):
                    w_ready = threading.Event()
                    w_release = threading.Event()

                    def hold_write() -> None:
                        def cb(db: sqlite3.Connection) -> None:
                            w_ready.set()
                            w_release.wait(timeout=5.0)
                        s.write(cb)

                    tw = threading.Thread(target=hold_write)
                    tw.start()
                    try:
                        self.assertTrue(w_ready.wait(timeout=5.0))
                        with self.assertRaises(DomainError) as err:
                            s.write(lambda db: db.execute("SELECT 1").fetchone())
                        self.assertEqual(err.exception.code, "busy")
                    finally:
                        w_release.set()
                        tw.join(timeout=5.0)
                    self.assertEqual(s._write_checked_out, 0)

    def test_warm_parent_fork_allows_fresh_child_store_commits_to_persist_after_parent_close(self) -> None:
        """Finding 1a: Warm parent writer drains before fork so child's fresh Store commits survive parent close."""
        if not hasattr(os, "fork"):
            self.skipTest("POSIX fork required")
        script = """
import os, sqlite3, sys
from contextlib import closing
from pathlib import Path
from adaptive_planning.store import Store
from tests.service_fixtures import FakeClock

path = Path(sys.argv[1])
clock = FakeClock()
now = clock().isoformat()

parent_store = Store(path, clock)
for label in ("e1", "e2"):
    parent_store.write(lambda db, label=label: db.execute(
        "INSERT INTO events(kind, actor, published_at, payload) VALUES(?, 'parent', ?, '{}')", (label, now)
    ))
# Parent has a warmed idle pooled writer connection right before fork()
assert len(parent_store._all_conns) >= 1

p2c_r, p2c_w = os.pipe()
pid = os.fork()
if pid == 0:
    os.close(p2c_w)
    try:
        assert os.read(p2c_r, 16) == b"closed"
        os.close(p2c_r)
        with Store(path, clock) as child_store:
            child_store.write(lambda db: db.execute(
                "INSERT INTO events(kind, actor, published_at, payload) VALUES('e3', 'child', ?, '{}')", (now,)
            ))
            seqs = child_store.read(lambda db: [r[0] for r in db.execute("SELECT sequence FROM events ORDER BY sequence")])
            assert seqs == [1, 2, 3], f"child saw {seqs}"
    except BaseException as exc:
        print(f"CHILD_ERR: {exc!r}", flush=True)
        os._exit(1)
    os._exit(0)

os.close(p2c_r)
# Parent closes its Store (removing WAL/SHM) BEFORE child opens fresh Store
parent_store.close()
os.write(p2c_w, b"closed")
os.close(p2c_w)
_, status = os.waitpid(pid, 0)
assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"child failed: {status}"

# Reopen and verify all 3 events persisted durably!
with Store(path, clock) as reopened:
    rows = reopened.read(lambda db: db.execute("SELECT sequence, kind FROM events ORDER BY sequence").fetchall())
assert rows == [(1, "e1"), (2, "e2"), (3, "e3")], f"reopened saw {rows}"
with closing(sqlite3.connect(path)) as raw:
    raw_rows = raw.execute("SELECT sequence, kind FROM events ORDER BY sequence").fetchall()
assert raw_rows == [(1, "e1"), (2, "e2"), (3, "e3")], f"raw saw {raw_rows}"
print("WARM_FORK_OK")
"""
        with TemporaryDirectory() as td:
            path = Path(td) / "planning.sqlite"
            result = subprocess.run(
                [sys.executable, "-B", "-W", "error::ResourceWarning", "-c", script, str(path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stdout.strip(), "WARM_FORK_OK")

    def test_contended_mid_write_fork_fences_fresh_child_store_while_parent_commits(self) -> None:
        """Finding 1b: Contended fork while parent is mid-write fences fresh Store(path) in child."""
        if not hasattr(os, "fork"):
            self.skipTest("POSIX fork required")
        script = """
import os, sys
from pathlib import Path
from adaptive_planning.store import Store
from adaptive_planning.types import DomainError
from tests.service_fixtures import FakeClock

path = Path(sys.argv[1])
clock = FakeClock()
now = clock().isoformat()

with Store(path, clock) as parent_store:
    parent_store.write(lambda db: db.execute(
        "INSERT INTO events(kind, actor, published_at, payload) VALUES('e1', 'parent', ?, '{}')", (now,)
    ))
    c2p_r, c2p_w = os.pipe()

    def mid_write_fork(db):
        db.execute(
            "INSERT INTO events(kind, actor, published_at, payload) VALUES('e2', 'parent', ?, '{}')", (now,)
        )
        child = os.fork()
        if child == 0:
            os.close(c2p_r)
            return "child"
        os.close(c2p_w)
        return f"parent:{child}"

    try:
        out = parent_store.write(mid_write_fork)
    except DomainError as err:
        # Child exited mid-write transaction with DomainError("fenced")
        assert err.code == "fenced", err.code
        try:
            Store(path, clock)
            os.write(c2p_w, b"UNEXPECTED_OPEN")
        except DomainError as open_err:
            os.write(c2p_w, open_err.code.encode())
        finally:
            os.close(c2p_w)
            os._exit(0)

    assert out.startswith("parent:"), out
    child_pid = int(out.split(":")[1])
    try:
        child_result = os.read(c2p_r, 1024).decode()
    finally:
        os.close(c2p_r)
        _, status = os.waitpid(child_pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status
    assert child_result == "fenced", f"expected fenced, got {child_result!r}"
    rows = parent_store.read(lambda db: db.execute("SELECT sequence, kind FROM events ORDER BY sequence").fetchall())
    assert rows == [(1, "e1"), (2, "e2")], rows

with Store(path, clock) as verify:
    rows = verify.read(lambda db: db.execute("SELECT sequence, kind FROM events ORDER BY sequence").fetchall())
assert rows == [(1, "e1"), (2, "e2")], rows
print("CONTENDED_FORK_OK")
"""
        with TemporaryDirectory() as td:
            path = Path(td) / "planning.sqlite"
            result = subprocess.run(
                [sys.executable, "-B", "-W", "error::ResourceWarning", "-c", script, str(path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stdout.strip(), "CONTENDED_FORK_OK")

    def test_sibling_store_admission_preserves_sqlite_posix_locks(self) -> None:
        """Finding 3: Opening a sibling Store in the same process does not leave canceled SQLite locks."""
        if sys.platform not in ("darwin", "linux"):
            self.skipTest("POSIX F_GETLK probe required")
        probe_script = """
import fcntl, os, struct, sys
fd = os.open(sys.argv[1], os.O_RDWR)
try:
    if sys.platform == 'darwin':
        fl = struct.pack('qqihh', 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
        res = fcntl.fcntl(fd, fcntl.F_GETLK, fl)
        start, length, pid, ltype, whence = struct.unpack('qqihh', res)
    else:
        fl = struct.pack('hhqqii', fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0, 0)
        res = fcntl.fcntl(fd, fcntl.F_GETLK, fl)
        ltype, whence, start, length, pid, _ = struct.unpack('hhqqii', res)
    print(f'{ltype}:{fcntl.F_RDLCK}:{fcntl.F_UNLCK}')
finally:
    os.close(fd)
"""

        def probe_lock(db_path: Path) -> tuple[int, int, int]:
            out = subprocess.check_output([sys.executable, "-B", "-c", probe_script, str(db_path)], text=True).strip()
            ltype, rdlck, unlck = (int(part) for part in out.split(":"))
            return ltype, rdlck, unlck

        with TemporaryDirectory() as td:
            directory = Path(td)
            path = directory / "planning.sqlite"
            clock = FakeClock()
            now = clock().isoformat()
            store_a = Store(path, clock, host_id="sibling-host")
            store_b: Store | None = None
            try:
                store_a.write(
                    lambda db: db.execute(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('a1', 'a', ?, '{}')",
                        (now,),
                    )
                )
                self.assertEqual(store_a.read(lambda db: db.execute("SELECT COUNT(*) FROM events").fetchone()[0]), 1)
                ltype, rdlck, _ = probe_lock(path)
                self.assertEqual(ltype, rdlck)

                # Open sibling Store B in the same process (uses process-isolated copy so locks stay intact)
                store_b = Store(path, clock, host_id="sibling-host")
                ltype, rdlck, _ = probe_lock(path)
                self.assertEqual(ltype, rdlck, "Store A lost its kernel lock immediately during sibling admission")

                # Warm Store B too so TWO sibling pools hold open SQLite connections simultaneously
                store_b.write(
                    lambda db: db.execute(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('b2', 'b', ?, '{}')",
                        (now,),
                    )
                )
                self.assertEqual(store_b.read(lambda db: db.execute("SELECT COUNT(*) FROM events").fetchone()[0]), 2)
                ltype, rdlck, _ = probe_lock(path)
                self.assertEqual(ltype, rdlck)

                # Refused sibling admission (wrong host_id) with TWO warm sibling pools must neither
                # mutate files nor drop kernel locks on Store A or Store B (immediately or on next ops).
                with self.assertRaises(DomainError) as err:
                    Store(path, clock, host_id="wrong-host")
                self.assertEqual(err.exception.code, "invalid")
                ltype, rdlck, _ = probe_lock(path)
                self.assertEqual(ltype, rdlck, "Kernel POSIX lock dropped immediately on refused sibling admission")

                self.assertEqual(store_a.read(lambda db: db.execute("SELECT COUNT(*) FROM events").fetchone()[0]), 2)
                ltype, rdlck, _ = probe_lock(path)
                self.assertEqual(ltype, rdlck, "Store A lost kernel POSIX lock on read after two-sibling refusal")

                store_a.write(
                    lambda db: db.execute(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('a3', 'a', ?, '{}')",
                        (now,),
                    )
                )
                ltype, rdlck, _ = probe_lock(path)
                self.assertEqual(ltype, rdlck, "Store A lost kernel POSIX lock on write after two-sibling refusal")

                # Store B also operates cleanly with intact lock
                store_b.write(
                    lambda db: db.execute(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('b4', 'b', ?, '{}')",
                        (now,),
                    )
                )
                ltype, rdlck, _ = probe_lock(path)
                self.assertEqual(ltype, rdlck)
                self.assertEqual(store_a.get_store_sequence(), 4)
            finally:
                if store_b is not None:
                    store_b.close()
                store_a.close()

    def test_store_close_waits_for_concurrent_admission_gate(self) -> None:
        """Finding 4: Store.close() acquires shared gate_fd before closing SQLite so admission WAL copy never races."""
        with TemporaryDirectory() as td:
            directory = Path(td)
            path = directory / "planning.sqlite"
            clock = FakeClock()
            now = clock().isoformat()
            store1 = Store(path, clock)
            store1.write(
                lambda db: db.execute(
                    "INSERT INTO events(kind, actor, published_at, payload) VALUES('live-wal', 'w', ?, '{}')",
                    (now,),
                )
            )
            self.assertTrue(Path(str(path) + "-wal").exists())

            entered_wal_copy = threading.Event()
            release_wal_copy = threading.Event()
            real_copyfile = store_mod._copy_source_file

            def paused_copyfile(src, dst, *args, **kwargs):
                if str(src).endswith("-wal"):
                    entered_wal_copy.set()
                    if not release_wal_copy.wait(timeout=5.0):
                        raise RuntimeError("Timed out waiting to release WAL copy")
                return real_copyfile(src, dst, *args, **kwargs)

            store2_box: list[Store] = []
            errors: list[BaseException] = []

            def open_store2() -> None:
                try:
                    store2_box.append(Store(path, clock))
                except BaseException as exc:
                    errors.append(exc)

            close_done = threading.Event()

            def close_store1() -> None:
                try:
                    store1.close()
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    close_done.set()

            with patch.object(store_mod, "_copy_source_file", side_effect=paused_copyfile):
                t_open = threading.Thread(target=open_store2)
                t_open.start()
                self.assertTrue(entered_wal_copy.wait(timeout=5.0))

                # Call store1.close() while store2 holds LOCK_EX on gate_fd mid-WAL admission
                t_close = threading.Thread(target=close_store1)
                t_close.start()
                # store1.close() must stay blocked on gate_fd and NOT unlink -wal yet!
                self.assertFalse(close_done.wait(timeout=0.1))
                self.assertTrue(Path(str(path) + "-wal").exists())

                release_wal_copy.set()
                t_open.join(timeout=5.0)
                t_close.join(timeout=5.0)

            self.assertEqual(errors, [])
            self.assertEqual(len(store2_box), 1)
            try:
                self.assertEqual(store2_box[0].get_store_sequence(), 1)
            finally:
                store2_box[0].close()

    def test_failed_streaming_export_enospc_releases_snapshot_and_allows_maintenance(self) -> None:
        """Finding 2: ENOSPC mid-export with retained exception must not pin WAL snapshot or block maintenance."""
        with TemporaryDirectory() as td:
            directory = Path(td)
            path = directory / "planning.sqlite"
            clock = FakeClock()
            now = clock().isoformat()
            s = Store(path, clock)
            try:
                s.write(
                    lambda db: db.executemany(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('create_plan', 'u', ?, '{}')",
                        [(now,) for _ in range(600)],
                    )
                )
                self.assertEqual(s.get_store_sequence(), 600)

                real_path_open = Path.open
                write_calls = 0

                class EnospcWriter:
                    def __init__(self, inner):
                        self._inner = inner

                    def write(self, data: str) -> int:
                        nonlocal write_calls
                        write_calls += 1
                        if write_calls >= 300:
                            raise OSError(errno.ENOSPC, "No space left on device")
                        return self._inner.write(data)

                    def __enter__(self):
                        self._inner.__enter__()
                        return self

                    def __exit__(self, *args):
                        return self._inner.__exit__(*args)

                    def __getattr__(self, name: str):
                        return getattr(self._inner, name)

                def failing_open(self_path: Path, mode: str = "r", *args, **kwargs):
                    handle = real_path_open(self_path, mode, *args, **kwargs)
                    if ".planning-export-" in self_path.name and "w" in mode:
                        return EnospcWriter(handle)
                    return handle

                retained_exc: OSError | None = None
                with patch.object(Path, "open", failing_open):
                    try:
                        admin.export_database(s, directory / "export.json")
                    except OSError as exc:
                        retained_exc = exc

                self.assertIsNotNone(retained_exc)
                self.assertEqual(retained_exc.errno, errno.ENOSPC)
                self.assertEqual(s._read_checked_out, 0)
                self.assertEqual(len(s._read_idle), 0)

                # Commit event 601 while retained_exc (with its traceback) stays alive!
                s.write(
                    lambda db: db.execute(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('create_plan', 'u', ?, '{}')",
                        (now,),
                    )
                )
                # Subsequent read must immediately observe 601 (never pinned at stale 600!)
                self.assertEqual(
                    s.read(lambda db: db.execute("SELECT MAX(sequence) FROM events").fetchone()[0]),
                    601,
                )
            finally:
                s.close()

            # While retained_exc is STILL alive, WAL TRUNCATE checkpoint and maintenance normalization must succeed!
            with closing(sqlite3.connect(path, isolation_level=None)) as ckpt:
                busy, log_frames, checkpointed = ckpt.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            self.assertEqual(busy, 0)
            self.assertEqual(log_frames, checkpointed)
            with maintenance_ownership(directory):
                admin._normalize_target(path)
            self.assertIsNotNone(retained_exc)

    def test_retained_cursor_callback_failure_survives_fork_and_refused_sibling_admission(self) -> None:
        """TrackedConnection closes cursors synchronously before sqlite3_close_v2 so retained exceptions cannot leak handles."""
        if not hasattr(os, "fork"):
            self.skipTest("POSIX fork required")
        # Part A: Astra R2b fork reproducer — retained cursor exception before fork + parent close + child commit
        fork_script = """
import json, os, sqlite3, sys
from contextlib import closing
from pathlib import Path
from adaptive_planning.store import Store
from tests.service_fixtures import FakeClock

path = Path(sys.argv[1])
clock = FakeClock()
now = clock().isoformat()
parent_store = Store(path, clock, host_id="cursor-fork-host")
parent_store.write(
    lambda db: db.executemany(
        "INSERT INTO events(kind, actor, published_at, payload) VALUES(?, 'p', ?, '{}')",
        [("a", now), ("b", now)],
    )
)

saved_exc = None
def fail_with_open_cursor(db):
    cur = db.execute("SELECT * FROM events")
    cur.fetchone()
    raise RuntimeError("retained cursor boom")

try:
    parent_store.write(fail_with_open_cursor)
except RuntimeError as exc:
    saved_exc = exc

r_parent_closed, w_parent_closed = os.pipe()
r_child_done, w_child_done = os.pipe()
pid = os.fork()
if pid == 0:
    os.close(w_parent_closed)
    os.close(r_child_done)
    try:
        os.read(r_parent_closed, 1)
        os.close(r_parent_closed)
        child_store = Store(path, clock, host_id="cursor-fork-host")
        try:
            child_store.write(
                lambda db: db.execute(
                    "INSERT INTO events(kind, actor, published_at, payload) VALUES('child', 'c', ?, '{}')",
                    (now,),
                )
            )
            child_kinds = child_store.read(
                lambda db: [row[0] for row in db.execute("SELECT kind FROM events ORDER BY sequence").fetchall()]
            )
        finally:
            child_store.close()
        os.write(w_child_done, json.dumps({"ok": True, "child_kinds": child_kinds}).encode())
    except BaseException as exc:
        os.write(w_child_done, json.dumps({"ok": False, "error": repr(exc)}).encode())
    finally:
        os.close(w_child_done)
    os._exit(0)

os.close(r_parent_closed)
os.close(w_child_done)
parent_store.close()
del saved_exc
os.write(w_parent_closed, b"1")
os.close(w_parent_closed)
raw = b""
while chunk := os.read(r_child_done, 4096):
    raw += chunk
os.close(r_child_done)
_, status = os.waitpid(pid, 0)
assert os.waitstatus_to_exitcode(status) == 0
res = json.loads(raw.decode())
assert res["ok"], res
assert res["child_kinds"] == ["a", "b", "child"], res
with closing(sqlite3.connect(path, isolation_level=None)) as raw_db:
    raw_kinds = [row[0] for row in raw_db.execute("SELECT kind FROM events ORDER BY sequence").fetchall()]
assert raw_kinds == ["a", "b", "child"], raw_kinds
fresh = Store(path, clock, host_id="cursor-fork-host")
try:
    fresh_kinds = fresh.read(
        lambda db: [row[0] for row in db.execute("SELECT kind FROM events ORDER BY sequence").fetchall()]
    )
finally:
    fresh.close()
assert fresh_kinds == ["a", "b", "child"], fresh_kinds
"""
        with TemporaryDirectory() as td:
            res = subprocess.run(
                [sys.executable, "-B", "-c", fork_script, str(Path(td) / "planning.sqlite")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")

        # Part B: Without forking — retained cursor exception + refused sibling admission preserves kernel POSIX lock
        probe_script = (
            "import fcntl, os, struct, sys\n"
            "fd = os.open(sys.argv[1], os.O_RDWR)\n"
            "try:\n"
            "    fmt = 'qqihh' if sys.platform == 'darwin' else 'hhqqii'\n"
            "    fl = struct.pack('qqihh', 0x40000002, 510, 0, fcntl.F_WRLCK, os.SEEK_SET) if sys.platform == 'darwin' "
            "else struct.pack('hhqqii', fcntl.F_WRLCK, os.SEEK_SET, 0x40000002, 510, 0, 0)\n"
            "    res = fcntl.fcntl(fd, fcntl.F_GETLK, fl)\n"
            "    l_type = struct.unpack('qqihh', res)[3] if sys.platform == 'darwin' else struct.unpack('hhqqii', res)[0]\n"
            "    print(l_type, fcntl.F_RDLCK, fcntl.F_UNLCK)\n"
            "finally:\n"
            "    os.close(fd)\n"
        )
        def probe_lock(db_path: Path) -> tuple[int, int, int]:
            out = subprocess.check_output([sys.executable, "-B", "-c", probe_script, str(db_path)]).decode().strip()
            a, b, c = out.split()
            return int(a), int(b), int(c)

        with TemporaryDirectory() as td:
            path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            now = clock().isoformat()
            store = Store(path, clock, host_id="lock-cursor-host")
            try:
                store.write(
                    lambda db: db.executemany(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES(?, 'p', ?, '{}')",
                        [("a", now), ("b", now)],
                    )
                )
                saved_exc: RuntimeError | None = None
                def fail_open(db):
                    cur = db.execute("SELECT * FROM events")
                    cur.fetchone()
                    raise RuntimeError("retained cursor lock probe")
                try:
                    store.write(fail_open)
                except RuntimeError as exc:
                    saved_exc = exc
                self.assertIsNotNone(saved_exc)

                with self.assertRaises(DomainError) as err:
                    Store(path, clock, host_id="wrong-host")
                self.assertEqual(err.exception.code, "invalid")

                store.write(
                    lambda db: db.execute(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('c', 'p', ?, '{}')",
                        (now,),
                    )
                )
                ltype, rdlck, _ = probe_lock(path)
                self.assertEqual(ltype, rdlck, "Kernel POSIX lock must stay F_RDLCK after retained-cursor refusal + write")
                self.assertIsNotNone(saved_exc)
            finally:
                store.close()

    def test_store_close_blocks_past_lock_seconds_for_slow_admission(self) -> None:
        """Store.close() uses blocking LOCK_SH on gate_fd and never drops the lock on timeout during slow admission."""
        with TemporaryDirectory() as td:
            path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            now = clock().isoformat()
            store1 = Store(path, clock)
            store1.write(
                lambda db: db.execute(
                    "INSERT INTO events(kind, actor, published_at, payload) VALUES('slow-adm', 'w', ?, '{}')",
                    (now,),
                )
            )
            entered = threading.Event()
            release = threading.Event()
            real_copy = store_mod._copy_source_file

            def slow_copy(src, dst, *args, **kwargs):
                if str(src).endswith("-wal"):
                    entered.set()
                    if not release.wait(timeout=5.0):
                        raise RuntimeError("Timed out")
                return real_copy(src, dst, *args, **kwargs)

            errors: list[BaseException] = []
            store2_box: list[Store] = []
            close_done = threading.Event()

            with patch.object(store_mod, "LOCK_SECONDS", 0.15), patch.object(
                store_mod, "_copy_source_file", side_effect=slow_copy
            ):
                t_open = threading.Thread(target=lambda: store2_box.append(Store(path, clock)))
                t_open.start()
                self.assertTrue(entered.wait(timeout=5.0))

                def do_close():
                    try:
                        store1.close()
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        close_done.set()

                t_close = threading.Thread(target=do_close)
                t_close.start()
                # Wait well past LOCK_SECONDS (0.15s): close() MUST stay blocked and WAL must remain intact!
                self.assertFalse(close_done.wait(timeout=0.35))
                self.assertTrue(Path(str(path) + "-wal").exists())

                release.set()
                t_open.join(timeout=5.0)
                t_close.join(timeout=5.0)

            self.assertEqual(errors, [])
            self.assertEqual(len(store2_box), 1)
            try:
                self.assertEqual(store2_box[0].get_store_sequence(), 1)
            finally:
                store2_box[0].close()

    def test_mixed_pool_waiters_writer_wakes_immediately_when_writer_released(self) -> None:
        """Separate _read_cond/_write_cond ensure releasing a writer wakes a queued writer, not a queued reader."""
        with TemporaryDirectory() as td:
            path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            now = clock().isoformat()
            store = Store(path, clock)
            try:
                all_readers_in = threading.Barrier(store_mod._MAX_READ_POOL + 1)
                release_readers = threading.Event()
                writer1_in = threading.Event()
                release_writer1 = threading.Event()
                errors: list[BaseException] = []

                def hold_reader():
                    try:
                        def body(db):
                            all_readers_in.wait(timeout=5.0)
                            release_readers.wait(timeout=5.0)
                            return db.execute("SELECT 1").fetchone()[0]
                        store.read(body)
                    except BaseException as exc:
                        errors.append(exc)

                def hold_writer1():
                    try:
                        def body(db):
                            writer1_in.set()
                            release_writer1.wait(timeout=5.0)
                            db.execute(
                                "INSERT INTO events(kind, actor, published_at, payload) VALUES('w1', 'a', ?, '{}')",
                                (now,),
                            )
                        store.write(body)
                    except BaseException as exc:
                        errors.append(exc)

                reader_threads = [threading.Thread(target=hold_reader) for _ in range(store_mod._MAX_READ_POOL)]
                for t in reader_threads:
                    t.start()
                all_readers_in.wait(timeout=5.0)

                t_w1 = threading.Thread(target=hold_writer1)
                t_w1.start()
                self.assertTrue(writer1_in.wait(timeout=5.0))

                # Queue a 33rd reader FIRST, then queue a 2nd writer
                queued_reader_done = threading.Event()
                queued_reader_err: list[BaseException] = []
                def queued_reader():
                    try:
                        store.read(lambda db: db.execute("SELECT 1").fetchone()[0])
                    except BaseException as exc:
                        queued_reader_err.append(exc)
                    finally:
                        queued_reader_done.set()

                writer2_done = threading.Event()
                writer2_err: list[BaseException] = []
                def queued_writer2():
                    try:
                        store.write(
                            lambda db: db.execute(
                                "INSERT INTO events(kind, actor, published_at, payload) VALUES('w2', 'b', ?, '{}')",
                                (now,),
                            )
                        )
                    except BaseException as exc:
                        writer2_err.append(exc)
                    finally:
                        writer2_done.set()

                t_qr = threading.Thread(target=queued_reader)
                t_qr.start()
                time.sleep(0.05)  # Ensure 33rd reader is parked on _read_cond first
                t_w2 = threading.Thread(target=queued_writer2)
                t_w2.start()
                time.sleep(0.05)  # Ensure 2nd writer is parked on _write_cond

                # Release writer 1 while ALL 32 readers remain held! Writer 2 MUST wake immediately.
                t0 = time.monotonic()
                release_writer1.set()
                self.assertTrue(writer2_done.wait(timeout=0.5), "Queued writer missed wakeup when writer 1 released")
                elapsed = time.monotonic() - t0
                self.assertEqual(writer2_err, [])
                self.assertLess(elapsed, 0.5)
                self.assertFalse(queued_reader_done.is_set())

                # Release readers and join cleanly
                release_readers.set()
                t_w1.join(timeout=5.0)
                t_w2.join(timeout=5.0)
                t_qr.join(timeout=5.0)
                for t in reader_threads:
                    t.join(timeout=5.0)
                self.assertEqual(errors, [])
                self.assertEqual(queued_reader_err, [])
                self.assertEqual(store.get_store_sequence(), 2)
            finally:
                store.close()

    def test_fork_after_pool_population_and_mid_transaction_never_closes_inherited_handles(self) -> None:
        if not hasattr(os, "fork"):
            self.skipTest("POSIX fork required")
        # Run in a fresh single-threaded subprocess so fork() is strictly safe and warning-free.
        script = """
import json, os, sys
from pathlib import Path
from adaptive_planning.store import Store
from adaptive_planning.types import DomainError
from tests.service_fixtures import FakeClock

path = Path(sys.argv[1])
clock = FakeClock()
now = clock().isoformat()

with Store(path, clock) as s:
    # Populate both read and write pools before fork
    s.write(lambda db: db.execute(
        "INSERT INTO events(kind, actor, published_at, payload) VALUES('pre-fork', 'p', ?, '{}')", (now,)
    ))
    assert s.read(lambda db: db.execute("SELECT COUNT(*) FROM events").fetchone()[0]) == 1

    # 1. Fork while pools are populated (idle); child must fence without closing inherited handles
    r_fd, w_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r_fd)
        try:
            codes = []
            for fn in (
                lambda: s.read(lambda db: 1),
                lambda: s.write(lambda db: 1),
                lambda: s.close(),
            ):
                try:
                    fn()
                except DomainError as err:
                    codes.append(err.code)
            os.write(w_fd, json.dumps(codes).encode())
        finally:
            os._exit(0)
    os.close(w_fd)
    try:
        codes = json.loads(os.read(r_fd, 1024))
    finally:
        os.close(r_fd)
        os.waitpid(pid, 0)
    assert codes == ["fenced", "fenced", "fenced"], codes

    # 2. Fork mid-transaction inside read AND inside write
    for mode in ("read", "write"):
        r_fd, w_fd = os.pipe()
        def mid_tx(db, mode=mode):
            if mode == "write":
                db.execute(
                    "INSERT INTO events(kind, actor, published_at, payload) VALUES('mid-fork', 'p', ?, '{}')", (now,)
                )
            child = os.fork()
            if child == 0:
                os.close(r_fd)
                return "child"
            os.close(w_fd)
            return f"parent:{child}"
        try:
            out = s.read(mid_tx) if mode == "read" else s.write(mid_tx)
        except DomainError as err:
            os.write(w_fd, err.code.encode())
            os.close(w_fd)
            os._exit(0)
        assert out.startswith("parent:"), out
        child_pid = int(out.split(":")[1])
        try:
            child_code = os.read(r_fd, 1024).decode()
        finally:
            os.close(r_fd)
            os.waitpid(child_pid, 0)
        assert child_code == "fenced", child_code

    # Parent's pooled connections remain completely intact and usable
    assert s.get_store_sequence() == 2
    s.write(lambda db: db.execute(
        "INSERT INTO events(kind, actor, published_at, payload) VALUES('post-fork', 'p', ?, '{}')", (now,)
    ))
    assert s.get_store_sequence() == 3
print("FORK_OK")
"""
        with TemporaryDirectory() as td:
            path = Path(td) / "planning.sqlite"
            result = subprocess.run(
                [sys.executable, "-B", "-W", "error::ResourceWarning", "-c", script, str(path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stdout.strip(), "FORK_OK")

    def test_directory_identity_mismatch_discards_idle_connections(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            original = root / "install"
            moved = root / "moved"
            clock = FakeClock()
            s = Store(original / "planning.sqlite", clock)
            try:
                self.assertEqual(s.read(lambda db: db.execute("SELECT 1").fetchone()[0]), 1)
                self.assertEqual(len(s._all_conns), 1)
                original.rename(moved)
                original.mkdir(mode=0o700)
                with self.assertRaises(DomainError) as err:
                    s.read(lambda db: db.execute("SELECT 1").fetchone()[0])
                self.assertEqual(err.exception.code, "fenced")
                self.assertEqual(len(s._all_conns), 0)
            finally:
                s.close()

    def test_restore_and_recover_maintenance_right_after_pooled_store_close(self) -> None:
        with TemporaryDirectory() as td:
            directory = Path(td)
            with make_service(directory) as f:
                f.create(steps=(step("a"),))
                admin.backup_database(f.store, directory / "backup.sqlite")
                for _ in range(5):
                    f.store.read(lambda db: db.execute("SELECT COUNT(*) FROM plans").fetchone()[0])
            # Store is now closed; restore_database must acquire maintenance_ownership immediately
            # and eliminate redundant inspect_image calls (authority, preserved, final stage = 3)
            inspect_calls = 0
            real_inspect = store_mod.inspect_image

            def count_inspect(*args, **kwargs):
                nonlocal inspect_calls
                inspect_calls += 1
                return real_inspect(*args, **kwargs)

            with patch.object(store_mod, "inspect_image", side_effect=count_inspect):
                result = admin.restore_database(
                    Config(directory),
                    directory / "backup.sqlite",
                    preserve_current=directory / "preserved.sqlite",
                )
            self.assertIn("restore_id", result)
            self.assertEqual(inspect_calls, 3)

            # Simulate an interrupted restore right after a pooled Store closes, then recover_maintenance
            with make_service(directory) as f:
                for _ in range(4):
                    f.store.read(lambda db: db.execute("SELECT COUNT(*) FROM plans").fetchone()[0])
            target = (directory / "planning.sqlite").resolve()
            real_replace = os.replace

            def crash_on_publish(src, dst, *args, **kwargs):
                if Path(dst).resolve() == target:
                    raise OSError("synthetic publish crash")
                return real_replace(src, dst, *args, **kwargs)

            with patch("adaptive_planning.admin.os.replace", side_effect=crash_on_publish):
                with self.assertRaises(OSError):
                    admin.restore_database(
                        Config(directory),
                        directory / "backup.sqlite",
                        preserve_current=directory / "preserved2.sqlite",
                    )
            manifest = json.loads((directory / store_mod.MANIFEST_FILENAME).read_text())
            recovered = admin.recover_maintenance(
                Config(directory),
                operation_id=manifest["operation_id"],
                decision="finish",
            )
            self.assertEqual(recovered["decision"], "finish")
            self.assertFalse((directory / store_mod.MANIFEST_FILENAME).exists())


class TestFastBootAndInspectImage(unittest.TestCase):
    def test_inspect_image_uses_immutable_fast_path_without_temp_copy_when_sidecar_free(self) -> None:
        with TemporaryDirectory() as td:
            directory = Path(td)
            path = directory / "planning.sqlite"
            clock = FakeClock()
            with Store(path, clock) as s:
                s.write(
                    lambda db: db.execute(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('boot', 'u', ?, '{}')",
                        (clock().isoformat(),),
                    )
                )
            # After clean Store.close(), no -wal/-shm/-journal sidecars remain
            self.assertFalse(Path(str(path) + "-wal").exists())
            self.assertFalse(Path(str(path) + "-shm").exists())
            self.assertFalse(Path(str(path) + "-journal").exists())

            before_stat = path.lstat()
            before_entries = sorted(e.name for e in directory.iterdir())
            with patch.object(store_mod, "TemporaryDirectory", side_effect=AssertionError("Must not copy to /tmp")):
                meta = inspect_image(path)
            self.assertEqual(meta["sequence"], 1)
            after_stat = path.lstat()
            self.assertEqual((before_stat.st_size, before_stat.st_mtime_ns, before_stat.st_mode),
                             (after_stat.st_size, after_stat.st_mtime_ns, after_stat.st_mode))
            self.assertEqual(sorted(e.name for e in directory.iterdir()), before_entries)

    def test_inspect_image_falls_back_to_clone_when_wal_sidecar_exists_and_leaves_source_untouched(self) -> None:
        with TemporaryDirectory() as td:
            directory = Path(td)
            path = directory / "planning.sqlite"
            clock = FakeClock()
            with Store(path, clock) as s:
                s.write(
                    lambda db: db.execute(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('e1', 'u', ?, '{}')",
                        (clock().isoformat(),),
                    )
                )
                # Keep an active WAL connection so -wal exists with uncheckpointed event
                with closing(sqlite3.connect(path, isolation_level=None)) as raw:
                    raw.execute("PRAGMA wal_autocheckpoint = 0")
                    raw.execute("BEGIN IMMEDIATE")
                    raw.execute(
                        "INSERT INTO events(kind, actor, published_at, payload) VALUES('e2', 'u', ?, '{}')",
                        (clock().isoformat(),),
                    )
                    raw.execute("COMMIT")
                    self.assertTrue(Path(str(path) + "-wal").exists())
                    before = {e.name: (e.read_bytes(), e.lstat().st_mode) for e in directory.iterdir() if e.is_file()}
                    meta = inspect_image(path)
                    self.assertEqual(meta["sequence"], 2)
                    after = {e.name: (e.read_bytes(), e.lstat().st_mode) for e in directory.iterdir() if e.is_file()}
                    self.assertEqual(before, after)

    def test_first_boot_without_gate_admits_once_and_holds_shared_lease(self) -> None:
        with TemporaryDirectory() as td:
            directory = Path(td)
            path = directory / "planning.sqlite"
            clock = FakeClock()
            with Store(path, clock):
                pass
            (directory / GATE_FILENAME).unlink()
            self.assertFalse((directory / GATE_FILENAME).exists())

            calls = 0
            real_inspect = store_mod.inspect_image

            def counting_inspect(*args, **kwargs):
                nonlocal calls
                calls += 1
                return real_inspect(*args, **kwargs)

            with patch.object(store_mod, "inspect_image", side_effect=counting_inspect):
                with Store(path, clock) as s:
                    self.assertEqual(calls, 1, "First boot without gate must only run inspect_image once")
                    self.assertEqual(stat.S_IMODE((directory / GATE_FILENAME).lstat().st_mode), 0o600)
                    # Shared lease must still block cold maintenance_ownership while open
                    with self.assertRaises(DomainError) as err:
                        with maintenance_ownership(directory):
                            pass
                    self.assertEqual(err.exception.code, "busy")
                    self.assertEqual(s.read(lambda db: db.execute("SELECT 1").fetchone()[0]), 1)
            # After close(), maintenance_ownership succeeds
            with maintenance_ownership(directory):
                pass


class TestAdminStreamingAndMigration(unittest.TestCase):
    def test_digest_streaming_matches_direct_sha256_across_sizes(self) -> None:
        with TemporaryDirectory() as td:
            d = Path(td)
            for name, payload in (
                ("empty", b""),
                ("small", b"hello adaptive planning"),
                ("exact_1m", b"A" * (1024 * 1024)),
                ("multi_chunk", (b"0123456789abcdef" * 100000) + b"tail"),
            ):
                p = d / name
                p.write_bytes(payload)
                self.assertEqual(admin._digest(p), hashlib.sha256(payload).hexdigest(), name)

    def test_logical_identity_byte_identical_across_all_sqlite_types_batches_and_wal(self) -> None:
        with TemporaryDirectory() as td:
            d = Path(td)
            db_path = d / "types.sqlite"
            with closing(sqlite3.connect(db_path)) as db:
                db.execute("PRAGMA journal_mode=DELETE")
                db.execute("CREATE TABLE empty_tbl (id INT, txt TEXT)")
                db.execute('CREATE TABLE "quoted ""name"" tbl" (a INT, b REAL, c TEXT, d TEXT)')
                db.execute("CREATE TABLE multi_batch (k INT, v TEXT)")
                db.execute(
                    'INSERT INTO "quoted ""name"" tbl" VALUES (?, ?, ?, ?)',
                    (None, None, None, None),
                )
                db.execute(
                    'INSERT INTO "quoted ""name"" tbl" VALUES (?, ?, ?, ?)',
                    (-9007199254740991, -0.0, 'quote"slash\\nl\n\r\tctrl\x00\x1f', "Unicode: café 日本語 🚀"),
                )
                db.execute(
                    'INSERT INTO "quoted ""name"" tbl" VALUES (?, ?, ?, ?)',
                    (0, 3.141592653589793, "", "line1\u2028line2\u2029"),
                )
                # >600 rows to cross multiple fetchmany(256) batches
                db.executemany(
                    "INSERT INTO multi_batch VALUES (?, ?)",
                    [(i, f"row-{i}-é-\"quoted\"") for i in range(620)],
                )
                db.commit()

            # 1. Clean sidecar-free fast path (must not use _clone_image)
            expected_clean = _reference_logical_identity(db_path)
            with patch.object(admin, "_clone_image", side_effect=AssertionError("Must not clone sidecar-free DB")):
                actual_clean = admin._logical_identity(db_path)
            self.assertEqual(actual_clean, expected_clean)

            # 2. WAL sidecar path (must fall back to _clone_image and match reference!)
            with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA wal_autocheckpoint=0")
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT INTO multi_batch VALUES (9999, 'wal-frame-only')")
                db.execute("COMMIT")
                self.assertTrue(Path(str(db_path) + "-wal").exists())
                expected_wal = _reference_logical_identity(db_path)
                actual_wal = admin._logical_identity(db_path)
                self.assertEqual(actual_wal, expected_wal)
                self.assertNotEqual(actual_wal, expected_clean)

    def test_streaming_export_database_matches_reference_json_byte_for_byte(self) -> None:
        with TemporaryDirectory() as td:
            d = Path(td)
            with make_service(d) as f:
                p1 = f.create(steps=(step("a", review_required=True),))
                att = f.start(p1, f.assign(p1))
                cp = checkpoint()
                f.submit(p1, att, cp)
                review = Review("rev-1", cp.artifact, "passed", ("finding-1",), cp.evidence, None)
                f.service.execute(f.command("record_review", dict(step_id="a", review=review), receipt=p1))
                f.accept(p1, att, cp)
                p2 = f.create(steps=(step("b"),), creation_id="second-plan")
                now = f.clock().isoformat()
                def seed_extra(db: sqlite3.Connection) -> None:
                    db.execute(
                        "INSERT INTO resources(resource_id, host_id, kind, canonical_path, status, created_at) "
                        "VALUES('r-surv', ?, 'workspace', '/tmp/s', 'active', ?)",
                        (f.store.host_id, now),
                    )
                    db.execute(
                        "INSERT INTO resources(resource_id, host_id, kind, canonical_path, status, created_at) "
                        "VALUES('r-ret', ?, 'workspace', '/tmp/r', 'retired', ?)",
                        (f.store.host_id, now),
                    )
                    db.execute(
                        "INSERT INTO aliases(alias_id, host_id, canonical_path, resource_id, created_at) "
                        "VALUES('al-1', ?, '/tmp/s', 'r-surv', ?)",
                        (f.store.host_id, now),
                    )
                    db.execute(
                        "INSERT INTO resource_redirects(retired_id, survivor_id, created_at) VALUES('r-ret', 'r-surv', ?)",
                        (now,),
                    )
                f.store.write(seed_extra)

                out = d / "streamed-export.json"
                admin.export_database(f.store, out)
                raw = out.read_text(encoding="utf-8")
                parsed = json.loads(raw)
                # Canonical sorted-key serialization must be byte-for-byte identical to json.dumps(..., sort_keys=True)
                self.assertEqual(raw, json.dumps(parsed, sort_keys=True))
                self.assertEqual(parsed["format_version"], 1)
                self.assertEqual(len(parsed["plans"]), 2)
                self.assertEqual([a["alias_id"] for a in parsed["aliases"]], ["al-1"])
                self.assertEqual([r["retired_id"] for r in parsed["redirects"]], ["r-ret"])
                self.assertEqual(len(parsed["registry"]), 2)
                self.assertNotIn(p1.private.orchestrator_token, raw)
                self.assertNotIn(p2.private.orchestrator_token, raw)

    def test_migrate_stage_multi_orphan_with_redirects_and_refusals(self) -> None:
        fixture = Path(__file__).parent / "fixtures/service_v1.sqlite"
        with TemporaryDirectory() as td:
            d = Path(td)
            stage = d / "multi.sqlite"
            shutil.copyfile(fixture, stage)
            now = "2026-10-06T00:00:00+00:00"
            with closing(sqlite3.connect(stage, isolation_level=None)) as db:
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute("BEGIN IMMEDIATE")
                host_id, cutoff = db.execute("SELECT host_id, restore_cutoff FROM installation WHERE id=1").fetchone()
                # Add 50 orphans with redirect chains and 400 uses
                for i in range(50):
                    db.execute(
                        "INSERT INTO resources(resource_id, host_id, kind, canonical_path, status, created_at) "
                        "VALUES(?, ?, 'workspace', ?, 'active', ?)",
                        (f"surv-{i}", host_id, f"/synthetic/surv/{i}", now),
                    )
                    db.execute(
                        "INSERT INTO resources(resource_id, host_id, kind, canonical_path, status, created_at) "
                        "VALUES(?, ?, 'workspace', ?, 'retired', ?)",
                        (f"ret-{i}", host_id, f"/synthetic/ret/{i}", now),
                    )
                    db.execute(
                        "INSERT INTO resource_redirects(retired_id, survivor_id, created_at) VALUES(?, ?, ?)",
                        (f"ret-{i}", f"surv-{i}", now),
                    )
                    # Alternate declared resource between retired and survivor to exercise redirect resolution on both
                    declared = f"ret-{i}" if i % 2 == 0 else f"surv-{i}"
                    db.execute(
                        "INSERT INTO absent_host_work(absent_work_id, host_id, resource_id, scope, declared_identity, status, created_at) "
                        "VALUES(?, ?, ?, 'workspace', ?, 'unresolved', ?)",
                        (f"work-{i}", host_id, declared, f"actor-{i}", now),
                    )
                    for j in range(8):
                        member_res = f"ret-{i}" if j % 2 == 0 else f"surv-{i}"
                        db.execute(
                            "INSERT INTO resource_uses(use_id, resource_id, absent_work_id, scope, status, created_at) "
                            "VALUES(?, ?, ?, 'workspace', 'unresolved', ?)",
                            (f"use-{i}-{j}", member_res, f"work-{i}", now),
                        )
                db.execute("COMMIT")

            admin._migrate_stage(stage, {"host_id": host_id, "restore_cutoff": cutoff})

            with closing(sqlite3.connect(stage)) as db:
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(db.execute("SELECT schema_version FROM installation WHERE id=1").fetchone()[0], 2)
                for i in range(50):
                    anchor, producer = db.execute(
                        "SELECT anchor_use_id, producer_id FROM absent_host_work WHERE absent_work_id=?",
                        (f"work-{i}",),
                    ).fetchone()
                    self.assertEqual(anchor, f"use-{i}-0")
                    self.assertEqual(producer, f"migration:work-{i}")
                    members = db.execute(
                        "SELECT resource_id FROM absent_host_work_members WHERE absent_work_id=? ORDER BY resource_id",
                        (f"work-{i}",),
                    ).fetchall()
                    self.assertEqual(members, [(f"ret-{i}",), (f"surv-{i}",)])
                    decl_raw = db.execute(
                        "SELECT payload FROM host_work_declarations WHERE producer_id=?",
                        (producer,),
                    ).fetchone()[0]
                    decl = json.loads(decl_raw)
                    self.assertEqual(len(decl["members"]), 8)
                    self.assertEqual(decl["members"][0]["use_id"], f"use-{i}-0")


class TestCliLazyImports(unittest.TestCase):
    def test_help_and_init_avoid_heavy_server_imports(self) -> None:
        script = """
import json, os, sys, tempfile
from adaptive_planning.__main__ import main

mode = sys.argv[1]
if mode == 'help':
    try:
        main(['--help'])
    except SystemExit as e:
        assert e.code == 0
elif mode == 'init':
    with tempfile.TemporaryDirectory() as td:
        os.environ['ADAPTIVE_PLANNING_DATA_DIR'] = td
        assert main(['init']) == 0

heavy = [m for m in ('uvicorn', 'starlette', 'mcp', 'adaptive_planning.app', 'adaptive_planning.store') if m in sys.modules]
print(json.dumps(heavy))
"""
        for mode in ("help", "init"):
            out = subprocess.check_output([sys.executable, "-B", "-c", script, mode], text=True)
            # Last line is JSON list (init prints 'Installation initialized.' first)
            loaded = json.loads(out.strip().splitlines()[-1])
            self.assertEqual(loaded, [], f"CLI mode={mode} eagerly imported heavy modules: {loaded}")


if __name__ == "__main__":
    unittest.main()
