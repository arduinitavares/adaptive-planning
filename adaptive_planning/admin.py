"""Explicit local installation: the only place a service credential is ever generated."""
from __future__ import annotations

import errno
import os
import re
import secrets
import stat
import json
import sqlite3
import uuid
import tempfile
import time
import shutil
import hashlib
from contextlib import contextmanager
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from adaptive_planning.config import Config
from adaptive_planning.types import DomainError

TOKEN_FILENAME = "service-token"
_MAX_TOKEN_FILE_BYTES = 1024
_TOKEN = re.compile(rb"[\x21-\x7e]{32,512}")


def _token_path(config: Config) -> Path:
    return config.data_dir / TOKEN_FILENAME


def initialize_installation(config: Config) -> None:
    """Create the data directory and a private random credential if none exists.

    An existing credential is validated and preserved byte for byte, never regenerated.
    """
    try:
        load_service_token(config)
        return
    except DomainError as error:
        if error.code != "not_initialized":
            raise
    try:
        config.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _publish_token(config.data_dir, _token_path(config))
    except OSError:
        raise DomainError("init_failed", "The service data directory could not be initialized.") from None
    load_service_token(config)


def _publish_token(directory: Path, path: Path) -> None:
    # The complete private file is created under a temporary name and hard-linked into place:
    # readers never see a partial credential and a concurrent initializer cannot overwrite it.
    temporary = directory / f".{TOKEN_FILENAME}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(secrets.token_urlsafe(32).encode("ascii"))
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)


