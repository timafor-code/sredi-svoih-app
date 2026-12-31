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

The evidence is immutable
------------------------
The topology is written once and is never changed again. A trigger
refuses every change of the stored topology, so a mapped topology can
never become an empty topology, a null topology or another topology, an
empty topology can never become a mapped topology or a null topology, and
a null topology can never become a mapped topology. A registration that
was written before this revision therefore never acquires a fabricated
historical hold.

The fields that interpret the evidence are immutable as well. The
registration of the selection, its quantity, its seat count and its
capacity and donation flags decide what the stored topology means, so a
change of one of them could turn a hold of one registration into a hold
of another one or into a hold of another size. They are therefore frozen
for every selection that carries evidence.

The option of the selection is bound to the evidence as well. A
selection that carries evidence may keep its option or may lose it, but
it can never be bound to another option, because a rebinding would
present the evidence of one option as the evidence of another one. The
foreign key of the option clears it when the option is deleted, and the
registration of the selection is deleted with its registration, so the
deletion semantics and the privacy paths of the registrations stay
exactly the same.

The validation of the topology
-----------------------------
The database proves the shape of the topology. A topology is an array of
objects, and every object carries exactly the identifier of a capacity
unit as a canonical UUID string and the number of seats that the unit
holds per quantity as a strictly positive integer. A fractional number,
an invalid identifier, a JSON null, a boolean, a duplicated capacity unit
an unexpected key and a malformed array are all refused. The check is a
separate trigger, so a malformed topology is refused when it is written
and not only when it is changed.

A topology also belongs to a capacity counting, non-donation selection
that reserves a seat, so a topology can never describe a donation or a
selection without a seat. That part of the contract is a check
constraint of the row, because it only compares the columns of the row.

The shape of the topology needs a function of the schema, and the
privilege bootstrap of the migrator role addresses every application
function by its name alone, so a function of the schema cannot take an
argument. The validation is therefore a trigger function without an
argument, exactly like the other application functions of the schema.

Reversibility
-------------
The revision only adds a nullable column, a check constraint and two
triggers, and it never rewrites an existing row. The downgrade removes
them again, but it is refused while the column holds evidence, because a
rollback would destroy the durable hold evidence of the registrations.
The lock is taken before the evidence is counted, so a concurrent write
cannot slip a topology into the column between the check and the drop. A
refused downgrade leaves the revision, the column, the constraint and
every row untouched.

A rollback after the evidence has been written therefore needs a
separately approved recovery strategy: the evidence of the registrations
that were written in the meantime cannot be reconstructed from the
mutable capacity mappings, because that is exactly the ambiguity this
revision removes.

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


#: The message of the refusal of a downgrade that would destroy the
#: durable hold evidence of the registrations.
DOWNGRADE_REFUSAL_MESSAGE = (
    "the capacity hold topology evidence is not empty, so the downgrade is "
    "refused to protect the durable hold evidence"
)

#: The validator of the stored topology. It is a trigger function without
#: an argument, because the privilege bootstrap of the migrator role
#: addresses every application function by its name alone.
_TOPOLOGY_VALIDATOR = """
CREATE FUNCTION validate_event_registration_option_selection_topology()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  entry jsonb;
  unit_id text;
  seats text;
  seen_unit_ids text[] := ARRAY[]::text[];
BEGIN
  IF NEW.capacity_topology_snapshot IS NULL THEN
    RETURN NEW;
  END IF;
  IF jsonb_typeof(NEW.capacity_topology_snapshot) <> 'array' THEN
    RAISE EXCEPTION 'the hold topology of a selection is not an array'
      USING ERRCODE = '23514';
  END IF;
  FOR entry IN
    SELECT * FROM jsonb_array_elements(NEW.capacity_topology_snapshot)
  LOOP
    IF jsonb_typeof(entry) <> 'object' THEN
      RAISE EXCEPTION 'the hold topology of a selection is not an array of objects'
        USING ERRCODE = '23514';
    END IF;
    IF NOT (entry ? 'capacity_unit_id') OR NOT (entry ? 'seats_per_quantity') THEN
      RAISE EXCEPTION 'the hold topology of a selection is incomplete'
        USING ERRCODE = '23514';
    END IF;
    IF (entry - 'capacity_unit_id' - 'seats_per_quantity') <> '{}'::jsonb THEN
      RAISE EXCEPTION 'the hold topology of a selection has an unexpected key'
        USING ERRCODE = '23514';
    END IF;
    IF jsonb_typeof(entry -> 'capacity_unit_id') <> 'string' THEN
      RAISE EXCEPTION 'the capacity unit of the hold topology is not an identifier'
        USING ERRCODE = '23514';
    END IF;
    IF jsonb_typeof(entry -> 'seats_per_quantity') <> 'number' THEN
      RAISE EXCEPTION 'the seats of the hold topology are not a number'
        USING ERRCODE = '23514';
    END IF;
    unit_id := entry ->> 'capacity_unit_id';
    IF unit_id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
      RAISE EXCEPTION 'the capacity unit of the hold topology is not a canonical identifier'
        USING ERRCODE = '23514';
    END IF;
    seats := entry ->> 'seats_per_quantity';
    IF seats !~ '^[1-9][0-9]*$' THEN
      RAISE EXCEPTION 'the seats of the hold topology are not a positive integer'
        USING ERRCODE = '23514';
    END IF;
    IF unit_id = ANY(seen_unit_ids) THEN
      RAISE EXCEPTION 'the capacity unit of the hold topology is stored twice'
        USING ERRCODE = '23514';
    END IF;
    seen_unit_ids := array_append(seen_unit_ids, unit_id);
  END LOOP;
  RETURN NEW;
END;
$$
"""

