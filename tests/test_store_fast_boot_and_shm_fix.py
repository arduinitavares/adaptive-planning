"""Focused tests for Build 25: cached reference schema, fast inspect/boot, read-only connect, and -shm ENOENT fix."""
from __future__ import annotations

import errno
import fcntl
import gc
import os
import sqlite3
import stat
import threading
import time
import unittest
import warnings
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from adaptive_planning import store as store_mod
from adaptive_planning.schema import SCHEMA_VERSION
from adaptive_planning.store import (
    GATE_FILENAME,
    Store,
    _reference_table_info,
    admitted_image,
    inspect_image,
    maintenance_ownership,
)
from adaptive_planning.types import DomainError
from tests.service_fixtures import FakeClock


def _snapshot_dir(directory: Path) -> dict[str, tuple[int, int, int, int, bytes | str | None]]:
    """Capture mode, dev, ino, mtime_ns, and bytes/link target for every entry without touching targets."""
    snap: dict[str, tuple[int, int, int, int, bytes | str | None]] = {}
    dstat = directory.lstat()
    snap["."] = (dstat.st_mode, dstat.st_dev, dstat.st_ino, dstat.st_mtime_ns, None)
    for entry in directory.iterdir():
        st = entry.lstat()
        payload = os.readlink(entry) if entry.is_symlink() else entry.read_bytes() if entry.is_file() else None
        snap[entry.name] = (st.st_mode, st.st_dev, st.st_ino, st.st_mtime_ns, payload)
    return snap


def _make_clean_authority(directory: Path, *, host_id: str = "h-test") -> tuple[Path, str]:
    db_path = directory / "planning.sqlite"
    clock = FakeClock(datetime(2026, 10, 6, tzinfo=timezone.utc))
    with Store(db_path, clock, host_id=host_id) as store:
        epoch = store.installation_epoch()
        store.write(
            lambda db: db.execute(
                "INSERT INTO events (kind, actor, published_at, payload) VALUES (?, ?, ?, ?)",
                ("create_plan", "tester", clock().isoformat(), "{}"),
            )
        )
    # Quiesce cleanly so no sidecars remain.
    with closing(sqlite3.connect(db_path)) as raw:
        raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            sidecar.unlink()
    return db_path, epoch


class TestReferenceTableInfoCache(unittest.TestCase):
    def test_reference_table_info_cached_and_immutable(self) -> None:
        _reference_table_info.cache_clear()
        with patch("adaptive_planning.store.initialize_schema", wraps=store_mod.initialize_schema) as spy:
            first = _reference_table_info(SCHEMA_VERSION)
            second = _reference_table_info(SCHEMA_VERSION)
            v1 = _reference_table_info(1)
            v1_again = _reference_table_info(1)

        self.assertIs(first, second)
        self.assertIs(v1, v1_again)
        self.assertEqual(v1, ())
        self.assertIsInstance(first, tuple)
        self.assertGreater(len(first), 15)
        for table_name, columns in first:
            self.assertIsInstance(table_name, str)
            self.assertIsInstance(columns, tuple)
            for col in columns:
                self.assertIsInstance(col, tuple)
        # initialize_schema only executed once across repeated v2 + v1 lookups.
        self.assertEqual(spy.call_count, 1)

    def test_repeated_inspect_image_reuses_reference_cache(self) -> None:
        with TemporaryDirectory() as tmp:
            db_path, _ = _make_clean_authority(Path(tmp))
            # Prime cache once
            _reference_table_info(SCHEMA_VERSION)
            with patch("adaptive_planning.store.initialize_schema", side_effect=AssertionError("must not rebuild")):
                for _ in range(5):
                    meta = inspect_image(db_path, host_id="h-test")
                    self.assertEqual(meta["schema_version"], SCHEMA_VERSION)
                    self.assertEqual(meta["sequence"], 1)


