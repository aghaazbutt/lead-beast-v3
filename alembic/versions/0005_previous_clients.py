"""Previous clients list (On-Hold / In-Active) and On-Hold vs In-Active on "Client ended".

Additive only: one new table, one new column. Safe on a fresh database, where 0001 already
built everything from the current models.

Revision ID: 0005
"""

from alembic import op

from leadbeast.db.models import PreviousClient

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    PreviousClient.__table__.create(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]
    op.execute("alter table call_activity add column if not exists ended_as varchar(20)")
    # who added, changed or removed an entry is kept in audit_log (function from 0001)
    op.execute(
        """
        do $$ begin
          if exists (select 1 from pg_proc where proname = 'lb_audit') then
            drop trigger if exists trg_audit_previous_client on previous_client;
            create trigger trg_audit_previous_client after insert or update or delete
              on previous_client for each row execute function lb_audit();
          end if;
        end $$;
        """
    )


def downgrade() -> None:
    op.execute("drop table if exists previous_client")
    op.execute("alter table call_activity drop column if exists ended_as")
