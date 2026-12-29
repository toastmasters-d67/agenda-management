"""device_registration

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-29 00:00:00.000000

Badges that register with a bootstrap secret and get their own MQTT account
(/api/devices/*, see README「機台管理」), next to the pairing-code badges of
0020. Both are rows of `machines`:

- mqtt_username is set once the device has an EMQX account; that is what marks
  it as one of these devices. EMQX holds the account; the hash here is for
  POST /api/devices/login. credential_version goes up with every new password,
  which also ends the access tokens issued before it.
- status gains 'retired': decommissioned for good. The documents' SUSPENDED is
  the existing 'disabled'; ACTIVE is 'pending' or 'active' (unbound / bound).

machine_events is the audit record of suspend / reactivate / retire.
"""
from typing import Sequence, Union

from alembic import op


revision: str = '0031'
down_revision: Union[str, None] = '0030'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE machines
            ADD COLUMN product_id         VARCHAR(64),
            ADD COLUMN hardware_revision  VARCHAR(32),
            ADD COLUMN firmware_version   VARCHAR(32),
            ADD COLUMN mqtt_username      VARCHAR(100) UNIQUE,
            ADD COLUMN mqtt_password_hash TEXT,
            ADD COLUMN credential_version INTEGER NOT NULL DEFAULT 0
    """)
    op.execute("ALTER TABLE machines DROP CONSTRAINT machines_status_check")
    op.execute("ALTER TABLE machines ADD CONSTRAINT machines_status_check"
               " CHECK (status IN ('pending', 'active', 'disabled', 'retired'))")
    op.execute("""
        CREATE TABLE machine_events (
            id          SERIAL PRIMARY KEY,
            machine_id  INTEGER     NOT NULL REFERENCES machines(id) ON DELETE CASCADE,
            action      VARCHAR(20) NOT NULL CHECK (action IN ('suspend', 'reactivate', 'retire')),
            reason      VARCHAR(50) NOT NULL,
            description TEXT,
            actor       VARCHAR(50),
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    op.execute("CREATE INDEX ix_machine_events_machine ON machine_events (machine_id, id)")


def downgrade() -> None:
    op.execute("DROP TABLE machine_events")
    op.execute("UPDATE machines SET status = 'disabled' WHERE status = 'retired'")
    op.execute("ALTER TABLE machines DROP CONSTRAINT machines_status_check")
    op.execute("ALTER TABLE machines ADD CONSTRAINT machines_status_check"
               " CHECK (status IN ('pending', 'active', 'disabled'))")
    op.execute("""
        ALTER TABLE machines
            DROP COLUMN product_id, DROP COLUMN hardware_revision, DROP COLUMN firmware_version,
            DROP COLUMN mqtt_username, DROP COLUMN mqtt_password_hash, DROP COLUMN credential_version
    """)
