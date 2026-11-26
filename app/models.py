"""Pydantic request/response models."""

from __future__ import annotations

from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel, Field, StrictInt, field_validator

from .services import DomainError, parse_decimal_interval


class RawRecordIn(BaseModel):
    sample_id: StrictInt = Field(..., description="Unique sampling number within the batch")
    temp_code: StrictInt = Field(..., description="Raw integer temperature code")


class BatchIn(BaseModel):
    batch_id: str = Field(..., min_length=1, max_length=128)
    probe_id: str = Field(..., min_length=1, max_length=128)
    records: List[RawRecordIn] = Field(..., min_length=1, max_length=200)

    @field_validator("batch_id", "probe_id")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value.strip()


class CheckIn(BaseModel):
    sample_id: StrictInt
    low_c: Decimal
    high_c: Decimal
    seen_version: StrictInt = Field(
        ..., ge=0,
        description="Check version the inspector saw; use 0 for the first check",
    )

    @field_validator("low_c", "high_c")
    @classmethod
    def _finite(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("must be a finite number")
        return value


class AvailableItem(BaseModel):
    sample_id: int
    temperature_c: float


class PendingItem(BaseModel):
    sample_id: int
    reason: str


class AddedItem(BaseModel):
    sample_id: int
    temperature_c: float


class ChangedItem(BaseModel):
    sample_id: int
    previous_temperature_c: float
    temperature_c: float


class WithdrawnItem(BaseModel):
    sample_id: int
    previous_temperature_c: float
    reason: str


class SupplyResponse(BaseModel):
    batch_id: str
    version: int
    supply_status: str  # ok | no_checks_yet | check_conflict
    passing_segments: List[List[int]]
    available: List[AvailableItem]
    pending: List[PendingItem]
    added: Optional[List[AddedItem]] = None
    changed: Optional[List[ChangedItem]] = None
    withdrawn: Optional[List[WithdrawnItem]] = None
    since_version: Optional[int] = None


class BatchMeta(BaseModel):
    batch_id: str
    probe_id: str
    created_at: str
    record_count: int
    version: int


class CheckResponse(BaseModel):
    batch_id: str
    version: int
    check_id: int
    sample_id: int
    low_c: Decimal
    high_c: Decimal


class TraceQueryIn(BaseModel):
    """Body for the retroactive impact query (POST variant).

    ``check_id`` / ``sample_id`` are canonical; a few descriptive aliases are
    accepted for convenience.
    """

    model_config = {"extra": "ignore"}

    check_id: Optional[StrictInt] = None
    sample_id: Optional[StrictInt] = None
    check_order_id: Optional[StrictInt] = None
    check_sheet_id: Optional[StrictInt] = None

    def resolved_check_id(self) -> Optional[int]:
        return (
            self.check_id
            if self.check_id is not None
            else (
                self.check_order_id
                if self.check_order_id is not None
                else self.check_sheet_id
            )
        )


class TraceDifferenceItem(BaseModel):
    version: int = Field(..., description="Check/supply version where supply differed")
    sample_id: int
    actual_temperature_c: Optional[float] = Field(
        None, description="Temperature actually supplied; null when not supplied"
    )
    assumed_temperature_c: Optional[float] = Field(
        None, description="Temperature under the never-submitted assumption; null if unsupplied"
    )
    hypothetical_temperature_c: Optional[float] = Field(
        None, description="Alias of assumed_temperature_c"
    )


class TraceResponse(BaseModel):
    batch_id: str
    check_id: int
    sample_id: int
    wrong_sample_id: int
    start_version: int = Field(..., description="Version that stored the wrong sheet")
    from_version: int = Field(..., description="Alias of start_version")
    correction_version: Optional[int] = Field(
        None, description="First later check correcting the wrong sheet's sample"
    )
    end_version: int = Field(..., description="Last compared version (correction-1 or upper_version)")
    to_version: int = Field(..., description="Alias of end_version")
    upper_version: int = Field(
        ..., description="Pinned version upper bound read by this query; newer commits are excluded"
    )
    version: int = Field(..., description="Alias of upper_version, mirroring the supply 'version' field")
    snapshot_version: int = Field(..., description="Alias of upper_version")
    version_upper_bound: int = Field(..., description="Alias of upper_version")
    difference_count: int
    differences: List[TraceDifferenceItem]
    affected_versions: List[TraceDifferenceItem]
    affected_version_numbers: List[int]


def validate_interval(payload: CheckIn) -> tuple[Decimal, Decimal]:
    try:
        return parse_decimal_interval(payload.low_c, payload.high_c)
    except DomainError as exc:
        raise ValueError(str(exc)) from exc