#: The guard of the stored evidence. The topology is written once, the
#: fields that interpret it are frozen for every selection that carries
#: evidence, and the option of such a selection may only stay the same or
#: be cleared by the foreign key of the deleted option.
_TOPOLOGY_GUARD = """
CREATE FUNCTION protect_event_registration_option_selection_topology()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.capacity_topology_snapshot IS DISTINCT FROM OLD.capacity_topology_snapshot THEN
    RAISE EXCEPTION 'the capacity hold topology of a registration selection is write-once'
      USING ERRCODE = '23514';
  END IF;
  IF OLD.capacity_topology_snapshot IS NOT NULL
    AND NEW.option_id IS DISTINCT FROM OLD.option_id
    AND NEW.option_id IS NOT NULL
  THEN
    RAISE EXCEPTION 'the capacity hold evidence cannot be rebound to another option'
      USING ERRCODE = '23514';
  END IF;
  IF OLD.capacity_topology_snapshot IS NOT NULL AND (
    NEW.registration_id IS DISTINCT FROM OLD.registration_id
    OR NEW.quantity IS DISTINCT FROM OLD.quantity
    OR NEW.seats_count IS DISTINCT FROM OLD.seats_count
    OR NEW.counts_toward_capacity IS DISTINCT FROM OLD.counts_toward_capacity
    OR NEW.is_donation IS DISTINCT FROM OLD.is_donation
  ) THEN
    RAISE EXCEPTION 'the capacity hold evidence of a registration selection is immutable'
      USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END;
$$
"""

#: The trigger that proves the shape of the stored topology. It is
#: independent of the immutability trigger, so a malformed topology is
#: refused when it is written and not only when it is changed.
_TOPOLOGY_VALIDATION_TRIGGER = """
CREATE TRIGGER event_registration_option_selections_topology_valid_trigger
BEFORE INSERT OR UPDATE ON event_registration_option_selections
FOR EACH ROW EXECUTE FUNCTION validate_event_registration_option_selection_topology()
"""

_TOPOLOGY_IMMUTABILITY_TRIGGER = """
CREATE TRIGGER event_registration_option_selections_topology_immutable_trigger
BEFORE UPDATE ON event_registration_option_selections
FOR EACH ROW EXECUTE FUNCTION protect_event_registration_option_selection_topology()
"""

#: The check that binds the stored topology to the selection that owns it.
#: It only compares the columns of the row, so it stays a constraint.
_TOPOLOGY_SELECTION_CHECK = (
    "capacity_topology_snapshot IS NULL OR (counts_toward_capacity "
    "AND NOT is_donation AND seats_count > 0)"
)


def _assert_topology_evidence_is_empty() -> None:
    """Refuse the downgrade while durable hold evidence exists.

    The lock is taken before the evidence is counted, so a concurrent
    write cannot slip a topology into the column between the check and
    the drop of the column.
    """
    op.execute(
        "LOCK TABLE event_registration_option_selections "
        "IN ACCESS EXCLUSIVE MODE"
    )
    evidence_rows = op.get_bind().execute(
        sa.text(
            "SELECT count(*) FROM event_registration_option_selections "
            "WHERE capacity_topology_snapshot IS NOT NULL"
        )
    ).scalar()
    if evidence_rows:
        raise RuntimeError(DOWNGRADE_REFUSAL_MESSAGE)


def upgrade() -> None:
    op.add_column(
        "event_registration_option_selections",
        sa.Column(
            "capacity_topology_snapshot",
            postgresql.JSONB(),
            nullable=True,
        ),
    )
    op.execute(_TOPOLOGY_VALIDATOR)
    op.execute(_TOPOLOGY_GUARD)
    op.create_check_constraint(
        "event_registration_option_selections_topology_selection_check",
        "event_registration_option_selections",
        _TOPOLOGY_SELECTION_CHECK,
    )
    op.execute(_TOPOLOGY_VALIDATION_TRIGGER)
    op.execute(_TOPOLOGY_IMMUTABILITY_TRIGGER)


def downgrade() -> None:
    _assert_topology_evidence_is_empty()
    op.execute(
        "DROP TRIGGER event_registration_option_selections_topology_immutable_trigger "
        "ON event_registration_option_selections"
    )
    op.execute(
        "DROP TRIGGER event_registration_option_selections_topology_valid_trigger "
        "ON event_registration_option_selections"
    )
    op.execute(
        "DROP FUNCTION protect_event_registration_option_selection_topology()"
    )
    op.execute(
        "DROP FUNCTION validate_event_registration_option_selection_topology()"
    )
    op.drop_constraint(
        "event_registration_option_selections_topology_selection_check",
        "event_registration_option_selections",
        type_="check",
    )
    op.drop_column(
        "event_registration_option_selections",
        "capacity_topology_snapshot",
    )
