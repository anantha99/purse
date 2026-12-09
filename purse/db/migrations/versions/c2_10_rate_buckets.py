"""C2.10 — shared rate-limit buckets for authenticated connections."""

from alembic import op

revision = "c2_10_rate_buckets"
down_revision = "c1_8_audit_seq"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE connection_rate_buckets (
            connection_id uuid NOT NULL,
            bucket text NOT NULL,
            tokens double precision NOT NULL,
            updated_at double precision NOT NULL,
            CONSTRAINT pk_connection_rate_buckets PRIMARY KEY (connection_id, bucket),
            CONSTRAINT fk_connection_rate_buckets_connection_id_connections
                FOREIGN KEY (connection_id) REFERENCES connections(id) ON DELETE CASCADE
        )
        """
    )


def downgrade() -> None:
    op.drop_table("connection_rate_buckets")
