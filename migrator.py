import argparse
import os
import sys

from sqlalchemy import create_engine, inspect, text

# Import models so every current table is registered in Base.metadata.
from app import models  # noqa: F401
from app.database import Base


POSTGRES_URL = os.environ.get("DB_URL")

if not POSTGRES_URL:
    print("Error: DB_URL environment variable is not set.")
    sys.exit(1)

if POSTGRES_URL.startswith("postgres://"):
    POSTGRES_URL = POSTGRES_URL.replace("postgres://", "postgresql://", 1)

postgres_engine = create_engine(POSTGRES_URL)

# Parents are listed before tables that reference them.
DEFAULT_TABLES = [
    "users",
    "employees",
    "kpis",
    "entries",
    "employee_kpis",
    "employee_supervisors",
    "employee_managers",
    "manager_partners",
    "password_reset_tokens",
]

# PostgreSQL needs a database default when a required column is added to a
# populated table. These defaults only supply values for the new column.
SCHEMA_DEFAULTS = {
    ("users", "company"): "''",
    ("entries", "updated_at"): "CURRENT_TIMESTAMP",
}


def _literal_default(value):
    """Return a safe PostgreSQL literal for a scalar SQLAlchemy default."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return None


def ensure_table_exists(table_name: str):
    """Create a missing table from the current SQLAlchemy model."""
    model_table = Base.metadata.tables.get(table_name)
    if model_table is None:
        raise ValueError(f"Table '{table_name}' is not defined in the current models.")
    if inspect(postgres_engine).has_table(table_name):
        return

    print(f"Table '{table_name}' not found in Neon. Creating it from models...")
    model_table.create(bind=postgres_engine)


def sync_existing_table_schema(table_name: str):
    """Add model columns that are missing from an existing Postgres table."""
    model_table = Base.metadata.tables.get(table_name)
    if model_table is None or not inspect(postgres_engine).has_table(table_name):
        return

    inspector = inspect(postgres_engine)
    existing_columns = {column["name"] for column in inspector.get_columns(table_name)}
    preparer = postgres_engine.dialect.identifier_preparer
    quoted_table = preparer.quote(table_name)

    for column in model_table.columns:
        if column.name in existing_columns:
            continue

        sql_type = column.type.compile(dialect=postgres_engine.dialect)
        default_sql = SCHEMA_DEFAULTS.get((table_name, column.name))
        if default_sql is None and column.default is not None and not callable(column.default.arg):
            default_sql = _literal_default(column.default.arg)

        if not column.nullable and default_sql is None:
            raise RuntimeError(
                f"Cannot add required column '{table_name}.{column.name}' safely. "
                "Add an explicit value to SCHEMA_DEFAULTS before migrating."
            )

        definition = f"{preparer.quote(column.name)} {sql_type}"
        if default_sql is not None:
            definition += f" DEFAULT {default_sql}"
        if not column.nullable:
            definition += " NOT NULL"

        print(f"Adding missing column '{table_name}.{column.name}' to Neon...")
        with postgres_engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE {quoted_table} ADD COLUMN {definition}"))


def migrate_table_schema(table_name: str):
    """Create the table if needed, then add any missing model columns."""
    ensure_table_exists(table_name)
    sync_existing_table_schema(table_name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Create missing tables and columns in Neon PostgreSQL; does not migrate rows."
    )
    parser.add_argument(
        "tables",
        nargs="*",
        help="Specific model table names to synchronize. Defaults to all application tables.",
    )
    args = parser.parse_args()

    target_tables = args.tables if args.tables else DEFAULT_TABLES
    unknown_tables = [name for name in target_tables if name not in Base.metadata.tables]
    if unknown_tables:
        parser.error(f"Unknown model table(s): {', '.join(unknown_tables)}")

    print("Starting schema-only migration...")
    for table_name in target_tables:
        migrate_table_schema(table_name)

    print("Schema migration completed successfully. No rows were copied or updated.")
