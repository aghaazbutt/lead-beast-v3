"""Call desk: current and former clients (check-ins, client ended, what they bought).

Additive: one new column and two new call_activity kinds. Safe on a fresh database too,
where 0001 already built the table from the current models.

Revision ID: 0004
"""

from alembic import op

from leadbeast.db.models import CALL_KINDS

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    op.execute("alter table call_activity add column if not exists services varchar(200)")
    op.execute("alter table call_activity drop constraint if exists call_activity_kind")
    op.execute(f"alter table call_activity add constraint call_activity_kind check (kind in ({CALL_KINDS}))")


def downgrade() -> None:
    op.execute("delete from call_activity where kind in ('check_in', 'client_ended')")
    op.execute("alter table call_activity drop constraint if exists call_activity_kind")
    op.execute(
        "alter table call_activity add constraint call_activity_kind check (kind in ("
        "'dialed','no_answer','follow_up','meeting','client','not_interested','do_not_call','fixed'))"
    )
    op.execute("alter table call_activity drop column if exists services")
