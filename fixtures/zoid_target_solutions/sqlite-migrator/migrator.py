"""Tiny SQLite schema migrator.

Migrations are (version, [sql, ...]) pairs. migrate() applies, in ascending
version order, every migration newer than the database's PRAGMA user_version,
each inside its own transaction: a failing statement rolls the WHOLE
migration back (schema and data), leaves user_version unchanged, and raises
MigrationError. Re-running migrate() is a no-op (idempotent).
"""
import sqlite3


class MigrationError(Exception):
    def __init__(self, version, cause):
        super().__init__(f"migration {version} failed: {cause}")
        self.version = version
        self.cause = cause


def open_db(path):
    # autocommit mode: we manage BEGIN/COMMIT/ROLLBACK ourselves
    return sqlite3.connect(path, isolation_level=None)


def current_version(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn, migrations, target=None):
    """Apply pending migrations; return the list of versions applied."""
    applied = []
    for version, statements in sorted(migrations, key=lambda m: m[0]):
        if version <= current_version(conn):
            continue
        if target is not None and version > target:
            break
        conn.execute("BEGIN")
        try:
            for sql in statements:
                conn.execute(sql)
            conn.execute(f"PRAGMA user_version = {int(version)}")
            conn.execute("COMMIT")
        except sqlite3.Error as e:
            conn.execute("ROLLBACK")
            raise MigrationError(version, e) from e
        applied.append(version)
    return applied
