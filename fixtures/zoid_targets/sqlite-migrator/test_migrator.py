import sqlite3

import pytest

from migrator import MigrationError, current_version, migrate, open_db

M1 = (1, ["CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE)"])
M2 = (2, ["ALTER TABLE users ADD COLUMN name TEXT DEFAULT ''",
          "INSERT INTO users (email, name) VALUES ('a@x.io', 'Ada')"])
M3 = (3, ["CREATE TABLE posts (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, title TEXT)",
          "CREATE INDEX posts_user ON posts(user_id)"])
BAD3 = (3, ["CREATE TABLE posts (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, title TEXT)",
            "INSERT INTO users (email, name) VALUES ('a@x.io', 'dup')"])  # UNIQUE violation


@pytest.fixture
def conn(tmp_path):
    c = open_db(str(tmp_path / "app.db"))
    yield c
    c.close()


def tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_fresh_database_applies_all_in_order(conn):
    assert migrate(conn, [M1, M2, M3]) == [1, 2, 3]
    assert current_version(conn) == 3
    assert {"users", "posts"} <= tables(conn)


def test_rerun_is_idempotent(conn):
    migrate(conn, [M1, M2, M3])
    assert migrate(conn, [M1, M2, M3]) == []
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_unsorted_migration_list_still_applies_ascending(conn):
    assert migrate(conn, [M3, M1, M2]) == [1, 2, 3]
    assert current_version(conn) == 3


def test_target_version_stops_early(conn):
    assert migrate(conn, [M1, M2, M3], target=2) == [1, 2]
    assert current_version(conn) == 2
    assert "posts" not in tables(conn)


def test_failed_migration_rolls_back_schema_and_version(conn):
    migrate(conn, [M1, M2])
    with pytest.raises(MigrationError) as ei:
        migrate(conn, [M1, M2, BAD3])
    assert ei.value.version == 3
    assert current_version(conn) == 2
    assert "posts" not in tables(conn)          # the CREATE TABLE was rolled back too
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_can_continue_after_fixing_a_failed_migration(conn):
    migrate(conn, [M1, M2])
    with pytest.raises(MigrationError):
        migrate(conn, [M1, M2, BAD3])
    assert migrate(conn, [M1, M2, M3]) == [3]   # connection is usable, no dangling transaction
    assert current_version(conn) == 3
