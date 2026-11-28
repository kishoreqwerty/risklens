import hashlib
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from app.settings import Settings


def connect(settings: Settings):
    return psycopg.connect(
        settings.database_url,
        connect_timeout=settings.db_connect_timeout,
        options=f"-c statement_timeout={settings.db_statement_timeout_ms}",
        row_factory=dict_row,
    )


def migrate(settings: Settings, directory: Path = Path("migrations")):
    with connect(settings) as connection:
        # Serialize schema changes across simultaneous migration commands.
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('risklens_migrations'))")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, digest TEXT NOT NULL)"
        )
        for path in sorted(directory.glob("*.sql")):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            existing = connection.execute(
                "SELECT digest FROM schema_migrations WHERE name=%s", (path.name,)
            ).fetchone()
            if existing:
                if existing["digest"] != digest:
                    raise RuntimeError(f"Applied migration changed: {path.name}")
                continue
            connection.execute(path.read_text())
            connection.execute("INSERT INTO schema_migrations VALUES (%s,%s)", (path.name, digest))


if __name__ == "__main__":
    migrate(Settings())
    print("Database migrations applied.")
