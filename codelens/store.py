"""SQLite schema. One DB per indexed repo, default `<repo>/.codelens/index.db`.

Tables are per-file (cascade-deleted when a file changes) except `call_targets`,
which is derived globally by the resolver on every index run.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,      -- relative to repo root
    sha1 TEXT NOT NULL,
    lines INTEGER NOT NULL,
    includes TEXT NOT NULL,         -- JSON list
    parse_errors INTEGER NOT NULL DEFAULT 0,
    conditionals_merged INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS classes (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    qname TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    bases TEXT NOT NULL,            -- JSON list, as written
    fields TEXT NOT NULL,           -- JSON {member: declared type}
    start_line INTEGER, end_line INTEGER,
    doc TEXT
);
CREATE INDEX IF NOT EXISTS ix_classes_qname ON classes(qname);
CREATE INDEX IF NOT EXISTS ix_classes_name ON classes(name);

CREATE TABLE IF NOT EXISTS functions (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    qname TEXT NOT NULL,            -- resolved by indexer (owner class canonicalised)
    name TEXT NOT NULL,
    owner TEXT NOT NULL,            -- as written / lexical
    class_qname TEXT,               -- set if owner is a known class
    namespace TEXT NOT NULL,
    signature TEXT NOT NULL,
    params TEXT NOT NULL,
    min_args INTEGER, max_args INTEGER,
    start_line INTEGER, end_line INTEGER,
    is_definition INTEGER NOT NULL,
    doc TEXT,                       -- merged from declaration if definition has none
    doc_source TEXT,                -- "file:line" the doc came from
    body_hash TEXT,
    specifiers TEXT NOT NULL,       -- JSON list
    returns TEXT NOT NULL           -- JSON list of line numbers
);
CREATE INDEX IF NOT EXISTS ix_functions_qname ON functions(qname);
CREATE INDEX IF NOT EXISTS ix_functions_name ON functions(name);

CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    caller_id INTEGER NOT NULL REFERENCES functions(id) ON DELETE CASCADE,
    line INTEGER NOT NULL,
    text TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    qualifier TEXT, receiver TEXT, receiver_type TEXT,
    n_args INTEGER,
    is_local_callable INTEGER,
    resolution TEXT,                -- exact | overloaded | virtual | likely | ambiguous | local | external | indirect
    via TEXT                        -- e.g. "cvlite::Stage::apply" for virtual dispatch, or how it was resolved
);
CREATE INDEX IF NOT EXISTS ix_calls_caller ON calls(caller_id);

CREATE TABLE IF NOT EXISTS call_targets (
    call_id INTEGER NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
    callee_id INTEGER NOT NULL REFERENCES functions(id) ON DELETE CASCADE,
    PRIMARY KEY (call_id, callee_id)
);
CREATE INDEX IF NOT EXISTS ix_targets_callee ON call_targets(callee_id);

CREATE TABLE IF NOT EXISTS throws (
    function_id INTEGER NOT NULL REFERENCES functions(id) ON DELETE CASCADE,
    line INTEGER NOT NULL, text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_throws_fn ON throws(function_id);

CREATE TABLE IF NOT EXISTS signals (
    function_id INTEGER NOT NULL REFERENCES functions(id) ON DELETE CASCADE,
    category TEXT NOT NULL, evidence TEXT NOT NULL, line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_signals_fn ON signals(function_id);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        # Index is a cache of the source: on schema change, drop and rebuild.
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        conn.execute("PRAGMA foreign_keys = OFF")
        for t in tables:
            conn.execute(f"DROP TABLE IF EXISTS {t}")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.executescript(SCHEMA)
    return conn


def get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
