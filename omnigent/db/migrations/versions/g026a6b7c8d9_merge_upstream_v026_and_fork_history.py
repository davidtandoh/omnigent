"""Join upstream v0.26.0.dev0 (2026-12-13) and the fork's migration history.

Both parent revisions remain unchanged. This revision reconciles only Alembic
version rows and does not change application schema or data.
"""

from __future__ import annotations

revision: str = "g026a6b7c8d9"
down_revision: tuple[str, ...] = ("oe1a2b3c4d5f", "f023a5b6c7d8")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Join the independently applied parent revisions."""


def downgrade() -> None:
    """Restore both parent markers without changing either schema."""
