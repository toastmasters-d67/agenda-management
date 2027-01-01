"""badge_mqtt_v2

Revision ID: 0032
Revises: 0031
Create Date: 2027-01-01 00:00:00.000000

The device protocol agreed in 2027-01 (README「機台管理」): badges log in with
JWTs instead of an MQTT password, the platform pushes what they show, and an
admin can light up one badge picked at random in an activity.

- machines.device_uuid is the public deviceId, and what marks a row as an MQTT
  device (mqtt_username did that before). assignment_id names one wearer's
  turn with the badge; profile_revision only ever goes up, across wearers.
- clear_retained: the broker still keeps a message for an earlier wearer that
  has to be removed (done as soon as the broker can be reached).
- machine_operations: every REGISTER / PROFILE_UPDATE sent, and how it ended.
- activities, groups (nested), participants: who a draw can pick.
- badge_commands: every draw. (activity_id, request_id) makes a retry return
  the first pick.
"""
from typing import Sequence, Union

from alembic import op


revision: str = '0032'
down_revision: Union[str, None] = '0031'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE machines
            ADD COLUMN device_uuid       UUID UNIQUE,
            ADD COLUMN components        JSONB,
            ADD COLUMN assignment_id     VARCHAR(40) UNIQUE,
            ADD COLUMN profile_revision  INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN profile           JSONB,
            ADD COLUMN profile_edited_at TIMESTAMPTZ,
            ADD COLUMN clear_retained    BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN last_report       JSONB,
            ADD COLUMN reported_at       TIMESTAMPTZ
    """)
    op.execute("UPDATE machines SET device_uuid = gen_random_uuid() WHERE mqtt_username IS NOT NULL")
    op.execute("""
        ALTER TABLE machines
            DROP COLUMN mqtt_username, DROP COLUMN mqtt_password_hash, DROP COLUMN credential_version
    """)
    op.execute("CREATE SEQUENCE machine_assignment_seq")
    op.execute("""
        CREATE TABLE machine_operations (
            id            SERIAL PRIMARY KEY,
            operation_id  VARCHAR(40) NOT NULL UNIQUE,
            machine_id    INTEGER     NOT NULL REFERENCES machines(id) ON DELETE CASCADE,
            operation     VARCHAR(20) NOT NULL CHECK (operation IN ('REGISTER', 'PROFILE_UPDATE')),
            assignment_id VARCHAR(40),
            revision      INTEGER,
            status        VARCHAR(20) NOT NULL DEFAULT 'PENDING'
                          CHECK (status IN ('PENDING', 'MESSAGE_SENT', 'REGISTERED', 'APPLIED', 'FAILED')),
            error_code    VARCHAR(100),
            deadline_at   TIMESTAMPTZ,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    op.execute("CREATE INDEX ix_machine_operations_latest ON machine_operations (machine_id, operation, id DESC)")
    op.execute("CREATE INDEX ix_machine_operations_open ON machine_operations (status)"
               " WHERE status IN ('PENDING', 'MESSAGE_SENT')")
    op.execute("""
        CREATE TABLE activities (
            id          SERIAL PRIMARY KEY,
            club_id     INTEGER      NOT NULL REFERENCES clubs(id) ON DELETE CASCADE,
            name        VARCHAR(100) NOT NULL,
            status      VARCHAR(20)  NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT', 'ACTIVE', 'FINISHED')),
            created_by  VARCHAR(50),
            created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW()
        )
    """)
    op.execute("CREATE INDEX ix_activities_club ON activities (club_id, id DESC)")
    op.execute("""
        CREATE TABLE activity_groups (
            id          SERIAL PRIMARY KEY,
            activity_id INTEGER      NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
            parent_id   INTEGER      REFERENCES activity_groups(id) ON DELETE CASCADE,
            name        VARCHAR(100) NOT NULL
        )
    """)
    op.execute("CREATE INDEX ix_activity_groups_activity ON activity_groups (activity_id)")
    op.execute("""
        CREATE TABLE activity_participants (
            id            SERIAL PRIMARY KEY,
            activity_id   INTEGER     NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
            username      VARCHAR(50) NOT NULL REFERENCES users(username) ON DELETE CASCADE,
            group_id      INTEGER     REFERENCES activity_groups(id) ON DELETE SET NULL,
            checked_in_at TIMESTAMPTZ,
            UNIQUE (activity_id, username)
        )
    """)
    # participant_id and username are kept as they were: the record of a draw
    # outlives the participant.
    op.execute("""
        CREATE TABLE badge_commands (
            id             SERIAL PRIMARY KEY,
            command_id     VARCHAR(40)  NOT NULL UNIQUE,
            activity_id    INTEGER      NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
            request_id     VARCHAR(100) NOT NULL,
            group_id       INTEGER,
            participant_id INTEGER      NOT NULL,
            username       VARCHAR(50)  NOT NULL,
            machine_id     INTEGER      NOT NULL REFERENCES machines(id) ON DELETE CASCADE,
            assignment_id  VARCHAR(40)  NOT NULL,
            command_type   VARCHAR(40)  NOT NULL,
            parameters     JSONB        NOT NULL,
            status         VARCHAR(20)  NOT NULL DEFAULT 'PENDING'
                           CHECK (status IN ('PENDING', 'MESSAGE_SENT', 'ACCEPTED', 'SUCCEEDED',
                                             'FAILED', 'EXPIRED', 'TIMED_OUT')),
            error_code     VARCHAR(100),
            sent_at        TIMESTAMPTZ,
            expires_at     TIMESTAMPTZ  NOT NULL,
            deadline_at    TIMESTAMPTZ  NOT NULL,
            created_by     VARCHAR(50),
            created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            updated_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            UNIQUE (activity_id, request_id)
        )
    """)
    op.execute("CREATE INDEX ix_badge_commands_open ON badge_commands (machine_id)"
               " WHERE status IN ('PENDING', 'MESSAGE_SENT', 'ACCEPTED')")


def downgrade() -> None:
    op.execute("DROP TABLE badge_commands, activity_participants, activity_groups, activities, machine_operations")
    op.execute("DROP SEQUENCE machine_assignment_seq")
    op.execute("""
        ALTER TABLE machines
            ADD COLUMN mqtt_username      VARCHAR(100) UNIQUE,
            ADD COLUMN mqtt_password_hash TEXT,
            ADD COLUMN credential_version INTEGER NOT NULL DEFAULT 0
    """)
    # Still marked as devices; they have to register again to get a password.
    op.execute("UPDATE machines SET mqtt_username = 'nb-' || serial WHERE device_uuid IS NOT NULL")
    op.execute("""
        ALTER TABLE machines
            DROP COLUMN device_uuid, DROP COLUMN components, DROP COLUMN assignment_id,
            DROP COLUMN profile_revision, DROP COLUMN profile, DROP COLUMN profile_edited_at,
            DROP COLUMN clear_retained, DROP COLUMN last_report, DROP COLUMN reported_at
    """)
