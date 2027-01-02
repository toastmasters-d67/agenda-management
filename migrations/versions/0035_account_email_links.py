"""account_email_links

Revision ID: 0035
Revises: 0034
Create Date: 2027-01-02 12:00:00.000000

Links mailed to one person: "set a new password" and "confirm this sign-up".

- account_tokens: the links that are still good. Only a hash is kept, so the
  table cannot be used to get into an account.
- users.verify_email: the mailbox a sign-up says it owns, until that is proved.
  It is not users.email: an unproved address must not reserve it, nor be what a
  Microsoft sign-in or a password reset goes by.
- users.sessions_from: logins issued before this are over (set by a reset).
- email_sender_codes: codes mailed to the mailbox a club wants to send from, to
  prove the club reads it. The newest one of a club counts; older ones are kept
  a while for the limits.
"""
from typing import Sequence, Union

from alembic import op


revision: str = '0035'
down_revision: Union[str, None] = '0034'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS verify_email VARCHAR(254)")
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS sessions_from TIMESTAMPTZ")
    op.execute("""
        CREATE TABLE IF NOT EXISTS account_tokens (
            token_hash CHAR(64)     PRIMARY KEY,
            username   VARCHAR(50)  NOT NULL REFERENCES users(username) ON DELETE CASCADE,
            purpose    VARCHAR(10)  NOT NULL CHECK (purpose IN ('reset','verify')),
            email      VARCHAR(254) NOT NULL,
            created_at TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ  NOT NULL
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_account_tokens_created ON account_tokens (purpose, created_at)")

    op.execute("""
        CREATE TABLE IF NOT EXISTS email_sender_codes (
            id         SERIAL PRIMARY KEY,
            club_id    INTEGER      NOT NULL REFERENCES clubs(id) ON DELETE CASCADE,
            email      VARCHAR(254) NOT NULL,
            code_hash  CHAR(64)     NOT NULL,
            attempts   INTEGER      NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS email_sender_codes")
    op.execute("DROP TABLE IF EXISTS account_tokens")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS sessions_from")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS verify_email")
