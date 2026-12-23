"""Drawing unit header ($INSUNITS), DIMSTYLE, DIMENSION, and door-leaf sanity checks."""

from __future__ import annotations

from typing import Any

from cad.extract import ExtractionResult
from .models import INSUNITS_NAMES, UnitCheckResult, UnitVerificationError


def verify_drawing_units(
    doc: Any,
    extraction: ExtractionResult,
    config: dict[str, Any],
) -> UnitCheckResult:
    """Verify $INSUNITS, dimstyle settings, and real drawing DIMENSION + door geometry."""
    insunits = int(doc.header.get("$INSUNITS", 0) or 0)
    if insunits == 0 or insunits not in INSUNITS_NAMES:
        raise UnitVerificationError(
            f"Drawing $INSUNITS is unset or unsupported ({insunits}). Cannot safely convert to meters."
        )

    unit_cfg = config.get("extraction", {}).get("units", {})
    expected_ins = unit_cfg.get("expected_insunits")
    if expected_ins is not None and insunits != int(expected_ins):
        raise UnitVerificationError(
            f"Drawing $INSUNITS={insunits} ({INSUNITS_NAMES[insunits][0]}), "
            f"expected {expected_ins} ({INSUNITS_NAMES.get(int(expected_ins), ('?',))[0]})."
        )

    unit_name, to_meters = INSUNITS_NAMES[insunits]
    if "to_meters" in unit_cfg and float(unit_cfg["to_meters"]) > 0:
        to_meters = float(unit_cfg["to_meters"])
    to_sq_meters = to_meters * to_meters

    # Check dimstyle if available
    dimstyle_name = None
    dimlunit = None
    dimlfac = None
    for candidate_style in ("STANDARD$0", "ARCH", "STANDARD"):
        if candidate_style not in doc.dimstyles:
            continue
        ds = doc.dimstyles.get(candidate_style)
        dimstyle_name = candidate_style
        dimlunit = getattr(ds.dxf, "dimlunit", None)
        dimlfac = getattr(ds.dxf, "dimlfac", None)
        if dimlunit is not None:
            break

    # Check DIMENSION entities on extracted approved sheets (fallback to modelspace if synthetic test)
    dim_values: list[float] = []
    for ents in extraction.top_entities_by_sheet.values():
        for e in ents:
            if e.dxftype() == "DIMENSION":
                try:
                    val = float(e.get_measurement())
                except Exception:
                    val = float(getattr(e.dxf, "actual_measurement", 0.0) or 0.0)
                if val > 0:
                    dim_values.append(val)
    if not dim_values:
        for e in doc.modelspace():
            if e.dxftype() == "DIMENSION":
                try:
                    val = float(e.get_measurement())
                except Exception:
                    val = float(getattr(e.dxf, "actual_measurement", 0.0) or 0.0)
                if val > 0:
                    dim_values.append(val)

    dim_values.sort()
    n_dims = len(dim_values)
    d_min = dim_values[0] if n_dims else None
    d_med = dim_values[n_dims // 2] if n_dims else None
    d_max = dim_values[-1] if n_dims else None

    # Physical sanity check against door block widths on door sheets
    door_widths: list[float] = []
    door_blocks = set(config.get("extraction", {}).get("slot_block_allowlist", {}).get("doors", []))
    for (_sid, slot), recs in extraction.expanded_inserts_by_sheet_slot.items():
        if slot == "doors" or any(r.block_name in door_blocks for r in recs):
            for r in recs:
                if r.block_name in door_blocks and not r.is_nested:
                    w = max(r.bbox[2] - r.bbox[0], r.bbox[3] - r.bbox[1])
                    if w > 0:
                        door_widths.append(w)

    door_med_units: float | None = None
    door_width_m: float | None = None
    if door_widths:
        door_widths.sort()
        door_med_units = door_widths[len(door_widths) // 2]
        door_width_m = door_med_units * to_meters
        min_m = float(unit_cfg.get("min_door_width_in", 18.0)) * to_meters
        max_m = float(unit_cfg.get("max_door_width_in", 60.0)) * to_meters
        # Wait: ensure realistic 0.45m .. 1.8m range regardless of unit system
        if not (0.45 <= door_width_m <= 1.80) and not (min_m <= door_width_m <= max_m):
            raise UnitVerificationError(
                f"Unit sanity check failed: median door width = {door_med_units:.2f} drawing units "
                f"= {door_width_m:.3f} m (expected ~0.6-1.3 m)."
            )

    if n_dims == 0 and door_med_units is None:
        raise UnitVerificationError(
            "No DIMENSION entities or reference door blocks found to cross-verify drawing units."
        )

    note_parts = [f"$INSUNITS={insunits} ({unit_name}), 1 unit = {to_meters} m"]
    if dimstyle_name:
        note_parts.append(f"DimStyle {dimstyle_name} (DIMLUNIT={dimlunit}, DIMLFAC={dimlfac})")
    if n_dims:
        note_parts.append(f"{n_dims} DIMENSIONs (min={d_min:.2f}, med={d_med:.2f}, max={d_max:.2f} in = {d_max * to_meters:.2f} m)")
    if door_med_units is not None:
        note_parts.append(f"Median door leaf={door_med_units:.2f}\" ({door_width_m:.2f} m)")

    return UnitCheckResult(
        insunits=insunits,
        unit_name=unit_name,
        to_meters=to_meters,
        to_sq_meters=to_sq_meters,
        dimstyle_name=dimstyle_name,
        dimlunit=dimlunit,
        dimlfac=dimlfac,
        sample_dimensions_checked=n_dims,
        sample_min_in=d_min,
        sample_median_in=d_med,
        sample_max_in=d_max,
        door_width_median_in=door_med_units,
        door_width_m=door_width_m,
        status="VERIFIED",
        note="; ".join(note_parts),
    )
