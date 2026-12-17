"""Call desk: call_activity log (contacted / follow-up / meeting / client / ...).

Additive only. 0001 builds tables from the current models, so on a fresh database the table
may already exist; create it only when missing.

Revision ID: 0003
"""

from alembic import op

from leadbeast.db.models import CallActivity

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    CallActivity.__table__.create(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]
    # The call history is a log: the app role may add rows, never rewrite them.
    op.execute(
        """
        do $$ begin
          if exists (select 1 from pg_roles where rolname = 'lb_app') then
            revoke update, delete on call_activity from lb_app;
          end if;
        end $$;
        """
    )


def downgrade() -> None:
    op.execute("drop table if exists call_activity")
