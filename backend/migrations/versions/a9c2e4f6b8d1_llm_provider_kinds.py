"""llm provider kinds

org_llm_credentials.provider becomes a closed list (openrouter | openai | google
| groq | mistral | xai | custom) held by a CHECK, by the same technique as
ck_tasks_status. Until now the column was free text that nothing read: the
address did all the work, and the form's default wrote 'openai' whatever the
address was.

The backfill therefore goes by the address, not by the old value: a row whose
address is a listed provider's becomes that provider, and every other row
becomes 'custom' — which is exactly how it behaved, an address typed by hand.
The addresses are written out here rather than imported from the catalogue: a
migration describes the data as it was on its day, and the catalogue moves on.

Revision ID: a9c2e4f6b8d1
Revises: f4b8d2c6a1e9
Create Date: 2026-12-08 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'a9c2e4f6b8d1'
down_revision: Union[str, Sequence[str], None] = 'f4b8d2c6a1e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(
        """
        UPDATE org_llm_credentials
        SET provider = CASE rtrim(base_url, '/')
            WHEN 'https://openrouter.ai/api/v1' THEN 'openrouter'
            WHEN 'https://api.openai.com/v1' THEN 'openai'
            WHEN 'https://generativelanguage.googleapis.com/v1beta/openai' THEN 'google'
            WHEN 'https://api.groq.com/openai/v1' THEN 'groq'
            WHEN 'https://api.mistral.ai/v1' THEN 'mistral'
            WHEN 'https://api.x.ai/v1' THEN 'xai'
            ELSE 'custom'
        END,
        -- The trailing slash goes too: a listed provider's address is compared
        -- with the catalogue's when deciding whether the stored key still applies.
        base_url = rtrim(base_url, '/')
        """
    )
    op.create_check_constraint(
        'ck_org_llm_credentials_provider',
        'org_llm_credentials',
        "provider IN ('openrouter', 'openai', 'google', 'groq', 'mistral', 'xai', 'custom')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    # The values stay: the column was free text before, and every value of the
    # list is valid free text.
    op.drop_constraint('ck_org_llm_credentials_provider', 'org_llm_credentials', type_='check')
