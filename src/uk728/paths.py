from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import sys
from time import monotonic
from contextlib import closing
from datetime import datetime
from pathlib import Path


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def data_dir() -> Path:
    path = app_dir() / "data"
    path.mkdir(parents=True, exist_ok=True)
    (path / "backups").mkdir(parents=True, exist_ok=True)
    (path / "exports").mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return data_dir() / "reporting_728.db"


def safe_filename(value: str, fallback: str = "file", max_len: int = 80) -> str:
    value = (value or "").strip()
    value = re.sub(r"[\\/:*?\"<>|]+", "_", value)
    value = re.sub(r"[\x00-\x1f]", "_", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    if not value:
        value = fallback
    value = value[:max_len].strip(" .")
    value = value or fallback
    # Windows reserves these device names even when followed by an extension.
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]",
                    value.split(".", 1)[0].rstrip(), re.IGNORECASE):
        value = ("_" + value)[:max_len].rstrip(" .")
    return value


def export_dir(company_name: str, year: int | str, house_address: str) -> Path:
    path = data_dir() / "exports" / safe_filename(company_name, "УО", 60) / safe_filename(str(year), "год", 16) / safe_filename(house_address, "Дом", 60)
    path.mkdir(parents=True, exist_ok=True)
    return path


def same_database_file(first: Path, second: Path) -> bool:
    """Detect aliases including hard links, not just equivalent path strings."""
    if first.resolve() == second.resolve():
        return True
    try:
        return first.samefile(second)
    except OSError:
        return False


def _logical_digest(path: Path, *, require_integrity: bool = False) -> bytes:
    """Compare SQL contents, including committed WAL transactions, not mtimes.

    Restarting or checkpointing SQLite may change DB bytes without changing
    any report data. A logical signature also works across SQLite backups.
    """
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                                 uri=True, timeout=30)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        if require_integrity:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("Backup integrity check failed")
            if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
                raise sqlite3.DatabaseError("Backup is not a standalone snapshot")
        return logical_connection_digest(conn)


def logical_connection_digest(conn: sqlite3.Connection) -> bytes:
    """Hash a consistent caller-owned SQLite snapshot."""
    digest = hashlib.sha256()
    schema = conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE name NOT GLOB 'sqlite_autoindex_*' "
        "ORDER BY type,name"
    ).fetchall()
    for item in schema:
        digest.update(repr(tuple(item)).encode("utf-8"))
        digest.update(b"\n")
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND (name NOT GLOB 'sqlite_*' OR name='sqlite_sequence') "
        "ORDER BY name"
    ).fetchall()
    for (name,) in tables:
        escaped = name.replace('"', '""')
        columns = conn.execute(f'PRAGMA table_info("{escaped}")').fetchall()
        # Do not treat sqlite_sequence/app_meta rowid churn on reopening as
        # a data change. Sort by explicit PK or all columns otherwise.
        ordered = sorted(((int(col[5]), str(col[1])) for col in columns
                          if col[5]), key=lambda pair: pair[0])
        keys = [key for _, key in ordered] or [str(col[1]) for col in columns]
        order_by = ",".join('"' + key.replace('"', '""') + '"' for key in keys)
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        query = f'SELECT * FROM "{escaped}"'
        if order_by:
            query += f" ORDER BY {order_by}"
        for row in conn.execute(query):
            digest.update(repr(tuple(row)).encode("utf-8"))
            digest.update(b"\n")
    return digest.digest()


def _matching_latest_backup(src: Path) -> Path | None:
    candidates = list((data_dir() / "backups").glob("reporting_728_*.db"))
    if not candidates:
        return None
    try:
        latest = max(candidates, key=lambda p: p.stat().st_mtime_ns)
        if _logical_digest(src) == _logical_digest(latest, require_integrity=True):
            return latest
    except (OSError, sqlite3.DatabaseError):
        # Never skip a protective backup on a failed comparison.
        pass
    return None


