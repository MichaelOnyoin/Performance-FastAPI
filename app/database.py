from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from .config import settings
import os 

DATABASE_URL = os.environ.get("DB_URL")

if DATABASE_URL:
    # Fix legacy Vercel environment prefixes if necessary
    if DATABASE_URL.startswith("postgres://"):
        DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
else:
    # 2. Local fallback: Write directly to an absolute temp path if deployed, or local file
    if os.environ.get("VERCEL"):
        DATABASE_URL = "sqlite:////tmp/performance.db"  # Writable folder inside Vercel
    else:
        # Local computer fallback - make sure folder exists
        os.makedirs("./data", exist_ok=True)
        DATABASE_URL = "sqlite:///./data/performance.db"

#connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
#engine = create_engine(DATABASE_URL, connect_args=connect_args)
engine = create_engine(DATABASE_URL)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

class Base(DeclarativeBase):
    pass

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def sync_user_id_sequence():
    """Advance PostgreSQL's users.id sequence past manually imported IDs."""
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as connection:
        if not inspect(connection).has_table("users"):
            return
        # Keep concurrent signups from inserting while the sequence is recalculated.
        connection.execute(text("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE"))
        sequence_name = connection.execute(
            text("SELECT pg_get_serial_sequence('users', 'id')")
        ).scalar_one_or_none()
        if not sequence_name:
            return
        connection.execute(text("""
            SELECT setval(
                CAST(:sequence_name AS regclass),
                COALESCE((SELECT MAX(id) FROM users), 1),
                EXISTS(SELECT 1 FROM users)
            )
        """), {"sequence_name": sequence_name})

def ensure_review_schema():
    inspector = inspect(engine)
    if inspector.has_table("entries"):
        columns = {column["name"] for column in inspector.get_columns("entries")}
        with engine.begin() as connection:
            if "partner_comments" not in columns:
                connection.execute(text("ALTER TABLE entries ADD COLUMN partner_comments TEXT"))
            if "manager_comments" not in columns:
                connection.execute(text("ALTER TABLE entries ADD COLUMN manager_comments TEXT"))
            if "workflow_bypassed" not in columns:
                connection.execute(text("ALTER TABLE entries ADD COLUMN workflow_bypassed BOOLEAN NOT NULL DEFAULT FALSE"))
    inspector = inspect(engine)
    if inspector.has_table("employee_kpis"):
        columns = {column["name"] for column in inspector.get_columns("employee_kpis")}
        with engine.begin() as connection:
            if "kpi_weight" not in columns:
                connection.execute(text("ALTER TABLE employee_kpis ADD COLUMN kpi_weight FLOAT"))
            if "perspective_weight" not in columns:
                connection.execute(text("ALTER TABLE employee_kpis ADD COLUMN perspective_weight FLOAT"))

# def ensure_schema():
#     """Apply the small additive migrations needed by existing development databases."""
#     from .models import Entry

#     inspector = inspect(engine)
#     if inspector.has_table("employees"):
#         employee_columns = {column["name"] for column in inspector.get_columns("employees")}
#         if "is_active" not in employee_columns:
#             with engine.begin() as connection:
#                 connection.execute(text("ALTER TABLE employees ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT TRUE"))
#     if not inspector.has_table("entries") or not inspector.has_table("kpis") or not inspector.has_table("employee_kpis"):
#         return
#     existing_columns = {column["name"] for column in inspector.get_columns("entries")}
#     required_columns = {
#         "context": Entry.__table__.c.context.type,
#         "target_snapshot": Entry.__table__.c.target_snapshot.type,
#     }
#     with engine.begin() as connection:
#         for column_name, column_type in required_columns.items():
#             if column_name not in existing_columns:
#                 compiled_type = column_type.compile(dialect=engine.dialect)
#                 connection.execute(text(f"ALTER TABLE entries ADD COLUMN {column_name} {compiled_type}"))

#         # Existing employee/KPI pairs become their initial assignments at the old catalog target.
#         connection.execute(text("""
#             INSERT INTO employee_kpis (employee_id, kpi_id, target, is_active)
#             SELECT DISTINCT entries.employee_id, entries.kpi_id, kpis.target, 1
#             FROM entries JOIN kpis ON kpis.id = entries.kpi_id
#             WHERE NOT EXISTS (
#                 SELECT 1 FROM employee_kpis
#                 WHERE employee_kpis.employee_id = entries.employee_id
#                   AND employee_kpis.kpi_id = entries.kpi_id
#             )
#         """))
#         connection.execute(text("""
#             UPDATE entries
#             SET target_snapshot = COALESCE(
#                 (SELECT employee_kpis.target FROM employee_kpis
#                  WHERE employee_kpis.employee_id = entries.employee_id
#                    AND employee_kpis.kpi_id = entries.kpi_id),
#                 (SELECT kpis.target FROM kpis WHERE kpis.id = entries.kpi_id)
#             )
#             WHERE target_snapshot IS NULL
#         """))