class TestFastInspectImageImmutable(unittest.TestCase):
    def test_immutable_fast_path_leaves_source_completely_untouched(self) -> None:
        with TemporaryDirectory() as tmp:
            directory = Path(tmp) / "dir with ? # %20 space"
            directory.mkdir()
            db_path, epoch = _make_clean_authority(directory)
            # Deliberately non-0600 mode to confirm inspect_image does not chmod or touch metadata.
            os.chmod(db_path, 0o640)
            os.chmod(directory, 0o750)
            before_snap = _snapshot_dir(directory)
            before_stat = db_path.stat()

            with patch("adaptive_planning.store.admitted_image", side_effect=AssertionError("should use immutable path")):
                meta = inspect_image(db_path, host_id="h-test")

            self.assertEqual(meta["epoch"], epoch)
            self.assertEqual(meta["schema_version"], SCHEMA_VERSION)
            self.assertEqual(meta["host_id"], "h-test")
            self.assertEqual(meta["authority_kind"], "authority")
            self.assertEqual(meta["sequence"], 1)

            # Zero sidecars created and st_mtime_ns / st_ino / st_mode / bytes identical.
            for suffix in ("-wal", "-shm", "-journal"):
                self.assertFalse(Path(str(db_path) + suffix).exists())
            after_stat = db_path.stat()
            self.assertEqual(after_stat.st_mtime_ns, before_stat.st_mtime_ns)
            self.assertEqual(after_stat.st_ino, before_stat.st_ino)
            self.assertEqual(after_stat.st_mode, before_stat.st_mode)
            self.assertEqual(_snapshot_dir(directory), before_snap)

    def test_corruption_and_fk_detection_identical_to_clone_path(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Corrupt B-tree / payload bytes inside main file -> integrity_check or DatabaseError -> invalid
            corrupt_dir = root / "corrupt"
            corrupt_dir.mkdir()
            corrupt_db, _ = _make_clean_authority(corrupt_dir)
            raw = bytearray(corrupt_db.read_bytes())
            # Overwrite non-header page bytes so SQLite opens the DB and integrity_check catches corruption
            page_offset = 4096
            self.assertGreater(len(raw), page_offset + 512)
            raw[page_offset : page_offset + 512] = b"\xff" * 512
            corrupt_db.write_bytes(bytes(raw))

            with self.assertRaises(DomainError) as imm_err:
                inspect_image(corrupt_db)
            with self.assertRaises(DomainError) as clone_err:
                with admitted_image(corrupt_db):
                    pass
            self.assertEqual(imm_err.exception.code, "invalid")
            self.assertEqual(clone_err.exception.code, "invalid")

            # 2. Broken foreign key -> foreign_key_check -> invalid (both immutable and clone)
            fk_dir = root / "broken_fk"
            fk_dir.mkdir()
            fk_db, _ = _make_clean_authority(fk_dir)
            with closing(sqlite3.connect(fk_db)) as conn:
                conn.execute("PRAGMA foreign_keys = OFF")
                conn.execute(
                    "INSERT INTO steps (plan_id, step_id, definition_version) VALUES ('missing-plan', 's1', 'v1')"
                )
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            for suffix in ("-wal", "-shm", "-journal"):
                p = Path(str(fk_db) + suffix)
                if p.exists():
                    p.unlink()

            with self.assertRaises(DomainError) as imm_fk:
                inspect_image(fk_db)
            with self.assertRaises(DomainError) as clone_fk:
                with admitted_image(fk_db):
                    pass
            self.assertEqual(imm_fk.exception.code, "invalid")
            self.assertEqual(clone_fk.exception.code, "invalid")
            self.assertIn("foreign key", imm_fk.exception.message.lower())
            self.assertIn("foreign key", clone_fk.exception.message.lower())

            # 3. Truncated / garbage bytes -> invalid
            garbage = root / "garbage.sqlite"
            garbage.write_bytes(b"not a sqlite file at all")
            with self.assertRaises(DomainError) as imm_g:
                inspect_image(garbage)
            with self.assertRaises(DomainError) as clone_g:
                with admitted_image(garbage):
                    pass
            self.assertEqual(imm_g.exception.code, "invalid")
            self.assertEqual(clone_g.exception.code, "invalid")

            # 4. Missing authority table -> invalid
            missing_tbl_dir = root / "missing_tbl"
            missing_tbl_dir.mkdir()
            missing_db, _ = _make_clean_authority(missing_tbl_dir)
            with closing(sqlite3.connect(missing_db)) as conn:
                conn.execute("PRAGMA foreign_keys = OFF")
                conn.execute("DROP TABLE imports")
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            for suffix in ("-wal", "-shm", "-journal"):
                p = Path(str(missing_db) + suffix)
                if p.exists():
                    p.unlink()

            with self.assertRaises(DomainError) as imm_mt:
                inspect_image(missing_db)
            with self.assertRaises(DomainError) as clone_mt:
                with admitted_image(missing_db):
                    pass
            self.assertEqual(imm_mt.exception.code, "invalid")
            self.assertEqual(clone_mt.exception.code, "invalid")

    def test_automatic_fallback_to_clone_when_sidecar_exists_or_is_symlink(self) -> None:
        # 1. Existing uncheckpointed -wal falls back to clone, recovers WAL commits, and never mutates source.
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            db_path, _ = _make_clean_authority(directory)
            # Leave an uncheckpointed WAL commit by holding a second connection open while writing.
            keeper = sqlite3.connect(db_path, isolation_level=None)
            try:
                keeper.execute("BEGIN DEFERRED")
                keeper.execute("SELECT count(*) FROM events").fetchall()
                writer = sqlite3.connect(db_path, isolation_level=None)
                try:
                    writer.execute("PRAGMA journal_mode = WAL")
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute(
                        "INSERT INTO events (kind, actor, published_at, payload) VALUES ('wal_only', 't', '2026-10-06T00:00:00Z', '{}')"
                    )
                    writer.execute("COMMIT")
                finally:
                    writer.close()

                wal_path = Path(str(db_path) + "-wal")
                self.assertTrue(wal_path.exists())
                self.assertGreater(wal_path.stat().st_size, 0)

                before_main = db_path.read_bytes()
                before_wal = wal_path.read_bytes()

                with patch("adaptive_planning.store.admitted_image", wraps=admitted_image) as admit_spy, \
                        patch("adaptive_planning.store._file_digest", side_effect=AssertionError("inspect_image must skip digest")):
                    meta = inspect_image(db_path, host_id="h-test")

                self.assertEqual(admit_spy.call_count, 1)
                self.assertEqual(admit_spy.call_args.kwargs.get("compute_digest"), False)
                self.assertEqual(meta["sequence"], 2)
                self.assertEqual(db_path.read_bytes(), before_main)
                self.assertEqual(wal_path.read_bytes(), before_wal)
            finally:
                keeper.execute("ROLLBACK")
                keeper.close()

        # 2. Regular -journal / -shm sidecar triggers clone fallback (compute_digest=False).
        for suffix in ("-journal", "-shm"):
            with self.subTest(existing_sidecar=suffix), TemporaryDirectory() as tmp:
                directory = Path(tmp)
                db_path, _ = _make_clean_authority(directory)
                sidecar = Path(str(db_path) + suffix)
                sidecar.write_bytes(b"")
                with patch("adaptive_planning.store.admitted_image", wraps=admitted_image) as admit_spy, \
                        patch("adaptive_planning.store._file_digest", side_effect=AssertionError("must skip digest")):
                    meta = inspect_image(db_path, host_id="h-test")
                self.assertEqual(admit_spy.call_count, 1)
                self.assertEqual(meta["sequence"], 1)

        # 3. Symlink sidecar (including dangling symlink) falls back and raises invalid without touching target.
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(symlink_sidecar=suffix), TemporaryDirectory() as tmp:
                root = Path(tmp)
                directory = root / "inst"
                directory.mkdir()
                db_path, _ = _make_clean_authority(directory)
                target = root / "never-created"
                Path(str(db_path) + suffix).symlink_to(target)
                before_snap = _snapshot_dir(directory)

                with self.assertRaises(DomainError) as err:
                    inspect_image(db_path, host_id="h-test")
                self.assertEqual(err.exception.code, "invalid")
                self.assertFalse(target.exists())
                self.assertEqual(_snapshot_dir(directory), before_snap)

    def test_admitted_image_compute_digest_flag(self) -> None:
        with TemporaryDirectory() as tmp:
            db_path, _ = _make_clean_authority(Path(tmp))
            with admitted_image(db_path, host_id="h-test") as (clone, meta, digest, binding):
                self.assertTrue(clone.is_file())
                self.assertEqual(meta["sequence"], 1)
                self.assertIsInstance(digest, str)
                self.assertEqual(len(digest), 64)
                self.assertEqual(binding["encoding"], "raw-main-sha256")

            with patch("adaptive_planning.store._file_digest", side_effect=AssertionError("must not hash")):
                with admitted_image(db_path, host_id="h-test", compute_digest=False) as (clone, meta, digest, binding):
                    self.assertTrue(clone.is_file())
                    self.assertEqual(meta["sequence"], 1)
                    self.assertIsNone(digest)
                    self.assertIsNone(binding)

    def test_immutable_uri_resolves_symlinked_ancestor_before_dotdot(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Decoy DB at lexical abspath (root/planning.sqlite) vs real kernel target (root/real/planning.sqlite)
            _make_clean_authority(root, host_id="decoy-host")
            real_dir = root / "real"
            real_sub = real_dir / "sub"
            real_sub.mkdir(parents=True)
            _make_clean_authority(real_dir, host_id="real-host")

            link = root / "link"
            link.symlink_to(real_sub)
            via_symlink_ancestor = link / ".." / "planning.sqlite"

            with patch("adaptive_planning.store.admitted_image", side_effect=AssertionError("should use immutable path")):
                meta = inspect_image(via_symlink_ancestor)
            self.assertEqual(meta["host_id"], "real-host")

            # A symlink target reached through a symlinked ancestor + .. must still be refused.
            sym_db = real_dir / "sym.sqlite"
            sym_db.symlink_to(real_dir / "planning.sqlite")
            with self.assertRaises(DomainError) as err:
                inspect_image(link / ".." / "sym.sqlite")
            self.assertEqual(err.exception.code, "invalid")


class TestSingleAdmissionNoGateBoot(unittest.TestCase):
    def test_gate_blocks_maintenance_during_directory_lock_conversion(self) -> None:
        with TemporaryDirectory() as tmp:
            db_path, epoch = _make_clean_authority(Path(tmp))
            (db_path.parent / GATE_FILENAME).unlink()
            flock = store_mod._flock
            converted = False

            def convert(fd, mode, **kwargs):
                nonlocal converted
                if mode == fcntl.LOCK_SH and stat.S_ISDIR(os.fstat(fd).st_mode):
                    # Force the gap allowed by flock, then run real maintenance
                    # acquisition while the directory itself is unlocked.
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    with self.assertRaises(DomainError) as busy:
                        with maintenance_ownership(db_path.parent):
                            self.fail("Maintenance entered during bootstrap")
                    self.assertEqual(busy.exception.code, "busy")
                    converted = True
                flock(fd, mode, **kwargs)

            with patch.object(store_mod, "_flock", convert):
                with Store(db_path, FakeClock()) as store:
                    self.assertEqual(store.installation_epoch(), epoch)
            self.assertTrue(converted)

    def test_no_gate_cold_boot_calls_admit_source_once(self) -> None:
        with TemporaryDirectory() as tmp:
            db_path, expected_epoch = _make_clean_authority(Path(tmp))
            gate = db_path.parent / GATE_FILENAME
            if gate.exists():
                gate.unlink()
            self.assertFalse(gate.exists())

            calls = 0
            orig_admit = Store._admit_source

            def counted_admit(self_store: Store) -> None:
                nonlocal calls
                calls += 1
                return orig_admit(self_store)

            clock = FakeClock(datetime(2026, 10, 6, tzinfo=timezone.utc))
            with patch.object(Store, "_admit_source", counted_admit):
                with Store(db_path, clock, host_id="h-test") as store:
                    self.assertEqual(store.installation_epoch(), expected_epoch)
                    self.assertTrue(gate.exists())
                    # Directory lock was downgraded to LOCK_SH: a second Store can open concurrently,
                    # while maintenance_ownership (LOCK_EX) is busy until both Stores close.
                    with Store(db_path, clock, host_id="h-test") as second:
                        self.assertEqual(second.installation_epoch(), expected_epoch)
                    with self.assertRaises(DomainError) as maint_err:
                        with maintenance_ownership(db_path.parent):
                            pass
                    self.assertEqual(maint_err.exception.code, "busy")

            # After Store closes, maintenance_ownership succeeds immediately.
            with maintenance_ownership(db_path.parent):
                pass
            # 1 call for no-gate first Store + 1 call for gated second Store = 2 total.
            self.assertEqual(calls, 2)

    def test_no_gate_dangling_sidecar_and_dangling_gate_symlink_refused_cleanly(self) -> None:
        # 1. Missing main + dangling sidecar without gate refuses before creating gate.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            inst = root / "inst"
            inst.mkdir()
            db_path = inst / "planning.sqlite"
            Path(str(db_path) + "-wal").symlink_to(root / "missing-target")
            before = _snapshot_dir(inst)
            with self.assertRaises(DomainError) as err:
                Store(db_path, FakeClock())
            self.assertEqual(err.exception.code, "invalid")
            self.assertFalse((inst / GATE_FILENAME).exists())
            self.assertEqual(_snapshot_dir(inst), before)

        # 2. Dangling symlink at .planning-operation.lock refuses cleanly (no infinite loop).
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            inst = root / "inst"
            inst.mkdir()
            db_path = inst / "planning.sqlite"
            (inst / GATE_FILENAME).symlink_to(root / "dangling-gate-target")
            with self.assertRaises(DomainError) as err:
                Store(db_path, FakeClock())
            self.assertEqual(err.exception.code, "invalid")
            self.assertFalse((root / "dangling-gate-target").exists())

    def test_no_gate_eexist_race_recovers_cleanly(self) -> None:
        with TemporaryDirectory() as tmp:
            db_path, expected_epoch = _make_clean_authority(Path(tmp))
            gate = (db_path.parent / GATE_FILENAME).resolve()
            if gate.exists():
                gate.unlink()

            real_open = os.open
            injected = False

            def racing_open(path, flags, *args, **kwargs):
                nonlocal injected
                if not injected and Path(path).resolve() == gate and (flags & os.O_EXCL):
                    injected = True
                    # Simulate another external creator creating gate right before O_CREAT|O_EXCL.
                    fd = real_open(path, flags, *args, **kwargs)
                    os.close(fd)
                    raise FileExistsError(errno.EEXIST, "File exists", str(path))
                return real_open(path, flags, *args, **kwargs)

            with patch("adaptive_planning.store.os.open", side_effect=racing_open):
                with Store(db_path, FakeClock(), host_id="h-test") as store:
                    self.assertEqual(store.installation_epoch(), expected_epoch)
            self.assertTrue(injected)

    def test_concurrent_no_gate_cold_boot_race(self) -> None:
        with TemporaryDirectory() as tmp:
            db_path, expected_epoch = _make_clean_authority(Path(tmp))
            gate = db_path.parent / GATE_FILENAME
            if gate.exists():
                gate.unlink()

            workers = 8
            barrier = threading.Barrier(workers)
            epochs: list[str] = []
            errors: list[BaseException] = []
            lock = threading.Lock()

            def boot() -> None:
                try:
                    barrier.wait(timeout=5.0)
                    with Store(db_path, FakeClock(), host_id="h-test") as store:
                        ep = store.installation_epoch()
                        seq = store.get_store_sequence()
                        self.assertEqual(seq, 1)
                        with lock:
                            epochs.append(ep)
                except BaseException as exc:
                    with lock:
                        errors.append(exc)

            threads = [threading.Thread(target=boot) for _ in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)
                self.assertFalse(t.is_alive())

            self.assertEqual(errors, [])
            self.assertEqual(epochs, [expected_epoch] * workers)


class TestReadOnlyConnectAndShmConcurrencyFix(unittest.TestCase):
    def test_read_enforces_query_only_and_preserves_all_four_pragmas(self) -> None:
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            db_path = Path(tmp) / "planning.sqlite"
            clock = FakeClock(datetime(2026, 10, 6, tzinfo=timezone.utc))
            store = stack.enter_context(Store(db_path, clock))

            def inspect_pragmas(db: sqlite3.Connection) -> dict[str, object]:
                return {
                    "foreign_keys": db.execute("PRAGMA foreign_keys").fetchone()[0],
                    "busy_timeout": db.execute("PRAGMA busy_timeout").fetchone()[0],
                    "journal_mode": str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
                    "synchronous": db.execute("PRAGMA synchronous").fetchone()[0],
                    "query_only": db.execute("PRAGMA query_only").fetchone()[0],
                    "cache_size": db.execute("PRAGMA cache_size").fetchone()[0],
                    "temp_store": db.execute("PRAGMA temp_store").fetchone()[0],
                }

            pragmas = store.read(inspect_pragmas)
            self.assertEqual(pragmas["foreign_keys"], 1)
            self.assertEqual(pragmas["busy_timeout"], 2000)
            self.assertEqual(pragmas["journal_mode"], "wal")
            self.assertEqual(pragmas["synchronous"], 2)
            self.assertEqual(pragmas["query_only"], 1)
            self.assertEqual(pragmas["cache_size"], -65536)
            self.assertEqual(pragmas["temp_store"], 2)  # MEMORY

            # Mutations inside Store.read() are rejected by SQLite query_only=ON.
            with self.assertRaises(sqlite3.OperationalError):
                store.read(
                    lambda db: db.execute(
                        "INSERT INTO events (kind, actor, published_at, payload) VALUES ('bad', 'r', '2026-10-06T00:00:00Z', '{}')"
                    )
                )
            self.assertEqual(store.get_store_sequence(), 0)

            # Store.read() must not mutate os.umask.
            with patch("adaptive_planning.store.os.umask", side_effect=AssertionError("read must not call os.umask")):
                self.assertEqual(store.read(lambda db: db.execute("SELECT 1").fetchone()[0]), 1)

            # Zero-arg _connect() compatibility for callers and patched tests.
            with closing(store._connect()) as rw_conn:
                self.assertEqual(rw_conn.execute("PRAGMA query_only").fetchone()[0], 0)
                self.assertEqual(rw_conn.execute("PRAGMA synchronous").fetchone()[0], 2)
                self.assertEqual(str(rw_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")

            orig_connect = store._connect
            patched_calls = 0

            def zero_arg_patch():
                nonlocal patched_calls
                patched_calls += 1
                return orig_connect()

            with patch.object(store, "_connect", zero_arg_patch):
                self.assertEqual(store.read(lambda db: db.execute("SELECT 42").fetchone()[0]), 42)
            self.assertEqual(patched_calls, 1)

            # Class-level zero-arg _connect(self) patches must also fall back cleanly.
            orig_cls_connect = Store._connect
            class_patched_calls = 0

            def class_zero_arg_patch(self_store: Store):
                nonlocal class_patched_calls
                class_patched_calls += 1
                return orig_cls_connect(self_store)

            with patch.object(Store, "_connect", class_zero_arg_patch):
                self.assertEqual(store.read(lambda db: db.execute("SELECT 99").fetchone()[0]), 99)
            self.assertEqual(class_patched_calls, 1)

    def test_pre_connect_permission_drift_and_readonly_recovery_and_symlinked_sidecar_refusal(self) -> None:
        clock = FakeClock(datetime(2026, 10, 6, tzinfo=timezone.utc))
        now = clock().isoformat()

        # 1. Permission drift (0755 dir, 0644 db) with a large write spilling to WAL:
        #    dir, db, and WAL must already be private (0700/0600) DURING the callback before COMMIT.
        with TemporaryDirectory() as tmp:
            inst = Path(tmp) / "inst_drift"
            db_path = inst / "planning.sqlite"
            with Store(db_path, clock) as store:
                os.chmod(inst, 0o755)
                os.chmod(db_path, 0o644)
                observed: dict[str, int] = {}

                def large_write(db: sqlite3.Connection) -> None:
                    # Shrink page cache so uncommitted pages genuinely spill to -wal before commit.
                    db.execute("PRAGMA cache_size = 16")
                    big_payload = '{"pad":"' + ("a" * 8000) + '"}'
                    db.executemany(
                        "INSERT INTO events (kind, actor, published_at, payload) VALUES (?, ?, ?, ?)",
                        [("spill", "tester", now, big_payload) for _ in range(40)],
                    )
                    observed["dir"] = stat.S_IMODE(os.stat(inst).st_mode)
                    observed["db"] = stat.S_IMODE(os.stat(db_path).st_mode)
                    wal = Path(str(db_path) + "-wal")
                    shm = Path(str(db_path) + "-shm")
                    self.assertTrue(wal.exists(), "large write should create WAL before commit")
                    self.assertGreater(wal.stat().st_size, 0, "large write should spill uncommitted pages to WAL")
                    observed["wal"] = stat.S_IMODE(os.stat(wal).st_mode)
                    if shm.exists():
                        observed["shm"] = stat.S_IMODE(os.stat(shm).st_mode)

                store.write(large_write)
                self.assertEqual(observed["dir"], 0o700)
                self.assertEqual(observed["db"], 0o600)
                self.assertEqual(observed["wal"], 0o600)
                if "shm" in observed:
                    self.assertEqual(observed["shm"], 0o600)

        # 2. Loose permissions (0755 dir, 0644 db) are repaired even when the write callback raises.
        with TemporaryDirectory() as tmp:
            inst = Path(tmp) / "inst_fail"
            db_path = inst / "planning.sqlite"
            with Store(db_path, clock) as store:
                os.chmod(inst, 0o755)
                os.chmod(db_path, 0o644)

                def failing_cb(db: sqlite3.Connection) -> None:
                    raise RuntimeError("callback boom")

                with self.assertRaisesRegex(RuntimeError, "callback boom"):
                    store.write(failing_cb)

                self.assertEqual(stat.S_IMODE(os.stat(inst).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.stat(db_path).st_mode), 0o600)

        # 3. Read-only drift (0500 dir, 0400 db) is repaired pre-connect and write commits cleanly.
        with TemporaryDirectory() as tmp:
            inst = Path(tmp) / "inst_ro"
            db_path = inst / "planning.sqlite"
            try:
                with Store(db_path, clock) as store:
                    os.chmod(db_path, 0o400)
                    os.chmod(inst, 0o500)
                    store.write(
                        lambda db: db.execute(
                            "INSERT INTO events (kind, actor, published_at, payload) VALUES ('ro_fixed', 't', ?, '{}')",
                            (now,),
                        )
                    )
                    self.assertEqual(store.get_store_sequence(), 1)
                    self.assertEqual(stat.S_IMODE(os.stat(inst).st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(os.stat(db_path).st_mode), 0o600)
            finally:
                if inst.exists():
                    os.chmod(inst, 0o700)
                if db_path.exists():
                    os.chmod(db_path, 0o600)

        # 4. Symlinked sidecars (-wal, -shm, -journal) are refused BEFORE os.chmod,
        #    leaving unrelated target mode (0644) untouched and failing cleanly.
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(symlink_sidecar=suffix), TemporaryDirectory() as tmp:
                root = Path(tmp)
                inst = root / "inst_sym"
                db_path = inst / "planning.sqlite"
                unrelated = root / "unrelated-target.txt"
                unrelated.write_bytes(b"keep-mode-0644")
                os.chmod(unrelated, 0o644)

                with Store(db_path, clock) as store:
                    sidecar = Path(str(db_path) + suffix)
                    if sidecar.exists():
                        sidecar.unlink()
                    sidecar.symlink_to(unrelated)

                    chmod_targets: list[Path] = []
                    real_chmod = os.chmod

                    def recording_chmod(target, mode, *args, **kwargs):
                        chmod_targets.append(Path(target))
                        return real_chmod(target, mode, *args, **kwargs)

                    with patch("os.chmod", side_effect=recording_chmod):
                        with self.assertRaises(DomainError) as err:
                            store.write(
                                lambda db: db.execute(
                                    "INSERT INTO events (kind, actor, published_at, payload) VALUES ('blocked', 't', ?, '{}')",
                                    (now,),
                                )
                            )
                    self.assertEqual(err.exception.code, "invalid")
                    self.assertEqual(stat.S_IMODE(os.stat(unrelated).st_mode), 0o644)
                    self.assertEqual(unrelated.read_bytes(), b"keep-mode-0644")
                    self.assertFalse(
                        any(t.name == sidecar.name or t.resolve() == unrelated.resolve() for t in chmod_targets),
                        f"os.chmod must never be called on symlinked sidecar or its target: {chmod_targets}",
                    )
                    # Clean up planted symlink and confirm no write landed.
                    sidecar.unlink()
                    self.assertEqual(store.get_store_sequence(), 0)

        # 5. Dangling symlink sidecar is also refused before os.chmod without creating target.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            inst = root / "inst_dangling"
            db_path = inst / "planning.sqlite"
            dangling_target = root / "never-created"
            with Store(db_path, clock) as store:
                sidecar = Path(str(db_path) + "-shm")
                sidecar.symlink_to(dangling_target)
                with self.assertRaises(DomainError) as err:
                    store.write(
                        lambda db: db.execute(
                            "INSERT INTO events (kind, actor, published_at, payload) VALUES ('blocked', 't', ?, '{}')",
                            (now,),
                        )
                    )
                self.assertEqual(err.exception.code, "invalid")
                self.assertFalse(dangling_target.exists())
                sidecar.unlink()
                self.assertEqual(store.get_store_sequence(), 0)

        # 6. Missing/moved main DB before Store.write() raises DomainError(invalid) without creating a blank DB.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            inst = root / "inst_missing_before"
            db_path = inst / "planning.sqlite"
            moved = root / "moved-away.sqlite"
            with Store(db_path, clock) as store:
                db_path.rename(moved)
                self.assertFalse(db_path.exists())
                callback_ran = False

                def should_not_run(db: sqlite3.Connection) -> None:
                    nonlocal callback_ran
                    callback_ran = True

                with self.assertRaises(DomainError) as err:
                    store.write(should_not_run)
                self.assertEqual(err.exception.code, "invalid")
                self.assertFalse(callback_ran)
                self.assertFalse(db_path.exists(), "must not create a blank SQLite file when main DB is missing")

        # 7. Moving main DB during the write callback causes pre-commit enforcement to fail and roll back.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            inst = root / "inst_missing_during"
            db_path = inst / "planning.sqlite"
            moved = root / "moved-mid-write.sqlite"
            with Store(db_path, clock) as store:
                def move_during_write(db: sqlite3.Connection) -> None:
                    db.execute(
                        "INSERT INTO events (kind, actor, published_at, payload) VALUES ('uncommitted', 't', ?, '{}')",
                        (now,),
                    )
                    db_path.rename(moved)

                with self.assertRaises(DomainError) as err:
                    store.write(move_during_write)
                self.assertEqual(err.exception.code, "invalid")
                self.assertFalse(db_path.exists())
                # Restoring the moved file shows the uncommitted write was rolled back.
                moved.rename(db_path)
                self.assertEqual(store.get_store_sequence(), 0)

    def test_enforce_file_permissions_ignores_only_transient_sidecar_enoent(self) -> None:
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            db_path = (Path(tmp) / "planning.sqlite").resolve()
            clock = FakeClock(datetime(2026, 10, 6, tzinfo=timezone.utc))
            store = stack.enter_context(Store(db_path, clock))
            wal = Path(str(db_path) + "-wal")
            shm = Path(str(db_path) + "-shm")
            wal.write_bytes(b"")
            shm.write_bytes(b"")
            real_chmod = os.chmod

            # 1. ENOENT on -shm and -wal during chmod is cleanly ignored.
            ignored_targets: list[Path] = []

            def enoent_sidecars(target, mode, *args, **kwargs):
                target_path = Path(target).resolve()
                if target_path in (wal, shm):
                    ignored_targets.append(target_path)
                    raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(target))
                return real_chmod(target, mode, *args, **kwargs)

            with patch("os.chmod", side_effect=enoent_sidecars):
                store._enforce_file_permissions()
            self.assertEqual(set(ignored_targets), {wal, shm})

            # 2. Non-ENOENT OSError (EPERM) on -shm STILL raises DomainError(invalid).
            def eperm_shm(target, mode, *args, **kwargs):
                if Path(target).resolve() == shm:
                    raise PermissionError(errno.EPERM, "Operation not permitted", str(target))
                return real_chmod(target, mode, *args, **kwargs)

            with patch("os.chmod", side_effect=eperm_shm):
                with self.assertRaises(DomainError) as err:
                    store._enforce_file_permissions()
                self.assertEqual(err.exception.code, "invalid")

            # 3. ENOENT on main .sqlite file is NEVER ignored.
            def enoent_main(target, mode, *args, **kwargs):
                if Path(target).resolve() == db_path:
                    raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(target))
                return real_chmod(target, mode, *args, **kwargs)

            with patch("os.chmod", side_effect=enoent_main):
                with self.assertRaises(DomainError) as err:
                    store._enforce_file_permissions()
                self.assertEqual(err.exception.code, "invalid")

            # 4. ENOENT on parent directory is NEVER ignored.
            def enoent_dir(target, mode, *args, **kwargs):
                if Path(target).resolve() == db_path.parent:
                    raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(target))
                return real_chmod(target, mode, *args, **kwargs)

            with patch("os.chmod", side_effect=enoent_dir):
                with self.assertRaises(DomainError) as err:
                    store._enforce_file_permissions()
                self.assertEqual(err.exception.code, "invalid")

    def test_concurrent_writer_and_eight_readers_zero_shm_crashes_and_zero_resource_warnings(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error", ResourceWarning)
            with TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "planning.sqlite"
                clock = FakeClock(datetime(2026, 10, 6, tzinfo=timezone.utc))
                now = clock().isoformat()

                with Store(db_path, clock) as store:
                    store.write(
                        lambda db: db.execute(
                            "INSERT INTO events (kind, actor, published_at, payload) VALUES (?, ?, ?, ?)",
                            ("seed", "test", now, "{}"),
                        )
                    )

                    stop = threading.Event()
                    barrier = threading.Barrier(9)
                    errors: list[BaseException] = []
                    err_lock = threading.Lock()
                    writes_done = 0
                    reads_done = [0] * 8

                    def writer() -> None:
                        nonlocal writes_done
                        barrier.wait(timeout=5.0)
                        while not stop.is_set() and writes_done < 120:
                            try:
                                store.write(
                                    lambda db: db.execute(
                                        "INSERT INTO events (kind, actor, published_at, payload) VALUES (?, ?, ?, ?)",
                                        ("tick", "writer", now, "{}"),
                                    )
                                )
                                writes_done += 1
                            except BaseException as exc:
                                with err_lock:
                                    errors.append(exc)
                                break
                        stop.set()

                    def reader(idx: int) -> None:
                        barrier.wait(timeout=5.0)
                        local_reads = 0
                        while not stop.is_set():
                            try:
                                seq = store.read(lambda db: db.execute("SELECT MAX(sequence) FROM events").fetchone()[0])
                                self.assertGreaterEqual(seq, 1)
                                local_reads += 1
                            except BaseException as exc:
                                with err_lock:
                                    errors.append(exc)
                                break
                        reads_done[idx] = local_reads

                    threads = [threading.Thread(target=writer)] + [
                        threading.Thread(target=reader, args=(i,)) for i in range(8)
                    ]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(timeout=20.0)
                        self.assertFalse(t.is_alive())

                    self.assertEqual(errors, [])
                    self.assertEqual(writes_done, 120)
                    self.assertGreater(sum(reads_done), 0)
                    self.assertEqual(store.get_store_sequence(), 121)

            gc.collect()


if __name__ == "__main__":
    unittest.main()
