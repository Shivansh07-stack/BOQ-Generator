"""Measurement package: unit verification, geometry primitives, audits, switchboards, and sheet reconciliation."""

from __future__ import annotations

from .checks import (
    _cross_check_openings,
    _deduplicate_same_block_inserts,
    _deduplicate_tags,
    check_overlay_coincidence,
)
from .geometry import (
    _lwpolyline_to_ring,
    closed_polylines_area_minus_holes,
    measure_floor_areas,
    measure_paired_wall_centerlines,
    polyline_length,
)
from .models import (
    INSUNITS_NAMES,
    MeasuredItem,
    MeasurementReport,
    NeedsReviewItem,
    OpeningCrossCheck,
    SheetReconciliation,
    UnitCheckResult,
    UnitVerificationError,
)
from .pipeline import measure_approved_sheets
from .switchboards import _SWITCH_CANONICAL_MAP, _normalize_switch_line, parse_switchboard_callouts
from .units import verify_drawing_units

__all__ = [
    "INSUNITS_NAMES",
    "MeasuredItem",
    "MeasurementReport",
    "NeedsReviewItem",
    "OpeningCrossCheck",
    "SheetReconciliation",
    "UnitCheckResult",
    "UnitVerificationError",
    "_SWITCH_CANONICAL_MAP",
    "_cross_check_openings",
    "_deduplicate_same_block_inserts",
    "_deduplicate_tags",
    "_lwpolyline_to_ring",
    "_normalize_switch_line",
    "check_overlay_coincidence",
    "closed_polylines_area_minus_holes",
    "measure_approved_sheets",
    "measure_floor_areas",
    "measure_paired_wall_centerlines",
    "parse_switchboard_callouts",
    "polyline_length",
    "verify_drawing_units",
]
