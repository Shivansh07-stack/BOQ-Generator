"""Dataclasses, exceptions, and unit lookup constants for CAD measurement."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


INSUNITS_NAMES: dict[int, tuple[str, float]] = {
    0: ("Unitless", 0.0),
    1: ("Inches", 0.0254),
    2: ("Feet", 0.3048),
    3: ("Miles", 1609.344),
    4: ("Millimeters", 0.001),
    5: ("Centimeters", 0.01),
    6: ("Meters", 1.0),
}


class UnitVerificationError(ValueError):
    """Raised when drawing units are unset, invalid, or fail dimension cross-checks."""


@dataclass
class UnitCheckResult:
    """Verified drawing unit metadata and physical scale sanity metrics."""

    insunits: int
    unit_name: str
    to_meters: float
    to_sq_meters: float
    dimstyle_name: str | None
    dimlunit: int | None
    dimlfac: float | None
    sample_dimensions_checked: int
    sample_min_in: float | None
    sample_median_in: float | None
    sample_max_in: float | None
    door_width_median_in: float | None
    door_width_m: float | None
    status: str
    note: str


@dataclass
class MeasuredItem:
    """Single unpriced measured line item ready for classification and pricing."""

    item_id: str
    floor: str
    sheet_id: str
    slot: str
    block_name: str
    resolved_name: str
    layer: str
    measurement_kind: str  # "count", "length", "area", "switchboard_component", "modular_box"
    quantity: float
    unit: str
    working: str
    handles: list[str]
    nearby_texts: list[str]
    legend_text: str
    spec_hint: str = ""
    raw_quantity: float | None = None
    duplicate_handles: list[str] = field(default_factory=list)


@dataclass
class NeedsReviewItem:
    """Uncertain, excluded, mismatched, or missing item logged for human review."""

    floor: str
    sheet_id: str
    slot: str
    item: str
    reason: str
    handles: list[str] = field(default_factory=list)


@dataclass
class OpeningCrossCheck:
    """Door / Window / Ventilator block-vs-tag reconciliation for one floor & slot."""

    floor: str
    sheet_id: str
    cross_check_sheet: str
    slot: str
    block_count: int
    tag_count: int
    unique_tag_count: int
    mismatch: int
    tag_breakdown: dict[str, int]
    orphan_tag_handles: list[str]
    duplicate_tag_handles: list[str]
    note: str


@dataclass
class SheetReconciliation:
    """Per-sheet 100% accounting across all top-level modelspace entities."""

    sheet_id: str
    slot: str
    floor: str
    total_entities: int
    counted_count: int
    annotation_count: int
    excluded_count: int
    unaccounted_count: int
    exclusion_breakdown: dict[str, int]


@dataclass
class MeasurementReport:
    """Complete output of Step 2 measurement."""

    unit_check: UnitCheckResult
    overlay_checks: list[dict[str, Any]]
    items: list[MeasuredItem]
    needs_review: list[NeedsReviewItem]
    opening_checks: list[OpeningCrossCheck]
    switchboard_summaries: list[dict[str, Any]]
    reconciliations: list[SheetReconciliation]
