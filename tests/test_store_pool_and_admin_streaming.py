"""Focused tests for Store connection pooling, fast boot, admin streaming/migration, and CLI lazy imports."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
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

    def test_read_pool_cap_closes_overflow_connections(self) -> None:
        with TemporaryDirectory() as td:
            path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            with patch.object(store_mod, "_MAX_READ_POOL", 2):
                with Store(path, clock) as s:
                    barrier = threading.Barrier(5)

                    def read_with_barrier() -> int:
                        def cb(db: sqlite3.Connection) -> int:
                            val = db.execute("SELECT 1").fetchone()[0]
                            barrier.wait(timeout=5.0)
                            return val
                        return s.read(cb)

                    with ThreadPoolExecutor(max_workers=5) as pool:
                        results = [f.result() for f in [pool.submit(read_with_barrier) for _ in range(5)]]
                    self.assertEqual(results, [1] * 5)
                    self.assertEqual(len(s._read_idle), 2)
                    self.assertEqual(len(s._all_conns), 2)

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