def finalize_standalone_copy(conn: sqlite3.Connection) -> None:
    """A portable snapshot must not depend on a WAL or SHM companion."""
    mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
    if mode.lower() != "delete":
        raise RuntimeError("Не удалось создать автономную копию SQLite.")


def remove_private_snapshot(path: Path) -> None:
    """Remove only a caller-owned temporary snapshot and its SQLite sidecars."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = path.with_name(path.name + suffix)
        candidate.unlink(missing_ok=True)


def cleanup_private_snapshot(path: Path) -> None:
    """Cleanup after publication must not mask the result of a committed operation."""
    try:
        remove_private_snapshot(path)
    except OSError as exc:
        logging.getLogger(__name__).warning("Не удалось удалить временную копию %s: %s", path.name, exc)


def copy_sqlite_snapshot(source, destination, *, stall_timeout=30.0):
    """Bound SQLite online backup retries if the source/destination is locked.

    Connection busy_timeout does not bound Connection.backup's own retry
    loop. Restart the deadline whenever the number of remaining pages falls.
    """
    deadline = monotonic() + stall_timeout
    previous_remaining = None

    def progress(status, remaining, _total):
        nonlocal deadline, previous_remaining
        now = monotonic()
        if status == sqlite3.SQLITE_DONE:
            return
        if status == sqlite3.SQLITE_OK and (previous_remaining is None or remaining < previous_remaining):
            deadline = now + stall_timeout
            previous_remaining = remaining
        elif now >= deadline:
            raise TimeoutError("SQLite: копирование не продвигается, база может быть заблокирована.")

    source.backup(destination, pages=256, progress=progress, sleep=0.05)


def make_backup(reason: str = "auto", *, reuse_existing: bool = False) -> Path | None:
    if not isinstance(reason, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", reason):
        raise ValueError("Недопустимое имя резервной копии.")
    src = db_path()
    if not src.exists():
        return None
    # Manual copies, schema changes, restores and destructive actions always
    # get their own guard. Routine sync and timer backups are content-aware.
    if reason in ("auto", "before_assistant_sync"):
        matching = _matching_latest_backup(src)
        if matching is not None:
            return matching if reuse_existing else None
    # SQLite uses WAL: copying only the .db file can omit committed data
    # that is still stored in the -wal journal. The online backup API
    # creates a consistent snapshot, including those committed transactions.
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    out = data_dir() / "backups" / f"reporting_728_{reason}_{stamp}.db"
    temporary = out.with_suffix(".tmp")
    try:
        # Close actual handles before renaming: Windows locks open SQLite files.
        with (closing(sqlite3.connect(src.resolve().as_uri() + "?mode=ro",
                                       uri=True, timeout=30)) as source,
              closing(sqlite3.connect(str(temporary), timeout=30)) as destination):
            copy_sqlite_snapshot(source, destination)
            finalize_standalone_copy(destination)
            if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Резервная копия SQLite не прошла проверку целостности.")
        os.replace(temporary, out)
    except Exception:
        cleanup_private_snapshot(temporary)
        raise
    try:
        cleanup_backups(max_files=120)
    except OSError as exc:
        logging.getLogger(__name__).warning("Не удалось обновить архив резервных копий: %s", exc)
    return out


def cleanup_backups(max_files: int = 120) -> None:
    folder = data_dir() / "backups"
    # Only rotate automatic copies. Manual and pre-change safety snapshots
    # must never silently disappear after the 120 newest auto backups.
    files = []
    for item in folder.glob("reporting_728_auto_*.db"):
        try:
            files.append((item.stat().st_mtime, item))
        except OSError:
            # Another process or antivirus may remove/lock a directory entry.
            # An already completed protective backup must not be reported as failed.
            continue
    files.sort(key=lambda entry: entry[0], reverse=True)
    for _, item in files[max_files:]:
        try:
            item.unlink()
        except OSError:
            pass
