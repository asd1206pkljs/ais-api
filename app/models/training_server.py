import uuid
from datetime import datetime

from sqlalchemy import DateTime, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class TrainingServer(Base):
    """A registered training server (design doc 03 §3.1).

    Agents authenticate with X-Server-Id / X-Server-Key; only sha256(key) is
    stored. `exp_servers` (exp-web's SSH registry) is a different table and is
    left untouched.
    """

    __tablename__ = "training_servers"

    server_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    # ServerStatus: active | disabled (disabled servers are never assigned jobs)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default=text("'active'")
    )
    api_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # Hardware spec: entered by the admin, or filled from the agent's `capacity`
    # when the admin left it at 0.
    gpu_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    gpu_memory_gb: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    cpu_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    memory_gb: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    max_concurrent_jobs: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    labels: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The `resources` object of the latest heartbeat, verbatim.
    last_resources: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    agent_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Scheduler tie-break: among equally free servers the one assigned longest ago wins.
    last_assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
