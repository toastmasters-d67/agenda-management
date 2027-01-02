"""email_campaigns

Revision ID: 0034
Revises: 0033
Create Date: 2027-01-02 00:00:00.000000

Email marketing (/email): a club's mailing list, the emails written for it, and
what happened to each copy sent.

- club_email_settings: which mailbox a club sends from. The address is set by a
  system admin only — the app may send as any mailbox it was granted, so a club
  choosing its own could send as another club.
- email_contacts: people who are not members (guests). Members are read live
  from `users`, never copied here.
- email_suppressions: who must not be mailed by this club again. Separate from
  the contacts, so deleting or re-importing someone never re-subscribes them.
- email_campaigns / email_recipients: one email, and one row per copy. The
  rows are also the send queue (see _mail_tick in api/index.py).
"""
from typing import Sequence, Union

from alembic import op


revision: str = '0034'
down_revision: Union[str, None] = '0033'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS club_email_settings (
            club_id      INTEGER PRIMARY KEY REFERENCES clubs(id) ON DELETE CASCADE,
            sender_email VARCHAR(254) NOT NULL DEFAULT '',
            sender_name  VARCHAR(100) NOT NULL DEFAULT '',
            reply_to     VARCHAR(254) NOT NULL DEFAULT '',
            footer       VARCHAR(500) NOT NULL DEFAULT '',
            updated_at   TIMESTAMPTZ DEFAULT NOW()
        )
    """)
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_club_email_sender"
               " ON club_email_settings (sender_email) WHERE sender_email <> ''")
    op.execute("""
        CREATE TABLE IF NOT EXISTS email_contacts (
            id           SERIAL PRIMARY KEY,
            club_id      INTEGER      NOT NULL REFERENCES clubs(id) ON DELETE CASCADE,
            email        VARCHAR(254) NOT NULL,
            name         VARCHAR(100) NOT NULL DEFAULT '',
            tags         JSONB        NOT NULL DEFAULT '[]'::jsonb,
            source       VARCHAR(200) NOT NULL DEFAULT '',
            consent_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            created_by   VARCHAR(50),
            created_at   TIMESTAMPTZ  DEFAULT NOW(),
            UNIQUE (club_id, email)
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS email_suppressions (
            club_id    INTEGER      NOT NULL REFERENCES clubs(id) ON DELETE CASCADE,
            email      VARCHAR(254) NOT NULL,
            reason     VARCHAR(30)  NOT NULL DEFAULT 'unsubscribed',
            created_at TIMESTAMPTZ  DEFAULT NOW(),
            PRIMARY KEY (club_id, email)
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS email_campaigns (
            id           SERIAL PRIMARY KEY,
            club_id      INTEGER      NOT NULL REFERENCES clubs(id) ON DELETE CASCADE,
            agenda_id    INTEGER      REFERENCES agendas(id) ON DELETE SET NULL,
            subject      VARCHAR(200) NOT NULL DEFAULT '',
            preheader    VARCHAR(200) NOT NULL DEFAULT '',
            blocks       JSONB        NOT NULL DEFAULT '[]'::jsonb,
            design       JSONB        NOT NULL DEFAULT '{}'::jsonb,
            audience     JSONB        NOT NULL DEFAULT '{}'::jsonb,
            status       VARCHAR(20)  NOT NULL DEFAULT 'draft'
                         CHECK (status IN ('draft','scheduled','sending','paused','sent','cancelled')),
            error        TEXT,
            scheduled_at TIMESTAMPTZ,
            started_at   TIMESTAMPTZ,
            finished_at  TIMESTAMPTZ,
            created_by   VARCHAR(50),
            sent_by      VARCHAR(50),
            created_at   TIMESTAMPTZ  DEFAULT NOW(),
            updated_at   TIMESTAMPTZ  DEFAULT NOW()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_email_campaigns_club ON email_campaigns (club_id, id DESC)")
    op.execute("""
        CREATE TABLE IF NOT EXISTS email_recipients (
            id          SERIAL PRIMARY KEY,
            campaign_id INTEGER      NOT NULL REFERENCES email_campaigns(id) ON DELETE CASCADE,
            email       VARCHAR(254) NOT NULL,
            name        VARCHAR(100) NOT NULL DEFAULT '',
            token       VARCHAR(40)  NOT NULL UNIQUE,
            status      VARCHAR(20)  NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued','sending','sent','failed','unknown','skipped','cancelled')),
            error       TEXT,
            claimed_at  TIMESTAMPTZ,
            sent_at     TIMESTAMPTZ,
            clicks      JSONB        NOT NULL DEFAULT '{}'::jsonb,
            UNIQUE (campaign_id, email)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_email_recipients_queue"
               " ON email_recipients (campaign_id, id) WHERE status IN ('queued','sending')")


def downgrade() -> None:
    for t in ("email_recipients", "email_campaigns", "email_suppressions", "email_contacts",
              "club_email_settings"):
        op.execute(f"DROP TABLE IF EXISTS {t}")
