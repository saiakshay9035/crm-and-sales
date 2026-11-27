"""001_initial_schema: Bootstrap baseline Autonomous AI SDR schema.

Revision ID: 001_initial_schema
Revises:
Create Date: 2026-11-27
"""

revision = "001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Delegates to database.init_db() which creates all 18 normalized tables
    # in either SQLite or PostgreSQL via PostgresConnectionWrapper.
    import database
    database.init_db()


def downgrade() -> None:
    pass
