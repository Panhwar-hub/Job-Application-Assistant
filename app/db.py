"""Persist originals, parsed excerpts and approved profile facts together."""
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


# A context manager makes with database(...) work. The inner connection context
# commits on success or rolls back on an exception. closing then releases it.
@contextmanager
def database(path: Path):
    with closing(sqlite3.connect(path)) as connection, connection:
        # sqlite3.Row lets callers access columns by name. Foreign-key enforcement
        # ensures a fact can only reference an existing document.
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        yield connection


# Run this at startup. IF NOT EXISTS creates any missing tables and preserves
# rows already saved in the SQLite database.
def initialize(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with database(path) as connection:
        # A BLOB stores the original file bytes, while sections stores JSON text.
        # A primary key identifies a row. The document_id foreign key links each fact
        # to its source document, and section_number identifies the excerpt.
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                content BLOB NOT NULL,
                sections TEXT NOT NULL,
                uploaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS facts (
                id INTEGER PRIMARY KEY,
                document_id INTEGER NOT NULL REFERENCES documents(id),
                section_number INTEGER NOT NULL,
                category TEXT NOT NULL,
                statement TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                organization TEXT NOT NULL,
                source_url TEXT,
                description TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS job_requirements (
                job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
                deadline TEXT NOT NULL,
                required_documents TEXT NOT NULL,
                submission_instructions TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS candidate_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                name TEXT NOT NULL, contact TEXT NOT NULL, summary TEXT NOT NULL,
                search_terms TEXT NOT NULL, location TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS search_sources (
                id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL, organization TEXT NOT NULL, board TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                UNIQUE(kind, board)
            );
            CREATE TABLE IF NOT EXISTS imported_jobs (
                source_key TEXT PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id),
                matched_terms TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS search_runs (
                id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at TEXT, report TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS preparation_attempts (
                job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
                attempted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS applications (
                job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
                package TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,
                state TEXT NOT NULL DEFAULT 'review',
                saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS submissions (
                job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
                package TEXT NOT NULL, channel TEXT NOT NULL,
                status TEXT NOT NULL, submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                notes TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS tracker_events (
                id INTEGER PRIMARY KEY,
                job_id INTEGER NOT NULL REFERENCES submissions(job_id),
                status TEXT NOT NULL, recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            """
        )


# Use a SQL parameter for the requested ID. Convert the saved JSON text to a
# Python list again so callers can access excerpts by index.
def get_document(connection, document_id: int):
    row = connection.execute(
        "SELECT id, name, category, sections FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    if row:
        return {**dict(row), "sections": json.loads(row["sections"])}
    return None
