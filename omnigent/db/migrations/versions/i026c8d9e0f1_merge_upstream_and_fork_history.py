"""Join upstream main (2026-12-25) and the fork's migration history.

Both parent revisions remain unchanged. This revision reconciles only Alembic
version rows and does not change application schema or data.
"""

from __future__ import annotations

revision: str = "i026c8d9e0f1"
down_revision: tuple[str, ...] = ("h026b7c8d9e0", "3fd1939f09ed")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Join the independently applied parent revisions."""


def downgrade() -> None:
    """Restore both parent markers without changing either schema."""