def load_service_token(config: Config) -> str:
    """Read the existing credential; never creates one. Errors never include path or content."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(_token_path(config), flags)
    except FileNotFoundError:
        raise DomainError("not_initialized", "Service credential is not initialized; run explicit initialization.") from None
    except OSError:
        raise _insecure() from None
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode):
            raise _insecure()
        if os.name != "nt" and (details.st_uid != os.geteuid() or details.st_mode & 0o177):
            raise _insecure()
        if details.st_size > _MAX_TOKEN_FILE_BYTES:
            raise _invalid()
        content = b""
        while len(content) <= _MAX_TOKEN_FILE_BYTES:
            chunk = os.read(descriptor, _MAX_TOKEN_FILE_BYTES + 1 - len(content))
            if not chunk:
                break
            content += chunk
    except OSError:
        raise _insecure() from None
    finally:
        os.close(descriptor)
    token = content.removesuffix(b"\n").removesuffix(b"\r")
    if len(content) > _MAX_TOKEN_FILE_BYTES or _TOKEN.fullmatch(token) is None:
        raise _invalid()
    return token.decode("ascii")


def _insecure() -> DomainError:
    return DomainError(
        "insecure_credential", "Service credential must be a regular private file owned by the service user."
    )


def _invalid() -> DomainError:
    return DomainError("invalid_credential", "Service credential content is not valid.")


BACKUP_SECONDS = 10.0
MANIFEST_FILENAME = ".planning-maintenance.json"


def _destination(authority: Path, destination: Path) -> Path:
    from adaptive_planning.store import GATE_FILENAME
    destination = Path(destination)
    destination = destination.parent.resolve() / destination.name
    reserved = {authority, authority.parent / TOKEN_FILENAME,
                authority.parent / GATE_FILENAME, authority.parent / MANIFEST_FILENAME}
    reserved.update(Path(str(authority) + suffix) for suffix in ("-wal", "-shm", "-journal"))
    if not destination.parent.is_dir():
        raise DomainError("invalid", "Administrator destination parent does not exist")
    same_directory = destination.parent.samefile(authority.parent)
    reserved_name = destination.name.casefold() in {path.name.casefold() for path in reserved}
    if (same_directory and reserved_name) or destination.exists() or destination.is_symlink():
        raise DomainError("invalid", "Administrator destination is reserved or already exists")
    return destination


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_file(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def _publish(stage: Path, destination: Path) -> None:
    _fsync_file(stage)
    try:
        os.link(stage, destination)
    except FileExistsError as error:
        raise DomainError("invalid", "Administrator destination was claimed concurrently") from error
    try:
        _fsync_directory(destination.parent)
    except OSError as error:
        raise DomainError("durability_uncertain", "Valid artifact was published; directory durability is uncertain") from error


def _stage(directory: Path, prefix: str) -> Path:
    descriptor, name = tempfile.mkstemp(dir=directory, prefix=prefix)
    os.fchmod(descriptor, 0o600)
    os.close(descriptor)
    return Path(name)


@contextmanager
def _clone_image(authority: Path):
    with tempfile.TemporaryDirectory(prefix="planning-cold-copy-") as name:
        directory = Path(name)
        os.chmod(directory,0o700)
        clone = directory / "image.sqlite"
        for suffix in ("", "-wal", "-shm", "-journal"):
            source = Path(str(authority) + suffix)
            if source.is_symlink():
                raise DomainError("invalid", "Installation image or sidecar cannot be a symlink")
            if source.exists():
                if not source.is_file():
                    raise DomainError("invalid", "Installation sidecar is not regular")
                if suffix == '-shm':
                    continue
                target = Path(str(clone) + suffix)
                shutil.copyfile(source,target)
                os.chmod(target,0o600)
        yield clone


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


_IDENTITY_JSON_ENCODE = json.JSONEncoder(sort_keys=True).encode


def _unlink_sqlite_files(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def _has_no_sidecars_regular(path: Path) -> bool:
    """Validate path and sidecars; return True iff path is a nonempty regular file with no sidecars."""
    path = Path(path)
    has_sidecar = False
    for suffix in ("", "-wal", "-shm", "-journal"):
        source = Path(str(path) + suffix)
        if source.is_symlink():
            raise DomainError("invalid", "Installation image or sidecar cannot be a symlink")
        if source.exists():
            if not source.is_file():
                raise DomainError("invalid", "Installation sidecar is not regular")
            if suffix:
                has_sidecar = True
    if has_sidecar or not path.exists():
        return False
    return path.stat().st_size > 0


def _stream_logical_identity(db: sqlite3.Connection, *, original_metadata: dict | None = None) -> str:
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("PRAGMA cache_size=-65536")
    target_cutoff = None
    if original_metadata is not None:
        target_cutoff = original_metadata["restore_cutoff"]
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND lower(name)='installation'"
        ).fetchone() is None:
            raise sqlite3.OperationalError("no such table: installation")
        db.execute("SELECT authority_kind, restore_cutoff, ? FROM installation LIMIT 0", (target_cutoff,))
        if target_cutoff is not None and not isinstance(target_cutoff, (str, bytes)):
            target_cutoff = db.execute("SELECT CAST(? AS TEXT)", (target_cutoff,)).fetchone()[0]
    schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
    encode = _IDENTITY_JSON_ENCODE
    hasher = hashlib.sha256()
    hasher.update(b"[")
    hasher.update(encode(schema).encode())
    hasher.update(b", [")
    first_table = True
    for (name,) in tables:
        if first_table:
            first_table = False
        else:
            hasher.update(b", ")
        hasher.update(b"[")
        hasher.update(encode(name).encode())
        hasher.update(b", [")
        quoted = '"' + name.replace('"', '""') + '"'
        with closing(db.execute(f"SELECT rowid,* FROM {quoted} ORDER BY rowid")) as cursor:
            kind_idx = cutoff_idx = None
            if original_metadata is not None and name.lower() == "installation":
                cols = [col[0].lower() for col in cursor.description]
                kind_idx = cols.index("authority_kind", 1)
                cutoff_idx = cols.index("restore_cutoff", 1)
            first_batch = True
            while True:
                batch = cursor.fetchmany(128)
                if not batch:
                    break
                if kind_idx is not None:
                    updated = []
                    for row in batch:
                        mutable = list(row)
                        mutable[kind_idx] = "authority"
                        mutable[cutoff_idx] = target_cutoff
                        updated.append(mutable)
                    batch = updated
                if first_batch:
                    first_batch = False
                else:
                    hasher.update(b", ")
                hasher.update(memoryview(encode(batch).encode())[1:-1])
        hasher.update(b"]]")
    hasher.update(b"]]")
    return hasher.hexdigest()


@contextmanager
def _open_cold_image(path: Path):
    """Read a quiesced image directly, or replay its sidecars on a private copy."""
    path = Path(path)
    if _has_no_sidecars_regular(path):
        resolved = Path(os.path.realpath(path.parent)) / path.name
        if resolved.is_symlink() or not resolved.is_file():
            raise DomainError("invalid", "Installation image or sidecar cannot be a symlink")
        uri = resolved.as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            yield db
    else:
        with _clone_image(path) as clone, closing(sqlite3.connect(clone)) as db:
            yield db


def _logical_identity(path: Path, *, original_metadata: dict | None = None) -> str:
    """Bind a quiesced main/WAL image across SQLite journal normalization."""
    with _open_cold_image(path) as db:
        return _stream_logical_identity(db, original_metadata=original_metadata)


def _manifest_write(directory: Path, manifest: dict) -> None:
    temporary=_stage(directory,".planning-manifest-")
    try:
        with temporary.open('w') as handle:
            json.dump(manifest,handle,sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary,directory/MANIFEST_FILENAME)
        _fsync_directory(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _normalize_target(authority: Path) -> None:
    with closing(sqlite3.connect(authority,timeout=2,isolation_level=None)) as db:
        db.execute('PRAGMA busy_timeout=2000')
        busy,*_=db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if busy:
            raise DomainError('busy','Target checkpoint could not drain')
        if db.execute('PRAGMA journal_mode=DELETE').fetchone()[0]!='delete':
            raise DomainError('busy','Target journal normalization failed')
    _fsync_file(authority)
    _fsync_directory(authority.parent)


def _complete_manifest(directory: Path, manifest: dict) -> None:
    """Remove the serving fence only after durable completion; retain it on uncertainty."""
    try:
        (directory/MANIFEST_FILENAME).unlink()
        _fsync_directory(directory)
    except BaseException:
        _manifest_write(directory,manifest)
        raise


def _retain_backup(directory: Path, manifest: dict) -> tuple[Path, dict]:
    """Only publish a private copy after proving it contains the original history."""
    from adaptive_planning.store import inspect_image
    expected = manifest["preserved_sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise DomainError("invalid", "Invalid preservation digest")
    retained = directory / f".planning-preserved-{expected}.sqlite"

    def verify(image: Path) -> dict:
        if image.is_symlink() or not image.is_file() or _digest(image) != expected:
            raise DomainError("invalid", "Preserved backup does not match the maintenance record")
        metadata = inspect_image(image, versions=(1, 2), authority_kind="backup", host_id=manifest["host_id"])
        # A legacy writer could record the digest of an already rotated backup.
        if _logical_identity(image, original_metadata=manifest["original_metadata"]) != manifest["original_identity"]:
            raise DomainError("invalid", "Preserved image is not the recorded original")
        return metadata

    if retained.exists() or retained.is_symlink():
        return retained, verify(retained)
    source = Path(manifest["preserved"])
    if source.is_symlink() or not source.is_file():
        raise DomainError("invalid", "Missing or unsafe preservation image")
    stage = _stage(directory, ".planning-retain-")
    try:
        shutil.copyfile(source, stage)
        metadata = verify(stage)
        _publish(stage, retained)
        return retained, metadata
    finally:
        stage.unlink(missing_ok=True)


def _replace_authority(authority: Path, stage: Path, preserved: Path, metadata: dict, kind: str,
                       preserved_digest: str) -> dict:
    from adaptive_planning.store import inspect_image
    original_identity = _logical_identity(authority)
    stage_sha256 = _digest(stage)
    stage_metadata = inspect_image(stage)
    manifest = dict(
        format=1, operation_id=uuid.uuid4().hex, kind=kind, host_id=metadata['host_id'],
        target=str(authority), stage=str(stage), preserved=str(preserved), phase='prepared',
        original_metadata=metadata, original_identity=original_identity,
        original_file_identity=[authority.stat().st_dev, authority.stat().st_ino],
        preserved_sha256=preserved_digest, stage_sha256=stage_sha256,
        stage_metadata=stage_metadata,
    )
    _, manifest["preserved_metadata"] = _retain_backup(authority.parent, manifest)
    if stage.is_symlink():
        raise DomainError("invalid", "Staged authority cannot be a symlink")
    _fsync_file(stage)
    if stage.is_symlink() or _digest(stage) != stage_sha256:
        raise DomainError("invalid", "Staged authority changed before publication")
    _manifest_write(authority.parent,manifest)
    _normalize_target(authority)
    manifest['phase']='normalized'
    _manifest_write(authority.parent,manifest)
    os.replace(stage,authority)
    _fsync_directory(authority.parent)
    manifest['phase']='published'
    _manifest_write(authority.parent,manifest)
    _complete_manifest(authority.parent,manifest)
    return manifest


def recover_maintenance(config: Config, *, operation_id: str, decision: str) -> dict:
    from adaptive_planning.store import inspect_image,maintenance_ownership
    authority=config.data_dir.resolve()/'planning.sqlite'
    with maintenance_ownership(authority.parent):
        manifest_path=authority.parent/MANIFEST_FILENAME
        try:
            manifest=json.loads(manifest_path.read_text())
            if (manifest['format']!=1 or manifest['operation_id']!=operation_id or
                    manifest['target']!=str(authority) or decision not in ('finish','rollback') or
                    manifest['phase'] not in ('prepared','normalized','published') or
                    manifest.get('resolution_decision',decision)!=decision):
                raise ValueError('Operation mismatch')
            stage=Path(manifest['stage'])
            if stage.parent!=authority.parent:
                raise ValueError('Image mismatch')
            preserved, _ = _retain_backup(authority.parent, manifest)
            inspect_image(authority,versions=(1,2),host_id=manifest['host_id'])
            current=_logical_identity(authority)
            is_original=current==manifest['original_identity']
            authority_digest=_digest(authority)
            is_published=authority_digest==manifest['stage_sha256']
            resolution=manifest.get('resolution_stage')
            is_rollback=bool(resolution and authority_digest==manifest['resolution_sha256'])
            if not (is_original or is_published or is_rollback):
                raise ValueError('Current authority is not a recorded adjacent phase')
            if decision=='finish':
                if not is_published:
                    if stage.is_symlink() or _digest(stage)!=manifest['stage_sha256']:
                        raise ValueError('Stage mismatch')
                    inspect_image(stage,host_id=manifest['host_id'])
                    _normalize_target(authority)
                    manifest['resolution_decision']='finish'
                    _manifest_write(authority.parent,manifest)
                    os.replace(stage,authority)
                    _fsync_directory(authority.parent)
            elif not is_rollback:
                if resolution is None:
                    rollback=_stage(authority.parent,'.planning-rollback-')
                    shutil.copyfile(preserved,rollback)
                    with closing(sqlite3.connect(rollback)) as db,db:
                        db.execute("UPDATE installation SET authority_kind='authority',restore_cutoff=?",(manifest['original_metadata']['restore_cutoff'],))
                    inspect_image(rollback,versions=(1,2),host_id=manifest['host_id'])
                    if _logical_identity(rollback)!=manifest['original_identity']:
                        raise ValueError('Preserved authority does not match original')
                    _fsync_file(rollback)
                    manifest.update(resolution_decision='rollback',resolution_stage=str(rollback),resolution_sha256=_digest(rollback))
                    _manifest_write(authority.parent,manifest)
                else:
                    rollback=Path(resolution)
                    if rollback.parent!=authority.parent or rollback.is_symlink() or _digest(rollback)!=manifest['resolution_sha256']:
                        raise ValueError('Rollback stage mismatch')
                _normalize_target(authority)
                os.replace(rollback,authority)
                _fsync_directory(authority.parent)
            _complete_manifest(authority.parent,manifest)
            stage.unlink(missing_ok=True)
            return dict(operation_id=operation_id,decision=decision)
        except (KeyError,ValueError,TypeError,OSError,sqlite3.DatabaseError) as error:
            if isinstance(error,OSError) and not isinstance(error,FileNotFoundError):
                raise
            raise DomainError('invalid','Maintenance operation or image proof is invalid') from error


def _copy(source, stage: Path, *, retain_cutoff: bool = False, verify: bool = True) -> dict | None:
    from adaptive_planning.store import inspect_image
    deadline = time.monotonic() + BACKUP_SECONDS
    def progress(status, remaining, total):
        if time.monotonic() >= deadline:
            raise DomainError("busy", "Coherent backup deadline expired")
    progress(0, 0, 0)
    with closing(sqlite3.connect(stage)) as target:
        target.execute("PRAGMA synchronous=OFF")
        target.execute("PRAGMA journal_mode=MEMORY")
        target.execute("PRAGMA temp_store=MEMORY")
        source.backup(target, pages=1024, progress=progress, sleep=0.01)
        epoch, sequence, original_cutoff = target.execute(
            "SELECT epoch,(SELECT coalesce(max(sequence),0) FROM events),restore_cutoff FROM installation"
        ).fetchone()
        cutoff = original_cutoff if retain_cutoff else f"{epoch}:{sequence}:{uuid.uuid4().hex}"
        target.execute("UPDATE installation SET authority_kind='backup',restore_cutoff=?", (cutoff,))
        target.commit()
        target.execute("PRAGMA journal_mode=DELETE")
    if not verify:
        return None
    return inspect_image(stage, versions=(1, 2), authority_kind="backup")


def _cold_backup(authority: Path, destination: Path) -> str:
    """Bind the completed backup before an operator can overwrite its destination."""
    destination = _destination(authority, destination)
    stage = _stage(destination.parent, ".planning-backup-")
    try:
        with _open_cold_image(authority) as db:
            _copy(db, stage)
        digest = _digest(stage)
        _publish(stage, destination)
        return digest
    finally:
        _unlink_sqlite_files(stage)


def _resolve_migration_resource_id(
    rid: str,
    host: str,
    lookup,
    roots: dict[str, tuple[str, str]],
) -> str:
    """Resolve a resource redirect chain in amortized O(1) per node with exact error parity."""
    cached = roots.get(rid)
    if cached is not None:
        return cached[0]
    origin = lookup(rid)
    if origin is None:
        raise DomainError("not_found", "The resource is not registered")
    if origin[0] != host:
        raise DomainError("invalid", "The resource belongs to a different host")
    origin_kind = origin[1]
    visited: set[str] = set()
    current = rid
    row = origin
    while True:
        if current in visited or row is None or row[0] != host or row[1] != origin_kind:
            raise DomainError("held", "Resource redirects are not consistent")
        visited.add(current)
        status, target = row[2], row[3]
        if (
            (status == "active" and target is not None)
            or (status == "retired" and target is None)
            or status not in ("active", "retired")
        ):
            raise DomainError("held", "Resource canonical status is not consistent")
        if target is None:
            resolved = (current, origin_kind)
            for item in visited:
                roots[item] = resolved
            return current
        cached_next = roots.get(target)
        if cached_next is not None:
            if cached_next[1] != origin_kind:
                raise DomainError("held", "Resource redirects are not consistent")
            for item in visited:
                roots[item] = cached_next
            return cached_next[0]
        current = target
        row = lookup(current)


def _migrate_stage(stage: Path, metadata: dict) -> None:
    from adaptive_planning.schema import SCHEMA_STATEMENTS, initialize_schema
    with closing(sqlite3.connect(stage, isolation_level=None)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("PRAGMA synchronous=OFF")
        # Rebuilding work tables can journal most of the original image.
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("BEGIN IMMEDIATE")
        try:
            parents = db.execute("SELECT rowid,* FROM absent_host_work ORDER BY rowid").fetchall()
            members_by_work: dict[str, list[tuple]] = {}
            if parents:
                for row in db.execute(
                    "SELECT rowid,* FROM resource_uses WHERE absent_work_id IS NOT NULL ORDER BY rowid"
                ):
                    members_by_work.setdefault(row[5], []).append(row)
                inst_host: str | None = None
                resource_info: dict[str, tuple[str, str, str, str | None]] = {}
                roots: dict[str, tuple[str, str]] = {}

                def resolve(rid: str) -> str:
                    return _resolve_migration_resource_id(rid, inst_host, resource_info.get, roots)

                for parent in parents:
                    _, work_id, host, resource, scope, actor, status, created = parent
                    members = members_by_work.get(work_id)
                    if not resource or host != metadata['host_id'] or not isinstance(actor, str) or not actor.strip() or not members:
                        raise DomainError("invalid", "Legacy orphan declaration cannot prove its cohort")
                    if inst_host is None:
                        inst_host = db.execute("SELECT host_id FROM installation WHERE id=1").fetchone()[0]
                        # Only load the cohort and reachable redirect chains. UNION
                        # terminates on cycles, leaving error ordering to resolve().
                        resource_info = {
                            rid: (r_host, r_kind, r_status, target)
                            for rid, r_host, r_kind, r_status, target in db.execute(
                                """SELECT r.resource_id, r.host_id, r.kind, r.status, d.survivor_id
                                   FROM resources r LEFT JOIN resource_redirects d ON d.retired_id=r.resource_id
                                   WHERE r.resource_id IN (
                                       WITH RECURSIVE cohort(id) AS (
                                           SELECT resource_id FROM absent_host_work
                                           UNION SELECT resource_id FROM resource_uses WHERE absent_work_id IS NOT NULL
                                           UNION SELECT d.survivor_id FROM resource_redirects d
                                                 JOIN cohort c ON d.retired_id=c.id
                                       )
                                       SELECT id FROM cohort
                                   )"""
                            )
                        }
                    original = resolve(resource)
                    for row in members:
                        res = resource_info.get(row[2])
                        if (
                            res is None
                            or (res[0], res[1]) != (host, scope)
                            or row[6] != scope
                            or resolve(row[2]) != original
                        ):
                            raise DomainError("invalid", "Legacy orphan members contradict their declaration")
            for table in ("absent_host_work", "resource_uses"):
                statement = next(s for s in SCHEMA_STATEMENTS if s.startswith(f"CREATE TABLE IF NOT EXISTS {table} ("))
                db.execute(statement.replace(f"EXISTS {table} (", f"EXISTS _migration_{table} (", 1))
            db.execute("INSERT INTO _migration_absent_host_work(rowid,absent_work_id,host_id,resource_id,scope,declared_identity,status,created_at) SELECT rowid,* FROM absent_host_work")
            db.execute("INSERT INTO _migration_resource_uses(rowid,use_id,resource_id,plan_id,attempt_id,absent_work_id,scope,status,created_at) SELECT rowid,* FROM resource_uses")
            db.execute("DROP TABLE resource_uses")
            db.execute("DROP TABLE absent_host_work")
            db.execute("ALTER TABLE _migration_absent_host_work RENAME TO absent_host_work")
            db.execute("ALTER TABLE _migration_resource_uses RENAME TO resource_uses")
            initialize_schema(db)
            if parents:
                encode = _IDENTITY_JSON_ENCODE
                seen_members: set[tuple[str, str, str]] = set()
                member_rows: list[tuple[str, str, str]] = []
                parent_updates: list[tuple[str | None, str, str]] = []
                for parent in parents:
                    _, work_id, host, resource, scope, actor, status, created = parent
                    members = members_by_work[work_id]
                    producer = "migration:" + work_id
                    anchor = members[0][1] if members else None
                    for row in members:
                        key = (work_id, row[2], row[6])
                        if key not in seen_members:
                            seen_members.add(key)
                            member_rows.append(key)
                    parent_updates.append((anchor, producer, work_id))
                db.executemany("INSERT OR IGNORE INTO absent_host_work_members VALUES(?,?,?)", member_rows)
                db.executemany(
                    "UPDATE absent_host_work SET anchor_use_id=?,producer_id=? WHERE absent_work_id=?",
                    parent_updates,
                )

                def iter_declarations():
                    for parent in parents:
                        _, work_id, host, resource, scope, actor, status, created = parent
                        members = members_by_work[work_id]
                        producer = "migration:" + work_id
                        declaration = dict(
                            format=1,
                            producer="migration",
                            original_parent=list(parent[1:]),
                            members=[
                                dict(use_id=row[1], resource_id=row[2], scope=row[6], created_at=row[8])
                                for row in members
                            ],
                        )
                        yield (producer, work_id, "migration", actor, "unknown", encode(declaration), created)

                db.executemany(
                    "INSERT INTO host_work_declarations VALUES(?,?,?,?,?,?,?)",
                    iter_declarations(),
                )
            db.execute("UPDATE installation SET schema_version=2,authority_kind='authority',restore_cutoff=?", (metadata["restore_cutoff"],))
            db.execute("INSERT INTO events(kind,actor,published_at,payload) VALUES('schema_migrated','local-administrator',?,?)",
                       (datetime.now(timezone.utc).isoformat(), json.dumps(dict(from_schema=1,to_schema=2), sort_keys=True)))
            if db.execute("PRAGMA foreign_key_check").fetchall():
                raise DomainError("invalid", "Migration foreign key validation failed")
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA journal_mode=DELETE")


def migrate_installation(config: Config, backup_directory: Path) -> None:
    from adaptive_planning.store import inspect_image, maintenance_ownership
    authority = config.data_dir.resolve() / "planning.sqlite"
    with maintenance_ownership(authority.parent):
        if (authority.parent / MANIFEST_FILENAME).exists():
            raise DomainError("maintenance_pending", "Explicit recovery is required")
        metadata = inspect_image(authority, versions=(1,2))
        if metadata['schema_version'] == 2:
            return
        backup_directory = Path(backup_directory)
        backup_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        backup = backup_directory / f"pre-migration-{uuid.uuid4().hex}.sqlite"
        digest = _cold_backup(authority, backup)
        stage = _stage(authority.parent, ".planning-migration-")
        try:
            shutil.copyfile(backup, stage)
            if _digest(stage) != digest:
                raise DomainError("invalid", "Migration backup changed before staging")
            _migrate_stage(stage, metadata)
            _replace_authority(authority, stage, backup, metadata, 'migration', digest)
        finally:
            if not (authority.parent/MANIFEST_FILENAME).exists():
                _unlink_sqlite_files(stage)


def migrate_database(store, backup_directory: Path) -> None:
    """Consuming compatibility entry; supplied Store remains closed on refusal."""
    if store.path.name != 'planning.sqlite' or not isinstance(backup_directory,Path):
        raise DomainError('invalid','Cold migration requires the fixed installation and a local directory')
    directory=store.path.parent
    store.installation_epoch()
    store.close()
    migrate_installation(Config(directory),backup_directory)


def _live_restore_origins(db, live_keys_json, current_restore_id):
    """Follow only the saved ancestry of live attempts by primary key."""
    # UNION stops cycles. The proof validator still rejects missing, cyclic or inconsistent links.
    return db.execute("""
        WITH RECURSIVE lineage(restore_id, plan_id, attempt_id, payload) AS (
            SELECT o.restore_id, o.plan_id, o.attempt_id, o.payload
            FROM json_each(?) AS live CROSS JOIN restore_attempt_origins o
            WHERE o.restore_id = ?
              AND o.plan_id = json_extract(live.value, '$[0]')
              AND o.attempt_id = json_extract(live.value, '$[1]')
            UNION
            SELECT p.restore_id, p.plan_id, p.attempt_id, p.payload
            FROM lineage AS child CROSS JOIN restore_attempt_origins p
            WHERE p.restore_id = CASE WHEN json_valid(child.payload)
                                      THEN json_extract(child.payload, '$.prior_restore_id') END
              AND p.plan_id = child.plan_id AND p.attempt_id = child.attempt_id
        )
        SELECT restore_id, plan_id, attempt_id, payload FROM lineage
    """, (live_keys_json, current_restore_id))


def _preload_uses_table_scan(db: sqlite3.Connection, sql: str, params: tuple) -> bool:
    """Return True if SQLite plans any non-json_each table or full-index SCAN for a preload query."""
    # Quote bare "FROM holds" in the EQP probe so SQL trace hooks counting real
    # "FROM holds" executions do not double-count the planner check.
    probe_sql = sql.replace("FROM holds", 'FROM "holds"')
    for row in db.execute(f"EXPLAIN QUERY PLAN {probe_sql}", params):
        detail = row[3] if len(row) > 3 and isinstance(row[3], str) else ""
        # json_each is the only virtual table in these preloads. SQLite
        # may print its alias instead of its name in the query plan.
        if "SCAN " in detail and " VIRTUAL TABLE " not in detail:
            return True
    return False


def _restore_stage(stage: Path, source_metadata: dict, source_digest: str, source_binding: dict) -> str:
    from adaptive_planning import attempts, checkpoints, plans, recovery, resources, schema
    restore_id=uuid.uuid4().hex
    new_epoch='epoch-'+uuid.uuid4().hex
    now=datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(stage, isolation_level=None)) as db:
        try:
            db.execute("PRAGMA synchronous = OFF")
            # Rewriting every plan generation can journal most of the backup.
            # Keep the rollback pages on disk even for this disposable stage.
            db.execute("PRAGMA journal_mode = DELETE")
            db.execute("PRAGMA temp_store = MEMORY")
            db.execute("PRAGMA cache_size = -65536")
            db.execute("BEGIN IMMEDIATE")
            generations={pid:[generation,'generation-'+uuid.uuid4().hex] for pid,generation in db.execute('SELECT plan_id,generation FROM plans')}
            validated_origins: dict[str, tuple[dict, str, str]] = {}
            producers_cache: list = []
            previous=recovery.current_restore_origin(
                db, source_metadata['epoch'], source_metadata['host_id'],
                validated=validated_origins, producers_cache=producers_cache,
            )
            inherited=[]
            lineage=[]
            if previous is not None:
                prior=previous[1]
                lineage=[previous[0],*prior['lineage_restore_ids']]
                if len(lineage)>128:
                    raise DomainError('invalid','Restore ancestry exceeds 128 ancestors')
                inherited=['restore-inventory:'+identity for identity in lineage]
            origin=dict(format=1,restore_id=restore_id,source_metadata=source_metadata,
                        source_digest=source_digest,source_binding=source_binding,generations=generations,created_at=now,inherited_inventory=inherited,lineage_restore_ids=lineage)
            explained=previous is not None and db.execute("SELECT 1 FROM store_hold_reasons WHERE reason_id=? AND epoch=? AND kind='restore-inventory' AND resolved=0",('restore-inventory:'+previous[0],source_metadata['epoch'])).fetchone()
            if source_metadata['store_hold'] and not explained:
                db.execute('INSERT INTO store_hold_reasons VALUES(?,?,?,?,0,?)',('inherited-flag:'+restore_id,source_metadata['epoch'],'restore-source',json.dumps(dict(restore_id=restore_id,source_epoch=source_metadata['epoch'],source_digest=source_digest,prior_flag=True),sort_keys=True),now))
            db.execute('INSERT INTO restore_origins VALUES(?,?,?,?,?,?,?)',
                       (restore_id,source_metadata['epoch'],new_epoch,source_metadata['host_id'],source_digest,source_metadata['restore_cutoff'],json.dumps(origin,sort_keys=True)))
            live_attempts = db.execute("SELECT * FROM attempts WHERE state IN ('assigned','active','submitted','stale')").fetchall()
            if live_attempts:
                schema.ensure_indexes(db)
                existing_indexes = {
                    row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
                }
                source_epoch = source_metadata['epoch']
                current_inst_host = db.execute("SELECT host_id FROM installation").fetchone()[0]
                int_digits_low = checkpoints._int_str_digits_below_limit()
                # Share one lazy _Registry, cached plans, pre-indexed capabilities/uses/origins/holds/events
                # across all live attempts. Holds caches are updated in lockstep on every INSERT INTO holds.
                registry_box: list[resources._Registry] = []
                def get_registry():
                    if not registry_box:
                        registry_box.append(resources._Registry(db))
                    return registry_box[0]

                plan_cache: dict[str, tuple[object, dict[str, object]]] = {}
                def get_plan_and_steps(pid: str):
                    entry = plan_cache.get(pid)
                    if entry is None:
                        pl = plans._load_plan(db, pid)
                        entry = (pl, {node.step_id: node for node in pl.steps})
                        plan_cache[pid] = entry
                    return entry

                live_keys = {(row[0], row[1]) for row in live_attempts}
                live_aids_by_plan: dict[str, set[str]] = {}
                for row_pid, row_aid in live_keys:
                    live_aids_by_plan.setdefault(row_pid, set()).add(row_aid)
                live_keys_json = json.dumps(sorted(live_keys))
                live_plans_json = json.dumps(sorted(live_aids_by_plan))

                needed_hold_ids: set[str] = set()
                needed_plan_sources: set[tuple[str, str]] = set()
                for complete_row in live_attempts:
                    c_pid, c_aid = complete_row[0], complete_row[1]
                    try:
                        c_data = json.loads(complete_row[9])
                    except Exception:
                        c_data = None
                    if isinstance(c_data, dict):
                        c_stale = c_data.get("stale_source")
                        if isinstance(c_stale, dict) and isinstance(c_stale.get("hold_id"), str):
                            needed_hold_ids.add(c_stale["hold_id"])
                        c_imp = c_data.get("import_source")
                        if isinstance(c_imp, dict):
                            if isinstance(c_imp.get("stale_hold_id"), str):
                                needed_hold_ids.add(c_imp["stale_hold_id"])
                            if isinstance(c_imp.get("source"), str):
                                needed_plan_sources.add((c_pid, f"{c_imp['source']}:{c_aid}:stale"))
                                needed_plan_sources.add((c_pid, f"{c_imp['source']}:{c_aid}"))
                        if isinstance(c_data.get("identity_hold_id"), str):
                            needed_hold_ids.add(c_data["identity_hold_id"])

                restored_origins_by_attempt: dict[tuple[str, str], dict[str, list[str]]] = {}
                needed_event_seqs: set[int] = set()
                if previous is not None:
                    for rid, pid, aid, payload in _live_restore_origins(db, live_keys_json, previous[0]):
                        saved = restored_origins_by_attempt.setdefault((pid, aid), {})
                        saved.setdefault(rid, []).append(payload)
                        rec_obj = attempts._object(payload, "restore attempt origin")
                        transition = rec_obj.get("transition")
                        if isinstance(transition, dict) and type(transition.get("event_id")) is int:
                            needed_event_seqs.add(transition["event_id"])
                        rec_hold = rec_obj.get("hold")
                        if isinstance(rec_hold, list) and rec_hold and isinstance(rec_hold[0], str):
                            needed_hold_ids.add(rec_hold[0])
                        rec_source = rec_obj.get("source")
                        if isinstance(rec_source, dict) and isinstance(rec_source.get("owned_holds"), list):
                            for owned_hold in rec_source["owned_holds"]:
                                if isinstance(owned_hold, list) and owned_hold and isinstance(owned_hold[0], str):
                                    needed_hold_ids.add(owned_hold[0])

                restore_events_by_plan: dict[str, dict[int, tuple[str, str, str]]] = {}
                if needed_event_seqs:
                    for ev_pid, seq, ev_kind, ev_actor, ev_raw in db.execute(
                        "SELECT plan_id, sequence, kind, actor, payload FROM events "
                        "WHERE sequence IN (SELECT value FROM json_each(?))",
                        (json.dumps(sorted(needed_event_seqs)),),
                    ):
                        if ev_pid is not None:
                            restore_events_by_plan.setdefault(ev_pid, {})[seq] = (ev_kind, ev_actor, ev_raw)

                holds_by_id: dict[str, tuple[str, str, int]] = {}
                holds_by_plan_source: dict[tuple[str, str], list[tuple[str, str, int]]] = {}
                holds_fallback_sql = (
                    "SELECT rowid, hold_id, plan_id, reason, active FROM holds "
                    "WHERE plan_id IN (SELECT value FROM json_each(?))"
                )
                holds_sql = holds_fallback_sql
                holds_params: tuple = (live_plans_json,)
                if not int_digits_low and "idx_holds_plan_source" in existing_indexes:
                    safe_hold_ids_json = json.dumps(
                        sorted(hid for hid in needed_hold_ids if recovery._is_safe_ascii_key(hid))
                    )
                    if len(live_aids_by_plan) == 1:
                        only_pid = next(iter(live_aids_by_plan))
                        safe_sources_json = json.dumps(
                            sorted(
                                h_sid
                                for h_pid, h_sid in needed_plan_sources
                                if h_pid == only_pid and recovery._is_safe_ascii_key(h_sid)
                            )
                        )
                        cand_holds_sql = (
                            "SELECT h.rowid, h.hold_id, h.plan_id, h.reason, h.active "
                            "FROM (SELECT value AS k_hid FROM json_each(?)) kh "
                            "CROSS JOIN holds h "
                            "WHERE h.hold_id = kh.k_hid AND h.plan_id = ? "
                            "UNION ALL "
                            "SELECT h.rowid, h.hold_id, h.plan_id, h.reason, h.active "
                            "FROM (SELECT value AS k_sid FROM json_each(?)) s "
                            "CROSS JOIN holds h "
                            f"WHERE h.plan_id = ? AND ({schema.HOLDS_SOURCE_ID_EXPR}) = s.k_sid "
                            "UNION ALL "
                            "SELECT rowid, hold_id, plan_id, reason, active FROM holds "
                            f"WHERE plan_id = ? AND ({schema.HOLDS_SOURCE_ID_EXPR}) IS NULL"
                        )
                        cand_holds_params: tuple = (safe_hold_ids_json, only_pid, safe_sources_json, only_pid, only_pid)
                    else:
                        safe_plan_sources_json = json.dumps(
                            sorted(
                                [h_pid, h_sid]
                                for h_pid, h_sid in needed_plan_sources
                                if recovery._is_safe_ascii_key(h_sid)
                            )
                        )
                        cand_holds_sql = (
                            "SELECT h.rowid, h.hold_id, h.plan_id, h.reason, h.active "
                            "FROM (SELECT value AS k_hid FROM json_each(?)) kh "
                            "CROSS JOIN holds h "
                            "WHERE h.hold_id = kh.k_hid "
                            "AND h.plan_id IN (SELECT value FROM json_each(?)) "
                            "UNION ALL "
                            "SELECT h.rowid, h.hold_id, h.plan_id, h.reason, h.active "
                            "FROM (SELECT json_extract(value, '$[0]') AS k_pid, json_extract(value, '$[1]') AS k_sid "
                            "      FROM json_each(?)) s "
                            "CROSS JOIN holds h "
                            f"WHERE h.plan_id = s.k_pid AND ({schema.HOLDS_SOURCE_ID_EXPR}) = s.k_sid "
                            "UNION ALL "
                            "SELECT h.rowid, h.hold_id, h.plan_id, h.reason, h.active "
                            "FROM (SELECT value AS k_pid FROM json_each(?)) lp "
                            "CROSS JOIN holds h "
                            f"WHERE h.plan_id = lp.k_pid AND ({schema.HOLDS_SOURCE_ID_EXPR}) IS NULL"
                        )
                        cand_holds_params = (safe_hold_ids_json, live_plans_json, safe_plan_sources_json, live_plans_json)
                    if not _preload_uses_table_scan(db, cand_holds_sql, cand_holds_params):
                        holds_sql, holds_params = cand_holds_sql, cand_holds_params
                hold_rows = db.execute(holds_sql, holds_params)
                seen_hold_rowids: set[int] = set()
                for h_rowid, hid, h_pid, h_reason, h_active in hold_rows:
                    if h_rowid in seen_hold_rowids:
                        continue
                    seen_hold_rowids.add(h_rowid)
                    holds_by_id[hid] = (h_pid, h_reason, h_active)
                    h_obj = recovery._hold_json(h_reason)
                    if h_obj is not None:
                        h_sid = h_obj.get("source_id")
                        if isinstance(h_sid, str):
                            holds_by_plan_source.setdefault((h_pid, h_sid), []).append((hid, h_reason, h_active))

                cap_rows_by_plan_attempt: dict[tuple[str, str], list[tuple[tuple, object, object]]] = {}
                cap_by_id: dict[str, tuple] = {}
                caps_sql = (
                    "SELECT capability_id, epoch, plan_id, role, secret_hash, valid_until, revoked, payload, "
                    "json_valid(payload), "
                    "CASE WHEN json_valid(payload) THEN json_extract(payload, '$.attempt_id') END, "
                    "CASE WHEN json_valid(payload) THEN json_extract(payload, '$.generation') END "
                    "FROM capabilities "
                    "WHERE plan_id IN (SELECT value FROM json_each(?))"
                )
                caps_params: tuple = (live_plans_json,)
                if not int_digits_low and "idx_capabilities_plan_attempt" in existing_indexes:
                    safe_live_keys_json = json.dumps(
                        sorted([k_pid, k_aid] for k_pid, k_aid in live_keys if recovery._is_safe_ascii_key(k_aid))
                    )
                    cand_caps_sql = (
                        "SELECT c.capability_id, c.epoch, c.plan_id, c.role, c.secret_hash, c.valid_until, "
                        "c.revoked, c.payload, 1, "
                        "json_extract(c.payload, '$.attempt_id'), "
                        "json_extract(c.payload, '$.generation') "
                        "FROM (SELECT json_extract(value, '$[0]') AS k_pid, json_extract(value, '$[1]') AS k_aid "
                        "      FROM json_each(?)) la "
                        "CROSS JOIN capabilities c "
                        f"WHERE c.plan_id = la.k_pid AND ({schema.CAPS_ATTEMPT_ID_EXPR}) = la.k_aid "
                        "UNION ALL "
                        "SELECT c.capability_id, c.epoch, c.plan_id, c.role, c.secret_hash, c.valid_until, "
                        "c.revoked, c.payload, json_valid(c.payload), "
                        "CASE WHEN json_valid(c.payload) THEN json_extract(c.payload, '$.attempt_id') END, "
                        "CASE WHEN json_valid(c.payload) THEN json_extract(c.payload, '$.generation') END "
                        "FROM (SELECT value AS k_pid FROM json_each(?)) lp "
                        "CROSS JOIN capabilities c "
                        f"WHERE c.plan_id = lp.k_pid AND ({schema.CAPS_ATTEMPT_ID_EXPR}) IS NULL"
                    )
                    cand_caps_params: tuple = (safe_live_keys_json, live_plans_json)
                    if not _preload_uses_table_scan(db, cand_caps_sql, cand_caps_params):
                        caps_sql, caps_params = cand_caps_sql, cand_caps_params
                cap_rows = db.execute(caps_sql, caps_params)
                for row_cap in cap_rows:
                    cap = row_cap[:8]
                    if cap[2] is not None and row_cap[8]:
                        sql_aid, sql_gen = row_cap[9], row_cap[10]
                        for bound_aid in recovery._capability_attempt_ids(cap[7], sql_aid):
                            key = (cap[2], bound_aid)
                            if key in live_keys:
                                cap_by_id[cap[0]] = cap
                                cap_rows_by_plan_attempt.setdefault(key, []).append((cap, sql_aid, sql_gen))

                uses_by_plan_attempt: dict[tuple[str, str], list[tuple]] = {}
                owned_by_plan_attempt: dict[tuple[str, str], dict[str, tuple]] = {}
                for urow in db.execute(
                    "SELECT u.rowid, u.* "
                    "FROM (SELECT json_extract(value, '$[0]') AS plan_id, json_extract(value, '$[1]') AS attempt_id "
                    "      FROM json_each(?)) la "
                    "CROSS JOIN resource_uses u "
                    "WHERE u.plan_id = la.plan_id AND u.attempt_id = la.attempt_id "
                    "ORDER BY u.rowid",
                    (live_keys_json,),
                ):
                    key = (urow[3], urow[4])
                    uses_by_plan_attempt.setdefault(key, []).append(urow)
                    owned_by_plan_attempt.setdefault(key, {})[urow[1]] = urow[1:] + (urow[0],)

                assign_events_by_plan: dict[str, tuple[dict[str, list[dict]] | None, DomainError | None]] = {}
                def get_assign_constructors(pid: str) -> dict[str, list[dict]]:
                    entry = assign_events_by_plan.get(pid)
                    if entry is None:
                        by_aid: dict[str, list[dict]] = {}
                        try:
                            assign_sql = "SELECT payload FROM events WHERE plan_id=? AND kind='assign_step'"
                            assign_params: tuple = (pid,)
                            if not int_digits_low and "idx_events_assign_attempt" in existing_indexes:
                                safe_aids = sorted(
                                    aid for aid in live_aids_by_plan.get(pid, ()) if recovery._is_safe_ascii_key(aid)
                                )
                                if safe_aids:
                                    cand_assign_sql = (
                                        "SELECT e.payload "
                                        "FROM (SELECT value AS k_aid FROM json_each(?)) la "
                                        "CROSS JOIN events e "
                                        "WHERE e.plan_id = ? AND e.kind = 'assign_step' "
                                        f"AND ({schema.EVENTS_ASSIGN_ATTEMPT_EXPR}) = la.k_aid "
                                        "UNION ALL "
                                        "SELECT e.payload FROM events e "
                                        "WHERE e.plan_id = ? AND e.kind = 'assign_step' "
                                        f"AND ({schema.EVENTS_ASSIGN_ATTEMPT_EXPR}) IS NULL"
                                    )
                                    cand_assign_params: tuple = (json.dumps(safe_aids), pid, pid)
                                else:
                                    cand_assign_sql = (
                                        "SELECT e.payload FROM events e "
                                        "WHERE e.plan_id = ? AND e.kind = 'assign_step' "
                                        f"AND ({schema.EVENTS_ASSIGN_ATTEMPT_EXPR}) IS NULL"
                                    )
                                    cand_assign_params = (pid,)
                                if not _preload_uses_table_scan(db, cand_assign_sql, cand_assign_params):
                                    assign_sql, assign_params = cand_assign_sql, cand_assign_params
                            for (ev_raw,) in db.execute(assign_sql, assign_params):
                                ev = attempts._object(ev_raw, "native assignment constructor")
                                ev_aid = ev.get("attempt_id")
                                if isinstance(ev_aid, str):
                                    by_aid.setdefault(ev_aid, []).append(ev)
                        except DomainError as err:
                            assign_events_by_plan[pid] = (None, err)
                            raise
                        assign_events_by_plan[pid] = (by_aid, None)
                        return by_aid
                    by_aid, err = entry
                    if err is not None:
                        raise err
                    return by_aid

                resolve_events_by_plan: dict[str, tuple[dict[str, list[tuple[int, dict]]] | None, DomainError | None]] = {}
                def get_resolve_attachments(pid: str) -> dict[str, list[tuple[int, dict]]]:
                    entry = resolve_events_by_plan.get(pid)
                    if entry is None:
                        by_aid: dict[str, list[tuple[int, dict]]] = {}
                        try:
                            resolve_sql = (
                                "SELECT sequence, payload FROM events "
                                "WHERE plan_id=? AND kind='resolve_attempt'"
                            )
                            resolve_params: tuple = (pid,)
                            if not int_digits_low and "idx_events_resolve_attempt" in existing_indexes:
                                safe_aids = sorted(
                                    aid for aid in live_aids_by_plan.get(pid, ()) if recovery._is_safe_ascii_key(aid)
                                )
                                if safe_aids:
                                    cand_resolve_sql = (
                                        "SELECT e.sequence, e.payload "
                                        "FROM (SELECT value AS k_aid FROM json_each(?)) la "
                                        "CROSS JOIN events e "
                                        "WHERE e.plan_id = ? AND e.kind = 'resolve_attempt' "
                                        f"AND ({schema.EVENTS_RESOLVE_ATTEMPT_EXPR}) = la.k_aid "
                                        "UNION ALL "
                                        "SELECT e.sequence, e.payload FROM events e "
                                        "WHERE e.plan_id = ? AND e.kind = 'resolve_attempt' "
                                        f"AND ({schema.EVENTS_RESOLVE_ATTEMPT_EXPR}) IS NULL"
                                    )
                                    cand_resolve_params: tuple = (json.dumps(safe_aids), pid, pid)
                                else:
                                    cand_resolve_sql = (
                                        "SELECT e.sequence, e.payload FROM events e "
                                        "WHERE e.plan_id = ? AND e.kind = 'resolve_attempt' "
                                        f"AND ({schema.EVENTS_RESOLVE_ATTEMPT_EXPR}) IS NULL"
                                    )
                                    cand_resolve_params = (pid,)
                                if not _preload_uses_table_scan(db, cand_resolve_sql, cand_resolve_params):
                                    resolve_sql, resolve_params = cand_resolve_sql, cand_resolve_params
                            for seq, ev_raw in db.execute(resolve_sql, resolve_params):
                                ev = resources._json_object(ev_raw, "attachment event")
                                if ev.get("resolution") == "attach-context":
                                    ev_aid = ev.get("attempt_id")
                                    if isinstance(ev_aid, str):
                                        by_aid.setdefault(ev_aid, []).append((seq, ev))
                        except DomainError as err:
                            resolve_events_by_plan[pid] = (None, err)
                            raise
                        resolve_events_by_plan[pid] = (by_aid, None)
                        return by_aid
                    by_aid, err = entry
                    if err is not None:
                        raise err
                    return by_aid

                origin_link_cache: dict[str, dict] = {}
                scanners: dict[str, resources._PlanUseEventScanner] = {}
                def get_scanner(pid: str) -> resources._PlanUseEventScanner:
                    sc = scanners.get(pid)
                    if sc is None:
                        sc = resources._PlanUseEventScanner(db, pid)
                        scanners[pid] = sc
                    return sc

                try:
                    for complete in live_attempts:
                        pid,aid,sid,actor,state,version,definition,started,stopped,raw=complete
                        data=json.loads(raw)
                        row=complete[1:8]+(complete[9],)
                        plan,steps_by_id=get_plan_and_steps(pid)
                        owned=owned_by_plan_attempt.get((pid,aid),{})
                        attempt_rows=cap_rows_by_plan_attempt.get((pid,aid),())
                        attempt_imported_caps=len(attempt_rows)
                        scanner=get_scanner(pid)
                        saved = restored_origins_by_attempt.get((pid, aid))
                        validated_grant: list[tuple] = []
                        if saved and previous is not None:
                            _,_,prior_record,prior_holds,kind=recovery.restored_proof(
                                db, pid, aid,
                                validated_origins=validated_origins,
                                producers_cache=producers_cache,
                                cap_cache=cap_by_id,
                                get_registry=get_registry,
                                scanner=scanner,
                                owned=owned,
                                plan=plan,
                                origin_link_cache=origin_link_cache,
                                caps_count=attempt_imported_caps,
                                complete_row=complete,
                                current_saved=[(previous[0], source_metadata["host_id"])],
                                saved_by_rid=saved,
                                restore_events_by_seq=restore_events_by_plan.get(pid, {}),
                                holds_by_id=holds_by_id,
                                holds_by_plan_source=holds_by_plan_source,
                                get_resolve_attachments=lambda pid=pid: get_resolve_attachments(pid),
                                host_id=current_inst_host,
                            )
                            prior_restore_id=prior_record['transition']['restore_id']
                        else:
                            prior_restore_id=None
                            prior_holds=[]
                            try:
                                recovery._native_origin(
                                    db, plan, row, data,
                                    epoch=source_epoch,
                                    steps_by_id=steps_by_id,
                                    caps_for_attempt=attempt_rows,
                                    grant_out=validated_grant,
                                    get_assign_constructors=lambda pid=pid: get_assign_constructors(pid),
                                    get_registry=get_registry,
                                    scanner=scanner,
                                    owned=owned,
                                )
                                kind='native'
                                if state=='stale':
                                    marker=data.get('stale_source')
                                    recovery.linked_sweep(db,pid,row,data,marker)
                                    expected=dict(kind='stale',step_id=sid,source_id=marker['source_id'],reason='Recorded inactivity requires an explicit ownership decision')
                                    held=holds_by_id.get(marker['hold_id']) if isinstance(marker['hold_id'], str) else None
                                    if held is None or held[0]!=pid or held[2]!=1 or json.loads(held[1])!=expected:
                                        raise DomainError('invalid','Native sweep has no exact source-owned hold')
                                    prior_holds=[[marker['hold_id'],held[1]]]
                            except DomainError:
                                imp_origin = origin_link_cache.get(pid)
                                if imp_origin is None:
                                    imp_origin = recovery.origin_link(db, pid)
                                    origin_link_cache[pid] = imp_origin
                                recovery._imported_proof(
                                    db, pid, aid,
                                    plan=plan,
                                    origin=imp_origin,
                                    caps_count=attempt_imported_caps,
                                    get_registry=get_registry,
                                    owned=owned,
                                    attempt_row=row,
                                    holds_by_plan_source=holds_by_plan_source,
                                    get_resolve_attachments=lambda pid=pid: get_resolve_attachments(pid),
                                )
                                kind='imported'
                        if kind=='native':
                            if len(attempt_rows) != 1 or attempt_rows[0][1] != aid:
                                raise DomainError('unsupported', 'Native restore has no exact retained constructor grant')
                            retained_cap = attempt_rows[0][0]
                            if saved and previous is not None:
                                expected_grant = list(prior_record['source']['capabilities'][0])
                                expected_grant[6] = 1
                                if list(retained_cap) != expected_grant:
                                    raise DomainError('unsupported', 'Native restore has no exact retained constructor grant')
                            elif retained_cap != validated_grant[0]:
                                raise DomainError('unsupported', 'Native restore has no exact retained constructor grant')
                            retained_caps = [retained_cap]
                        else:
                            retained_caps = []
                        record=dict(format=1,source=dict(attempt_row=list(complete),
                                    capabilities=retained_caps,
                                    uses=list(uses_by_plan_attempt.get((pid,aid),[])),
                                    owned_holds=prior_holds if kind=='native' else []),kind=kind,prior_restore_id=prior_restore_id)
                        if state!='stale':
                            data.update(prior_state=state,recovery_required=True)
                            version+=1
                        if kind=='imported':
                            hold=data['import_source']['stale_hold_id']
                            reason=holds_by_id[hold][1]
                            source_id=json.loads(reason)['source_id']
                        else:
                            hold=uuid.uuid4().hex
                            source_id=f'restore:{restore_id}:{pid}:{aid}'
                            reason=json.dumps(dict(kind='stale',step_id=sid,source_id=source_id,reason='Restored ownership requires reconciliation.'),sort_keys=True)
                            db.execute('INSERT INTO holds VALUES(?,?,?,1,?)',(hold,pid,reason,now))
                            holds_by_id[hold]=(pid,reason,1)
                            holds_by_plan_source.setdefault((pid,source_id),[]).append((hold,reason,1))
                        updated_payload=json.dumps(data,sort_keys=True)
                        db.execute("UPDATE attempts SET state='stale',version=?,payload=? WHERE plan_id=? AND attempt_id=?",(version,updated_payload,pid,aid))
                        transition=dict(restore_id=restore_id,attempt_id=aid,step_id=sid,from_state=state,from_version=complete[5],to_state='stale',to_version=version,hold_id=hold,source_id=source_id)
                        record['restored_row']=[pid,aid,sid,actor,'stale',version,definition,started,stopped,updated_payload]
                        record['hold']=[hold,reason]
                        transition['record_digest']=hashlib.sha256(json.dumps(record,sort_keys=True).encode()).hexdigest()
                        event=db.execute("INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'restore_attempt','local-administrator',?,?)",(pid,now,json.dumps(transition,sort_keys=True))).lastrowid
                        record['transition']=dict(transition,event_id=event)
                        db.execute('INSERT INTO restore_attempt_origins VALUES(?,?,?,?)',(restore_id,pid,aid,json.dumps(record,sort_keys=True)))
                finally:
                    for sc in scanners.values():
                        sc.close()
            for pid,(_,generation) in generations.items():
                db.execute('UPDATE plans SET generation=? WHERE plan_id=?',(generation,pid))
            db.execute('UPDATE capabilities SET revoked=1 WHERE revoked=0')
            db.execute("UPDATE resource_uses SET status='unresolved' WHERE status='active'")
            db.execute("UPDATE installation SET epoch=?,authority_kind='authority',store_hold=1,restore_cutoff=?",(new_epoch,source_metadata['restore_cutoff']))
            reason='restore-inventory:'+restore_id
            db.execute('INSERT INTO store_hold_reasons VALUES(?,?,?,?,0,?)',(reason,new_epoch,'restore-inventory',json.dumps(dict(restore_id=restore_id,backup_cutoff=source_metadata['restore_cutoff']),sort_keys=True),now))
            db.execute("INSERT INTO events(kind,actor,published_at,payload) VALUES('database_restored','local-administrator',?,?)",(now,json.dumps(dict(restore_id=restore_id,epoch=new_epoch,backup_cutoff=source_metadata['restore_cutoff'],origin_digest=hashlib.sha256(json.dumps(origin,sort_keys=True).encode()).hexdigest()),sort_keys=True)))
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            if db.in_transaction:
                db.execute("ROLLBACK")
            db.execute("PRAGMA journal_mode = DELETE")
            db.execute("PRAGMA synchronous = FULL")
    return restore_id


def restore_database(config: Config, source: Path, *, preserve_current: Path) -> dict:
    from adaptive_planning import recovery
    from adaptive_planning.store import admitted_image,inspect_image,maintenance_ownership
    authority=config.data_dir.resolve()/'planning.sqlite'
    source=Path(source)
    if source.is_symlink():
        raise DomainError('invalid','Restore source must be a regular admitted image')
    source=source.resolve()
    with maintenance_ownership(authority.parent):
        if (authority.parent/MANIFEST_FILENAME).exists():
            raise DomainError('maintenance_pending','Explicit maintenance recovery is required')
        metadata=inspect_image(authority)
        with admitted_image(source,versions=(1,2),authority_kind='backup',host_id=metadata['host_id']) as (clone,source_metadata,source_digest,source_binding):
            if source_metadata['schema_version']==2:
                with closing(sqlite3.connect(clone)) as db:
                    previous=recovery.current_restore_origin(db,source_metadata['epoch'],source_metadata['host_id'])
                    if previous is not None and len(previous[1]['lineage_restore_ids'])>=128:
                        raise DomainError('invalid','Restore ancestry exceeds 128 ancestors')
            preserve_current=_destination(authority,preserve_current)
            digest = _cold_backup(authority,preserve_current)
            stage=_stage(authority.parent,'.planning-restore-')
            try:
                # Admission and bounded backup use the same private recovered
                # snapshot; never recopy the raw main file after admission.
                with closing(sqlite3.connect(clone)) as db:
                    _copy(db,stage,retain_cutoff=True,verify=False)
                if source_metadata['schema_version']==1:
                    _migrate_stage(stage,source_metadata)
                restore_id=_restore_stage(stage,source_metadata,source_digest,source_binding)
                _replace_authority(authority,stage,preserve_current,metadata,'restore',digest)
                return dict(restore_id=restore_id,restore_cutoff=source_metadata['restore_cutoff'])
            finally:
                if not (authority.parent/MANIFEST_FILENAME).exists():
                    _unlink_sqlite_files(stage)


def backup_database(store, destination: Path) -> dict:
    """Create a private coherent recovery image with completed-copy metadata."""
    destination = _destination(store.path, destination)
    stage = _stage(destination.parent, ".planning-backup-")
    try:
        with store.operation(), closing(store._connect()) as source:
            metadata = _copy(source, stage)
        _publish(stage, destination)
        return metadata
    finally:
        _unlink_sqlite_files(stage)


_PUBLIC_ARTIFACT=dict(kind=str,identity=str,version=str,digest=('optional',str),summary=str)
_PUBLIC_DOCUMENT=dict(path=str,branch=('optional',str),commit=('optional',str),version=str,task_id=('optional',str))
_PUBLIC_DEFINITION=dict(step_id=str,title=str,dependencies=('list',str),completion_check=str,
                        document=('optional',_PUBLIC_DOCUMENT),definition_version=str,review_required=bool,final_gate=bool)
_PUBLIC_EVIDENCE=dict(summary=str,artifact=('optional',_PUBLIC_ARTIFACT),workspace_id=('optional',str),
                      check=str,result=str,limitations=('list',str),blockers=('list',str))
_PUBLIC_CONTEXT=dict(kind=str,repository_id=('optional',str),workspace_id=('optional',str),repository_exclusive=bool,
                     external_ids=('list',str),writes=bool,checked_base=('optional',str))
_PUBLIC_AUTHORIZATION=dict(mode=str,interval=str,since_revision=int,note=str,baseline=('list',str),claimed=('optional',str))
_PUBLIC_ROADMAP_STAGE=dict(stage_id=str,title=str,dependencies=('list',str),condition=str)
_PUBLIC_DRAFT=dict(objective=str,acceptance_criteria=('list',str),constraints=('list',str),facts=('list',str),
                   assumptions=('list',str),next_check=str,authorization=_PUBLIC_AUTHORIZATION,steps=('list',_PUBLIC_DEFINITION),
                   documents=('list',_PUBLIC_DOCUMENT),workspace_refs=('list',str),workflow=('optional',('map',str)),
                   horizon=int,stop_reason=('optional',str),block_reason=('optional',str),roadmap=('list',_PUBLIC_ROADMAP_STAGE))
_PUBLIC_REASSESSMENT=dict(summary=str,facts=('list',str),assumptions=('list',str),disposition=str,reason=str,
                          affected_steps=('list',str),unbounded=bool,proposed_draft=('optional',_PUBLIC_DRAFT))
_PUBLIC_CHECKPOINT=dict(outcome=str,check=str,evidence=('list',_PUBLIC_EVIDENCE),reassessment=_PUBLIC_REASSESSMENT,
                        origin_worker=str,relay=('optional',str),artifact=('optional',_PUBLIC_ARTIFACT))
_PUBLIC_CYCLE=dict(kind=str,plan_id=str,step_id=str,attempt_id=str,definition_version=str,checkpoint_sequence=int,
                   result_version=str,boundary=int,invalidations=('list',dict(sequence=int,invalidation_id=str,
                   producer_step_id=str,result_version=str,affected_step_id=str,affected_definition=_PUBLIC_DEFINITION)))
_PUBLIC_MEMBER=dict(use_id=str,resource_id=str,scope=str,created_at=str)
_PUBLIC_TRANSITION=dict(role=str,anchor=('optional',str),use_ids=('list',str),state=str,reason=str,actor=str,
                        epoch=str,generation=str,ownership_version=('optional',int))
_PUBLIC_TARGET=dict(attempt_id=str,step_id=str,version=int,definition_version=str,definition=_PUBLIC_DEFINITION)
_PUBLIC_GRAPH_CHANGE=dict(changed_definitions=('map',_PUBLIC_DEFINITION),prior_dependencies=('map',('optional',('list',str))))
_PUBLIC_REVIEW_TARGET=dict(attempt_id=str,step_id=str,definition_version=str,definition=_PUBLIC_DEFINITION,
                           artifact=_PUBLIC_ARTIFACT,cycle=_PUBLIC_CYCLE,result_version=str)
_PUBLIC_EVENT_SCHEMAS={
    'create_plan':dict(summary=str,authorization_renewed=bool,retired_steps=('list',dict(step_id=str,reason=str)),authorization_note=str,new_plan_intent=str),
    'revise_plan':dict(summary=str,authorization_renewed=bool,retired_steps=('list',dict(step_id=str,reason=str)),authorization_note=str,**_PUBLIC_GRAPH_CHANGE),
    'finish_plan':dict(summary=str),
    'pause_plan':dict(summary=str),
    'resume_plan':dict(summary=str),
    'archive_plan':dict(summary=str),
    'restore_plan':dict(summary=str),
    'takeover':dict(summary=str,reason=str,previous_ownership_version=int,ownership_version=int),
    'register_resource':dict(resource_id=str),
    'reconcile_resources':dict(resource_id=str,retired_resource_ids=('list',str),identity_was_attested=bool,physical_key_was_known=bool,external_key_was_known=bool,
                               device_corrected=bool,evidence_artifact_digest=str),
    'assign_step':dict(**_PUBLIC_TARGET,assignee=str,execution_transitions=('list',_PUBLIC_TRANSITION)),
    'bind_availability':dict(**_PUBLIC_TARGET,checked_base=str,bindings=('list',dict(prerequisite=str,result_version=str,method=str,checked_base=str,artifact_digest=('optional',str),evidence=_PUBLIC_EVIDENCE))),
    'start_step':dict(**_PUBLIC_TARGET,observed_activity=str),
    'report_activity':dict(**_PUBLIC_TARGET,observed_activity=str),
    'record_checkpoint':dict(**_PUBLIC_TARGET,checkpoint=_PUBLIC_CHECKPOINT,checkpoint_id=str),
    'recovery_checkpoint':dict(**_PUBLIC_TARGET,before_version=int,context=_PUBLIC_CONTEXT,recovery_only=bool,recovery_event_id=str,checkpoint=_PUBLIC_CHECKPOINT),
    'resolve_reassessment':dict(checkpoint_id=str,decision=str,affected_steps=('list',str),unbounded=bool,reason=str,summary=str,residual_steps=('list',str),**_PUBLIC_GRAPH_CHANGE),
    'reopen_attempt':dict(**_PUBLIC_TARGET,before_version=int,checkpoint_sequence=int,ended_cycle=_PUBLIC_CYCLE,reason=str,execution_transitions=('list',_PUBLIC_TRANSITION)),
    'sweep_stale':dict(observed_at=str,threshold_seconds=int,attempts=('list',dict(**_PUBLIC_TARGET,assignee=str,prior_state=str,before_version=int,context=_PUBLIC_CONTEXT,last_activity=str,hold_id=str))),
    'record_review':dict(**_PUBLIC_REVIEW_TARGET,review_id=str,reviewer=str,verification_use_id=('optional',str),verdict=str,findings=('list',str),evidence=('list',_PUBLIC_EVIDENCE)),
    'accept_step':dict(**_PUBLIC_TARGET,artifact=_PUBLIC_ARTIFACT,result_version=str,checkpoint_sequence=int,review_id=str,review_sequence=int,stopped_resource_ids=('list',str),stopped_reason=('optional',str),released_use_ids=('list',str),execution_transitions=('list',_PUBLIC_TRANSITION)),
    'invalidate_result':dict(**_PUBLIC_REVIEW_TARGET,invalidation_id=str,producer_step_id=str,reason=str,summary=str,evidence=('list',_PUBLIC_EVIDENCE),affected_steps=('list',str),affected_definitions=('map',_PUBLIC_DEFINITION)),
    'resolve_invalidation':dict(**_PUBLIC_REVIEW_TARGET,invalidation_id=str,affected_step_id=str,disposition=str,reason=str,summary=str,evidence=('list',_PUBLIC_EVIDENCE)),
    'resolve_attempt':dict(**_PUBLIC_TARGET,before_version=int,resolution=str,reason=str,context=_PUBLIC_CONTEXT,attached_context=_PUBLIC_CONTEXT,next_step_state=str,released_use_ids=('list',str),old_token_fenced=bool,old_attempt_id=str,old_version=int,replacement=dict(attempt_id=str,version=int,definition_version=str),assignment_event_id=str,restored_state=str,observed_at=str),
    'append_late_evidence':dict(**_PUBLIC_TARGET,origin_worker=str,evidence=('list',_PUBLIC_EVIDENCE),reason=str,stopped_resource_ids=('list',str),releases_performed=bool),
    'reserve_verification':dict(**_PUBLIC_REVIEW_TARGET,use_id=str,verifier=str,handoff_from=('optional',str),stopped_reason=('optional',str),verification_group=dict(anchor=str,members=('list',_PUBLIC_MEMBER),verifier=str,context=_PUBLIC_CONTEXT,artifact=_PUBLIC_ARTIFACT,cycle=_PUBLIC_CYCLE,definition=_PUBLIC_DEFINITION,source_use_ids=('list',str)),execution_transitions=('list',_PUBLIC_TRANSITION)),
    'release_resource_use':dict(**_PUBLIC_TARGET,use_id=str,resource_ids=('list',str),stopped=bool,reason=str,use_ids=('list',str),execution_transitions=('list',_PUBLIC_TRANSITION)),
    'import_plan':dict(writers_stopped=bool,authorization_renewed=bool,authorization_note_missing=bool),
    'resolve_store_hold':dict(inventory_complete=bool,work_ids=('list',str),backup_cutoff=str,reason=str),
    'schema_migrated':dict(from_schema=int,to_schema=int),
    'database_restored':dict(epoch=str,backup_cutoff=str),
    'restore_attempt':dict(attempt_id=str,step_id=str,from_state=str,from_version=int,to_state=str,to_version=int,hold_id=str),
    'host_work_declared':dict(absent_work_id=str,actor=str),
    'orphan_inventory_unresolved':dict(absent_work_id=str,resource_ids=('list',str),reason=str),
    'orphan_inventory_stopped':dict(absent_work_id=str,resource_ids=('list',str),reason=str),
}
_PUBLIC_OMIT=object()


def _public_fields(value,schema):
    """Copy only declared public structures; malformed fields are omitted."""
    if isinstance(schema,type):
        return value if type(value) is schema else _PUBLIC_OMIT
    if isinstance(schema,dict):
        if not isinstance(value,dict):
            return _PUBLIC_OMIT
        result={}
        for field,child in schema.items():
            if field in value:
                projected=_public_fields(value[field],child)
                if projected is not _PUBLIC_OMIT:result[field]=projected
        return result
    shape,child=schema
    if shape=='optional':
        return None if value is None else _public_fields(value,child)
    if shape=='list' and isinstance(value,list):
        result=[_public_fields(item,child) for item in value]
        return result if all(item is not _PUBLIC_OMIT for item in result) else _PUBLIC_OMIT
    if shape=='map' and isinstance(value,dict) and all(isinstance(key,str) for key in value):
        result={key:_public_fields(item,child) for key,item in value.items()}
        return result if all(item is not _PUBLIC_OMIT for item in result.values()) else _PUBLIC_OMIT
    return _PUBLIC_OMIT


def _public_event_payload(db,event,raw):
    schema=_PUBLIC_EVENT_SCHEMAS.get(event['kind'])
    if schema is None:
        return _PUBLIC_OMIT
    value=json.loads(raw)
    if event['kind']=='record_review' and isinstance(value,dict):
        # Review events retain links; the immutable public findings/evidence
        # live in the linked review row, including old submission cycles.
        with closing(db.execute('SELECT findings,evidence FROM reviews WHERE review_id=? AND plan_id=? AND attempt_id=?',
                                (value.get('review_id'),event['plan_id'],value.get('attempt_id')))) as cursor:
            row=cursor.fetchone()
        if row is not None:
            value={**value,'findings':json.loads(row[0]),'evidence':json.loads(row[1])}
    return _public_fields(value,schema)


def _write_json_array(handle, items, encode) -> None:
    with closing(items):
        handle.write("[")
        first = True
        for item in items:
            if first:
                first = False
            else:
                handle.write(", ")
            handle.write(encode(item))
        handle.write("]")


def export_database(store, destination: Path) -> None:
    """Export only public projections, excluding grants and private origins."""
    from adaptive_planning import plans
    destination = _destination(store.path, destination)
    encode = json.JSONEncoder(sort_keys=True).encode

    def iter_aliases(db):
        with closing(db.execute("SELECT alias_id,host_id,canonical_path,resource_id,created_at FROM aliases ORDER BY alias_id")) as cursor:
            for row in cursor:
                yield dict(zip(("alias_id", "host_id", "canonical_path", "resource_id", "created_at"), row))

    def iter_events(db):
        with closing(db.execute(
            "SELECT sequence,plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload "
            "FROM events ORDER BY sequence"
        )) as cursor:
            for row in cursor:
                event = dict(zip(
                    ("sequence", "plan_id", "plan_revision", "kind", "actor", "origin_worker", "relay", "published_at"),
                    row[:-1],
                ))
                public = _public_event_payload(db, event, row[-1])
                if public is not _PUBLIC_OMIT:
                    event["payload"] = public
                yield event

    def iter_plans(db):
        # The ordinary renderer's legacy history accepts arbitrary summary values.
        # Export instead reconstructs its explicit public history fields, admitting
        # text only from the two known summary producers.
        with closing(plans.iter_plan_views(db, include_terminal=True)) as views:
            for plan in views:
                view = plans.to_jsonable(plan)
                history = []
                with closing(db.execute(
                    "SELECT plan_revision,published_at,kind,payload FROM events "
                    "WHERE plan_id=? AND plan_revision BETWEEN 1 AND ? ORDER BY sequence DESC LIMIT 100",
                    (view["plan_id"], view["metadata"]["revision"]),
                )) as hist_cursor:
                    hist_rows = hist_cursor.fetchall()[::-1]
                for revision, published, kind, raw in hist_rows:
                    entry = dict(revision=revision, timestamp=published, summary=kind)
                    if kind in ("create_plan", "revise_plan"):
                        data = json.loads(raw)
                        if isinstance(data, dict):
                            if isinstance(data.get("summary"), str):
                                entry["summary"] = data["summary"]
                            if isinstance(data.get("authorization_note"), str):
                                entry["authorizationNote"] = data["authorization_note"]
                    history.append(entry)
                view["legacy_snapshot"]["history"] = history
                view["legacy_snapshot"]["changeSummary"] = history[-1]["summary"] if history else ""
                yield view

    def iter_redirects(db):
        with closing(db.execute("SELECT retired_id,survivor_id,created_at FROM resource_redirects ORDER BY retired_id")) as cursor:
            for row in cursor:
                yield dict(zip(("retired_id", "survivor_id", "created_at"), row))

    def iter_registry(db):
        with closing(db.execute("SELECT resource_id,host_id,kind,repository_id,canonical_path FROM resources")) as cursor:
            for row in cursor:
                yield dict(zip(("resource_id", "host_id", "kind", "repository_id", "canonical_path"), row))

    def render_snapshot(db, handle):
        installation = dict(zip(
            ("epoch", "schema_version", "host_id", "store_hold", "restore_cutoff"),
            db.execute("SELECT epoch,schema_version,host_id,store_hold,restore_cutoff FROM installation").fetchone(),
        ))
        handle.write('{"aliases": ')
        _write_json_array(handle, iter_aliases(db), encode)
        handle.write(', "events": ')
        _write_json_array(handle, iter_events(db), encode)
        handle.write(', "format_version": 1, "installation": ')
        handle.write(encode(installation))
        handle.write(', "plans": ')
        _write_json_array(handle, iter_plans(db), encode)
        handle.write(', "redirects": ')
        _write_json_array(handle, iter_redirects(db), encode)
        handle.write(', "registry": ')
        _write_json_array(handle, iter_registry(db), encode)
        handle.write("}")

    # Render once on the installation volume. Publishing the completed file
    # by hard link is atomic and cannot overwrite a competing destination.
    snapshot = _stage(store.path.parent, ".planning-export-")
    try:
        with snapshot.open("w", encoding="utf-8") as handle, plans.service_context(
            "http://127.0.0.1:8790", store.clock
        ):
            store.read(lambda db: render_snapshot(db, handle))
        try:
            _publish(snapshot, destination)
            return
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise

        # Only a cross-device export needs a second stage. The database read
        # has already ended, so a slow destination cannot hold the WAL open.
        stage = _stage(destination.parent, ".planning-export-copy-")
        try:
            with snapshot.open("rb") as source, stage.open("wb") as target:
                shutil.copyfileobj(source, target, length=64 * 1024)
            _publish(stage, destination)
        finally:
            stage.unlink(missing_ok=True)
    finally:
        snapshot.unlink(missing_ok=True)


def _declare_inventory_work(db,work,restore_id,epoch,ts,*,orphan_ctx=None,get_batch_state=None,work_json=None):
    from adaptive_planning import resources,plans
    if orphan_ctx is not None:
        ids=[orphan_ctx.resolve_rid(rid) for rid in work.resource_ids]
    else:
        ids=[resources.resolve_resource_id(db,rid) for rid in work.resource_ids]
    batch_state=get_batch_state() if get_batch_state is not None else None
    claimed=[]
    for claim in sorted(work.resource_claims,key=lambda claim:claim.kind!='repository'):
        rid=batch_state.register_claim(claim,immediate=True) if batch_state is not None else resources.register_claim(db,claim)
        if rid in claimed:
            raise DomainError('invalid','Inventory claims collapse to an ambiguous duplicate canonical identity')
        claimed.append(rid)
        ids.append(rid)
    if claimed and orphan_ctx is not None and batch_state is None:
        orphan_ctx.invalidate_work(work.work_id, resources_changed=True)
    ids=list(dict.fromkeys(ids))
    registry=batch_state.registry if batch_state is not None else resources._Registry(db)
    known=bool(ids) and all(any((attestation:=registry.attestations[member.resource_id]) is not None and (attestation.physical is not None or attestation.external_identity is not None) for member in registry.members(rid)) for rid in ids)
    existing=db.execute('SELECT 1 FROM absent_host_work WHERE absent_work_id=?',(work.work_id,)).fetchone()
    if existing:
        cohort=resources.orphan_cohort(db,work.work_id,_ctx=orphan_ctx)
        if cohort['actor']!=work.actor or cohort['record']['producer']!='inventory':
            raise DomainError('invalid','Repeated work contradicts its original actor or producer')
        if work.state in ('running','unknown') and any(row[6]=='released' for row in cohort['rows']):
            raise DomainError('invalid','Released members cannot be observed as running or unknown under the same work; declare a new work identity')
        historical={registry.resolve(row[1]) for row in cohort['rows']}
        if not historical<=set(ids):
            raise DomainError('held','Repeated work cannot omit its original physical identities')
        identity=cohort['identity_reason_id']
        identity_resolved=identity is not None and db.execute('SELECT resolved FROM store_hold_reasons WHERE reason_id=?',(identity,)).fetchone()[0]==1
        if set(ids)==historical and (identity is None or identity_resolved or not known):
            return known
        if not known or not work.evidence:
            raise DomainError('held','Work identity attachment requires a complete cohort and evidence')
        producer=uuid.uuid4().hex
        members=list(cohort['record']['members'])
        for rid in ids:
            if rid in historical:
                continue
            kind=registry.rows[rid].kind
            uid=uuid.uuid4().hex
            db.execute('INSERT INTO absent_host_work_members VALUES(?,?,?)',(work.work_id,rid,kind))
            db.execute("INSERT INTO resource_uses(use_id,resource_id,absent_work_id,scope,status,created_at) VALUES(?,?,?,?,'unresolved',?)",(uid,rid,work.work_id,kind,ts))
            members.append(dict(use_id=uid,resource_id=rid,scope=kind,created_at=ts))
        if identity is not None:
            previous=cohort['record']
            reason=db.execute('SELECT epoch,kind,details,resolved FROM store_hold_reasons WHERE reason_id=?',(identity,)).fetchone()
            expected=json.dumps(dict(restore_id=previous['restore_id'],work_id=work.work_id,actor=work.actor,producer_id=cohort['parent'][8]),sort_keys=True)
            if reason is None or reason[:3]!=(previous['epoch'],'absent-identity',expected):
                raise DomainError('invalid','Identity reason is not this work original producer obligation')
            db.execute('UPDATE store_hold_reasons SET resolved=1 WHERE reason_id=? AND epoch=?',(identity,reason[0]))
        record=dict(format=1,producer='inventory',restore_id=restore_id,epoch=epoch,work=plans.to_jsonable(work) if work_json is None else work_json,members=members,identity_reason_id=identity,prior_producer_id=cohort['parent'][8])
        raw=json.dumps(record,sort_keys=True)
        db.execute('INSERT INTO host_work_declarations VALUES(?,?,?,?,?,?,?)',(producer,work.work_id,'inventory',work.actor,work.state,raw,ts))
        db.execute('UPDATE absent_host_work SET producer_id=?,anchor_use_id=coalesce(anchor_use_id,?) WHERE absent_work_id=?',(producer,members[0]['use_id'],work.work_id))
        event=dict(producer_id=producer,absent_work_id=work.work_id,actor=work.actor,record_digest=hashlib.sha256(raw.encode()).hexdigest())
        plans._insert_event(db,None,None,'host_work_declared','local-administrator',ts,event)
        if orphan_ctx is not None:
            orphan_ctx.record_declared_event('local-administrator', event)
            orphan_ctx.invalidate_work(work.work_id)
        return True
    producer=uuid.uuid4().hex
    members=[]
    host=registry.host
    primary=ids[0] if ids else None
    scope=registry.rows[primary].kind if ids else 'workspace'
    db.execute('INSERT INTO absent_host_work(absent_work_id,host_id,resource_id,scope,declared_identity,status,created_at,producer_id) VALUES(?,?,?,?,?,?,?,?)',
               (work.work_id,host,primary,scope,work.actor,'unresolved',ts,producer))
    for rid in ids:
        kind=registry.rows[rid].kind
        uid=uuid.uuid4().hex
        db.execute('INSERT INTO absent_host_work_members VALUES(?,?,?)',(work.work_id,rid,kind))
        db.execute("INSERT INTO resource_uses(use_id,resource_id,absent_work_id,scope,status,created_at) VALUES(?,?,?,?,'unresolved',?)",(uid,rid,work.work_id,kind,ts))
        members.append(dict(use_id=uid,resource_id=rid,scope=kind,created_at=ts))
    if members:
        db.execute('UPDATE absent_host_work SET anchor_use_id=? WHERE absent_work_id=?',(members[0]['use_id'],work.work_id))
    identity=None
    if not known:
        identity='absent-identity:'+producer
        db.execute('INSERT INTO store_hold_reasons VALUES(?,?,?,?,0,?)',(identity,epoch,'absent-identity',json.dumps(dict(restore_id=restore_id,work_id=work.work_id,actor=work.actor,producer_id=producer),sort_keys=True),ts))
    record=dict(format=1,producer='inventory',restore_id=restore_id,epoch=epoch,work=plans.to_jsonable(work) if work_json is None else work_json,members=members,identity_reason_id=identity)
    raw=json.dumps(record,sort_keys=True)
    db.execute('INSERT INTO host_work_declarations VALUES(?,?,?,?,?,?,?)',(producer,work.work_id,'inventory',work.actor,work.state,raw,ts))
    event=dict(producer_id=producer,absent_work_id=work.work_id,actor=work.actor,record_digest=hashlib.sha256(raw.encode()).hexdigest())
    plans._insert_event(db,None,None,'host_work_declared','local-administrator',ts,event)
    if orphan_ctx is not None:
        orphan_ctx.record_declared_event('local-administrator', event)
        orphan_ctx.invalidate_work(work.work_id)
    return known


def resolve_store_hold(db,command):
    from adaptive_planning import checkpoints,imports,plans,resources,recovery,reviews
    from adaptive_planning.types import MutationReceipt
    plan=checkpoints._owner_target(db,command,'resolve_store_hold')
    payload=command.payload
    payload_json=plans.to_jsonable(payload)
    checkpoints._event_limits(payload_json)
    checkpoints._text(payload['reason'],'Inventory reason')
    epoch,cutoff=db.execute('SELECT epoch,restore_cutoff FROM installation').fetchone()
    origins=db.execute('SELECT restore_id FROM restore_origins WHERE new_epoch=? AND source_cutoff=?',(epoch,cutoff)).fetchall()
    if len(origins)!=1 or payload['backup_cutoff']!=cutoff:
        raise DomainError('invalid','Inventory does not identify the active restore cutoff')
    restore_id=origins[0][0]
    validated_origins={}
    recovery._validate_restore_origin_chain(db,restore_id,validated_origins)
    origin=validated_origins[restore_id][0]
    allowed={restore_id,*origin['lineage_restore_ids']}
    previous=plans._snapshot_proposal(plan)
    ts=plans._timestamp(plan.updated_at)
    declared={work.work_id for work in payload['absent_work_inventory']}
    if len(declared)!=len(payload['absent_work_inventory']):
        raise DomainError('invalid','Inventory work identities must be distinct')
    stopped_resolutions_by_work={}
    for resolution in payload['resource_resolutions']:
        if resolution.absent_work_id is not None and resolution.use_id is None and resolution.resolution=='stopped':
            stopped_resolutions_by_work.setdefault(resolution.absent_work_id,[]).append(resolution)
    for work in payload['absent_work_inventory']:
        if work.state=='stopped' and work.work_id not in stopped_resolutions_by_work:
            raise DomainError('invalid','Stopped work declaration needs an explicit exact whole-work stop resolution')
    all_work_ids=[work_id for work_id, in db.execute('SELECT absent_work_id FROM absent_host_work')]
    preload_ids=list(all_work_ids)
    for resolution in payload['resource_resolutions']:
        if resolution.absent_work_id is not None:
            preload_ids.append(resolution.absent_work_id)
    batch_box=[]
    def get_batch_state():
        if not batch_box:
            batch_box.append(imports._BatchImportState(db,resources._Registry(db)))
            get_reg._loaded=True
        return batch_box[0]
    def get_reg():
        return get_batch_state().registry
    get_reg._loaded=False
    orphan_ctx=resources._OrphanContext(db,get_registry=get_reg,validated_origins=validated_origins)
    orphan_ctx.preload(preload_ids)
    cohorts={}
    def get_cohort(wid):
        hit=cohorts.get(wid)
        if hit is None:
            hit=resources.orphan_cohort(db,wid,_ctx=orphan_ctx)
            cohorts[wid]=hit
        return hit
    covered=set(declared)
    for resolution in payload['resource_resolutions']:
        canonical=[orphan_ctx.resolve_rid(rid) for rid in resolution.resource_ids]
        if len(set(canonical))!=len(canonical):
            raise DomainError('invalid','Inventory resource selectors must be distinct canonical identities')
        if resolution.absent_work_id is not None and resolution.use_id is None and resolution.resolution in ('stopped','unresolved'):
            if resolution.absent_work_id in declared:
                continue
            cohort=get_cohort(resolution.absent_work_id)
            if not canonical or set(canonical)==set(cohort['resource_ids']):
                covered.add(resolution.absent_work_id)
    unresolved_reasons={rid for rid, in db.execute('SELECT reason_id FROM store_hold_reasons WHERE resolved=0')}
    required=set()
    for work_id in all_work_ids:
        cohort=get_cohort(work_id)
        record=cohort['record']
        identity=record.get('identity_reason_id')
        unidentified=identity is not None and identity in unresolved_reasons
        if record['producer']=='inventory' and record['restore_id'] in allowed and (cohort['remaining'] or unidentified):
            required.add(work_id)
    if payload['inventory_complete'] and not required<=covered:
        raise DomainError('held','Complete inventory omitted a retained declared writer obligation')
    known=True
    for work,work_json in zip(payload['absent_work_inventory'],payload_json['absent_work_inventory']):
        checkpoints._text(work.work_id,'Host work identity')
        checkpoints._text(work.actor,'Host work actor')
        known=_declare_inventory_work(db,work,restore_id,epoch,ts,orphan_ctx=orphan_ctx,get_batch_state=get_batch_state,work_json=work_json) and known
        cohorts.pop(work.work_id,None)
        if work.state=='stopped':
            cohort=resources.orphan_cohort(db,work.work_id,_ctx=orphan_ctx)
            cohorts[work.work_id]=cohort
            if not any((not resolution.resource_ids or {orphan_ctx.resolve_rid(rid) for rid in resolution.resource_ids}==set(cohort['resource_ids']))
                       for resolution in stopped_resolutions_by_work.get(work.work_id,())):
                raise DomainError('invalid','Stopped work must resolve its complete exact cohort')
    for resolution in payload['resource_resolutions']:
        checkpoints._text(resolution.reason,'Inventory resolution reason')
        if resolution.absent_work_id is not None and resolution.use_id is None and resolution.resolution=='unresolved':
            cohort=get_cohort(resolution.absent_work_id)
            selected={orphan_ctx.resolve_rid(rid) for rid in resolution.resource_ids}
            if selected and not selected<=set(cohort['resource_ids']):
                raise DomainError('invalid','Inventory observation selected an unrelated resource')
            identity=cohort['identity_reason_id']
            known=known and (identity is None or db.execute('SELECT resolved FROM store_hold_reasons WHERE reason_id=?',(identity,)).fetchone()[0]==1)
            plans._insert_event(db,None,None,'orphan_inventory_unresolved',command.actor,ts,dict(absent_work_id=resolution.absent_work_id,resource_ids=sorted(selected or set(cohort['resource_ids'])),reason=resolution.reason))
            continue
        if resolution.use_id is not None and resolution.absent_work_id is None and resolution.resolution in ('stopped','unresolved'):
            affected_work_row=db.execute('SELECT absent_work_id FROM resource_uses WHERE use_id=?',(resolution.use_id,)).fetchone()
            reviews.release_resource_use(db,recovery._internal_command(db,command,'release_resource_use',dict(use_id=resolution.use_id,resource_ids=resolution.resource_ids,stopped=resolution.resolution=='stopped',reason=resolution.reason)))
            if affected_work_row is not None and affected_work_row[0] is not None:
                orphan_ctx.invalidate_work(affected_work_row[0])
                cohorts.pop(affected_work_row[0],None)
            plan=plans._load_plan(db,plan.plan_id)
            previous=plans._snapshot_proposal(plan)
            continue
        if resolution.absent_work_id is None or resolution.use_id is not None or resolution.resolution!='stopped':
            raise DomainError('unsupported','This inventory resolution is not an explicit orphan stop')
        cohort=get_cohort(resolution.absent_work_id)
        identity=cohort['identity_reason_id']
        if identity is not None and db.execute('SELECT resolved FROM store_hold_reasons WHERE reason_id=?',(identity,)).fetchone()[0]!=1:
            raise DomainError('held','Unidentified work cannot be discharged by a stopped assertion')
        selected=resolution.resource_ids or cohort['resource_ids']
        chosen={orphan_ctx.resolve_rid(rid) for rid in selected}
        if not chosen<=set(cohort['resource_ids']):
            raise DomainError('invalid','Inventory stop selected an unrelated resource')
        for row in cohort['remaining']:
            if orphan_ctx.resolve_rid(row[1]) in chosen:
                db.execute("UPDATE resource_uses SET status='released' WHERE use_id=?",(row[0],))
        orphan_ctx.invalidate_work(resolution.absent_work_id)
        cohorts.pop(resolution.absent_work_id,None)
        plans._insert_event(db,None,None,'orphan_inventory_stopped',command.actor,ts,dict(absent_work_id=resolution.absent_work_id,resource_ids=sorted(chosen),reason=resolution.reason))
    if not payload['inventory_complete']:
        expected=json.dumps(dict(restore_id=restore_id,backup_cutoff=cutoff),sort_keys=True)
        if db.execute("UPDATE store_hold_reasons SET resolved=0 WHERE reason_id=? AND epoch=? AND kind='restore-inventory' AND details=?",('restore-inventory:'+restore_id,epoch,expected)).rowcount!=1:
            raise DomainError('invalid','Inventory reason contradicts its retained restore producer')
        db.execute('UPDATE installation SET store_hold=1')
    if payload['inventory_complete'] and known:
        for reason in ['restore-inventory:'+restore_id,*origin['inherited_inventory']]:
            linked=reason.removeprefix('restore-inventory:')
            source_origin=db.execute('SELECT new_epoch,source_cutoff FROM restore_origins WHERE restore_id=?',(linked,)).fetchone()
            if source_origin is None:
                raise DomainError('invalid','Inventory reason has no exact restore ancestor')
            expected=json.dumps(dict(restore_id=linked,backup_cutoff=source_origin[1]),sort_keys=True)
            if db.execute("UPDATE store_hold_reasons SET resolved=1 WHERE reason_id=? AND epoch=? AND kind='restore-inventory' AND details=?",(reason,source_origin[0],expected)).rowcount!=1:
                raise DomainError('invalid','Inventory reason contradicts its retained restore producer')
        db.execute('UPDATE installation SET store_hold=0')
    revision=plan.revision+1
    plans._insert_event(db,plan.plan_id,revision,'resolve_store_hold',command.actor,ts,dict(inventory_complete=payload['inventory_complete'],work_ids=[work.work_id for work in payload['absent_work_inventory']],backup_cutoff=cutoff,reason=payload['reason']))
    db.execute('UPDATE plans SET revision=?,updated_at=? WHERE plan_id=?',(revision,ts,plan.plan_id))
    view=plans._commit_projection(db,plan.plan_id,previous)
    return MutationReceipt(dict(inventory_complete=payload['inventory_complete']),view.metadata,view.metadata,False,None)


def main(argv=None) -> int:
    import argparse
    from adaptive_planning.store import Store
    parser = argparse.ArgumentParser(description="Local planning database administration")
    parser.add_argument("command", choices=("backup", "export", "migrate", "restore", "recover"))
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--backup-directory", type=Path)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--preserve-current", type=Path)
    parser.add_argument("--operation-id")
    parser.add_argument("--decision",choices=('finish','rollback'))
    args = parser.parse_args(argv)
    if args.command=='restore':
        if args.source is None or args.preserve_current is None:
            parser.error('restore requires --source and --preserve-current')
        restore_database(Config(args.data_dir),args.source,preserve_current=args.preserve_current)
        return 0
    if args.command=='recover':
        if args.operation_id is None or args.decision is None:
            parser.error('recover requires --operation-id and --decision')
        recover_maintenance(Config(args.data_dir),operation_id=args.operation_id,decision=args.decision)
        return 0
    if args.command == "migrate":
        if args.backup_directory is None:
            parser.error("migrate requires --backup-directory")
        migrate_installation(Config(args.data_dir), args.backup_directory)
        return 0
    if args.destination is None:
        parser.error("backup/export require --destination")
    with Store(args.data_dir / "planning.sqlite", lambda: datetime.now(timezone.utc)) as store:
        if args.command == "backup":
            backup_database(store, args.destination)
        else:
            export_database(store, args.destination)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
