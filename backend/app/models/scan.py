"""
SQLAlchemy models for scan data.

Defines the Scan and Finding tables.
"""

from datetime import datetime, timezone

from app.core.database import Base
from sqlalchemy import JSON, Column, DateTime, ForeignKey, Index, Integer, String, Text, desc


class Scan(Base):
    """Represents a smart contract scan result."""

    __tablename__ = "scans"
    __table_args__ = (
        # Indexes for common query patterns
        Index("idx_scans_scanned_at", desc("scanned_at")),  # GET /scans ordering (DESC)
        Index("idx_scans_created_at", "created_at"),  # Alternative time ordering
        Index("idx_scans_overall_score", "overall_score"),  # Score-based filtering
        Index("idx_scans_status", "status"),  # Status filtering
        Index("idx_scans_contract_name", "contract_name"),  # Name search/filtering
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, index=True)
    # API key that created the scan.  NULL for a scan submitted without a
    # key; such scans are readable by anyone.
    api_key_id = Column(
        Integer, ForeignKey("api_keys.id", ondelete="CASCADE"), nullable=True, index=True
    )
    contract_name = Column(String(255), nullable=False)
    source_code = Column(Text, nullable=False)
    status = Column(String(50), default="completed")

    # Analysis results
    vulnerabilities_count = Column(Integer, default=0)
    severity_breakdown = Column(JSON, nullable=True)
    overall_score = Column(Integer, default=100)
    summary = Column(Text, nullable=True)
    findings = Column(JSON, nullable=True)  # JSON list of finding dicts

    # Timestamps
    scanned_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
