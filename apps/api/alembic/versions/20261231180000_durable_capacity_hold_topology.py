"""Add the durable capacity hold topology of a registration selection.

The registration selection stored the seats of its option but not the
capacity units that those seats were held in. The capacity topology of a
selection was therefore only readable from the mutable mapping table, so
the topology of a hold that was written at the checkout could not be
proved later: a released hold and a legacy hold looked exactly the same.

The new column stores that topology at the moment the selection is
written, so the hold of a registration can be proved from the
registration itself.

The column contract
-------------------
The column is nullable and it has no default, so every existing row keeps
an unknown topology. The contract of the three states is:

* NULL - the selection reserves no seat, so no capacity unit applies to
  it. A row that was written before this revision also has NULL, and such
  a row is therefore never treated as a proven hold.
* [] - the selection reserves seats, but its option was never mapped to a
  capacity unit. This is a proven legacy hold.
* [{...}] - the capacity units that the option reserved and the seats
  that every unit holds per quantity.

The database proves the shape of the snapshot: it is an array, and every
entry is an object with the identifier of a capacity unit and a positive
number of seats per quantity. The check is deliberately strict, because a
snapshot that cannot be read must never be treated as a proof. The writer
only ever stores the integer seats of a capacity unit, so a reader still
has to refuse a number that is not a positive integer.

Reversibility
-------------
The revision only adds a nullable column and a check constraint, and it
never rewrites an existing row. The downgrade removes the column and the
constraint, and it never touches the registrations themselves.

Activation invariants
---------------------
The snapshot is written by the canonical registration writer only. A
registration that was created before this revision keeps an unknown
topology and therefore keeps requiring an operator: the durable evidence
of its hold is only complete for the registrations that are written from
now on.

Revision ID: 20261231180000
Revises: 20261230120000
Create Date: 2026-12-31 18:00:00.000000
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261231180000"
down_revision: str | Sequence[str] | None = "20261230120000"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TOPOLOGY_CHECK = (
    "capacity_topology_snapshot IS NULL OR ("
    "jsonb_typeof(capacity_topology_snapshot) = 'array' AND NOT "
    "jsonb_path_exists(capacity_topology_snapshot, '$[*] ? "
    "(@.type() != \"object\" || !exists(@.capacity_unit_id) || "
    "@.capacity_unit_id.type() != \"string\" || "
    "!exists(@.seats_per_quantity) || "
    "@.seats_per_quantity.type() != \"number\" || "
    "@.seats_per_quantity <= 0)')"
    ")"
)


def upgrade() -> None:
    op.add_column(
        "event_registration_option_selections",
        sa.Column(
            "capacity_topology_snapshot",
            postgresql.JSONB(),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "event_registration_option_selections_topology_check",
        "event_registration_option_selections",
        _TOPOLOGY_CHECK,
    )


def downgrade() -> None:
    op.drop_constraint(
        "event_registration_option_selections_topology_check",
        "event_registration_option_selections",
        type_="check",
    )
    op.drop_column(
        "event_registration_option_selections",
        "capacity_topology_snapshot",
    )