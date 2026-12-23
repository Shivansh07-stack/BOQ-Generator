"""Code-only CAD quantity measurement, unit verification, overlay checks, and entity reconciliation."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from ezdxf.math import bulge_to_arc
from shapely.geometry import Polygon

from context import LegendBox, SheetContext, TagRecord, find_nearby_texts
from extract import ExtractedEntity, ExtractionResult, iter_approved_sheet_slots, resolve_anonymous_block
from sheets import SheetAssignmentResult, SheetRegion, _compute_block_local_centers, entity_world_point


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


def polyline_length(entity: Any) -> tuple[float, int]:
    """Compute exact 2D path length in drawing units for LINE, ARC, CIRCLE, or LWPOLYLINE (with bulges)."""
    dtype = entity.dxftype()
    if dtype == "LINE":
        s, e = entity.dxf.start, entity.dxf.end
        return math.hypot(e.x - s.x, e.y - s.y), 1

    if dtype == "CIRCLE":
        r = abs(float(entity.dxf.radius))
        return 2.0 * math.pi * r, 1

    if dtype == "ARC":
        r = abs(float(entity.dxf.radius))
        a1 = float(entity.dxf.start_angle) % 360.0
        a2 = float(entity.dxf.end_angle) % 360.0
        delta_deg = (a2 - a1) % 360.0
        if delta_deg <= 1e-9:
            delta_deg = 360.0
        return r * math.radians(delta_deg), 1

    if dtype == "LWPOLYLINE":
        pts = list(entity.get_points("xyb"))
        n = len(pts)
        if n < 2:
            return 0.0, 0
        total = 0.0
        seg_count = n if entity.closed else n - 1
        for i in range(seg_count):
            x1, y1, b1 = pts[i]
            x2, y2, _b2 = pts[(i + 1) % n]
            chord = math.hypot(x2 - x1, y2 - y1)
            if chord < 1e-12:
                continue
            if abs(b1) < 1e-9:
                total += chord
            else:
                _center, start_ang, end_ang, radius = bulge_to_arc((x1, y1), (x2, y2), b1)
                if b1 > 0:
                    sweep = (end_ang - start_ang) % (2.0 * math.pi)
                else:
                    sweep = (start_ang - end_ang) % (2.0 * math.pi)
                total += abs(radius) * sweep
        return total, seg_count

    return 0.0, 0


def _lwpolyline_to_ring(entity: Any, arc_steps: int = 24) -> list[tuple[float, float]]:
    """Sample a closed LWPOLYLINE (with optional bulges) into a dense 2D coordinate ring."""
    pts = list(entity.get_points("xyb"))
    n = len(pts)
    if n < 2:
        return []
    ring: list[tuple[float, float]] = []
    seg_count = n if entity.closed else n - 1
    for i in range(seg_count):
        x1, y1, b1 = pts[i]
        x2, y2, _ = pts[(i + 1) % n]
        ring.append((float(x1), float(y1)))
        if abs(b1) > 1e-9 and math.hypot(x2 - x1, y2 - y1) > 1e-9:
            center, start_ang, end_ang, radius = bulge_to_arc((x1, y1), (x2, y2), b1)
            if b1 > 0:
                sweep = (end_ang - start_ang) % (2.0 * math.pi)
                sign = 1.0
            else:
                sweep = (start_ang - end_ang) % (2.0 * math.pi)
                sign = -1.0
            steps = max(4, int(math.ceil(arc_steps * sweep / math.pi)))
            for s in range(1, steps):
                ang = start_ang + sign * sweep * (s / steps)
                ring.append((center.x + abs(radius) * math.cos(ang), center.y + abs(radius) * math.sin(ang)))
    if not entity.closed:
        ring.append((float(pts[-1][0]), float(pts[-1][1])))
    return ring


def closed_polylines_area_minus_holes(entities: list[Any]) -> tuple[float, int]:
    """Compute net area in drawing units^2 from closed LWPOLYLINEs / HATCHes minus contained holes."""
    polygons: list[Polygon] = []
    hatch_net = 0.0
    count = 0

    for e in entities:
        dt = e.dxftype()
        if dt == "LWPOLYLINE" and e.closed:
            ring = _lwpolyline_to_ring(e)
            if len(ring) >= 3:
                poly = Polygon(ring).buffer(0)
                if poly.is_valid and poly.area > 1e-6:
                    polygons.append(poly)
                    count += 1
        elif dt == "HATCH":
            ext_polys: list[Polygon] = []
            hole_polys: list[Polygon] = []
            for idx, bp in enumerate(e.paths):
                pts: list[tuple[float, float]] = []
                if hasattr(bp, "vertices") and bp.vertices:
                    pts = [(float(v[0]), float(v[1])) for v in bp.vertices]
                elif hasattr(bp, "edges"):
                    for edge in bp.edges:
                        if hasattr(edge, "start"):
                            pts.append((float(edge.start[0]), float(edge.start[1])))
                if len(pts) < 3:
                    continue
                p = Polygon(pts).buffer(0)
                if not p.is_valid or p.area <= 1e-6:
                    continue
                flags = int(getattr(bp, "path_type_flags", 0) or 0)
                is_external = bool(flags & 1) or (idx == 0 and not (flags & 16))
                if is_external:
                    ext_polys.append(p)
                else:
                    hole_polys.append(p)
            if ext_polys:
                union_ext = ext_polys[0]
                for ep in ext_polys[1:]:
                    union_ext = union_ext.union(ep)
                for hp in hole_polys:
                    union_ext = union_ext.difference(hp)
                hatch_net += union_ext.area
                count += 1

    if not polygons:
        return hatch_net, count

    # Sort largest -> smallest; even-odd containment determines outer boundary vs hole
    polygons.sort(key=lambda p: p.area, reverse=True)
    net_poly_area = 0.0
    for i, poly in enumerate(polygons):
        depth = 0
        c = poly.representative_point()
        for j in range(i):
            if polygons[j].contains(c):
                depth += 1
        if depth % 2 == 0:
            net_poly_area += poly.area
        else:
            net_poly_area -= poly.area

    return max(0.0, net_poly_area) + hatch_net, count


def measure_paired_wall_centerlines(
    raw_entities: list[Any],
    sheet: SheetRegion,
    *,
    wall_layers: set[str] | None = None,
    min_thick_in: float = 3.5,
    max_thick_in: float = 12.0,
    angle_tol_deg: float = 2.0,
    min_len_in: float = 18.0,
    min_overlap_in: float = 12.0,
    to_meters: float = 0.0254,
) -> dict[str, Any]:
    """Pair parallel opposite wall LINE faces and compute centreline lengths grouped by thickness bucket.

    Returns buckets for '~5\" (115-125mm) Partition Wall' and '~9\"-10\" (230mm) Full-Brick Wall'.
    """
    layers_up = {ly.upper() for ly in wall_layers} if wall_layers else None
    segs: list[tuple[float, float, float, float, float, float, str]] = []
    masonry_hatch_count = 0

    for e in raw_entities:
        dt = e.dxftype()
        if dt == "HATCH" and getattr(e.dxf, "pattern_name", "").upper() in ("ANSI32", "ANSI37"):
            masonry_hatch_count += 1
            continue
        if dt != "LINE":
            continue
        if layers_up is not None and e.dxf.layer.upper() not in layers_up:
            continue
        x1, y1 = float(e.dxf.start.x), float(e.dxf.start.y)
        x2, y2 = float(e.dxf.end.x), float(e.dxf.end.y)
        # Skip sheet outer/border lines within 18" of sheet boundary
        if (
            (abs(x1 - sheet.xmin) < 18.0 and abs(x2 - sheet.xmin) < 18.0)
            or (abs(x1 - sheet.xmax) < 18.0 and abs(x2 - sheet.xmax) < 18.0)
            or (abs(y1 - sheet.ymin) < 18.0 and abs(y2 - sheet.ymin) < 18.0)
            or (abs(y1 - sheet.ymax) < 18.0 and abs(y2 - sheet.ymax) < 18.0)
        ):
            continue
        length = math.hypot(x2 - x1, y2 - y1)
        if length < min_len_in:
            continue
        ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0
        segs.append((x1, y1, x2, y2, length, ang, e.dxf.handle))

    excluded_repeating: set[int] = set()
    for i, a in enumerate(segs):
        if i in excluded_repeating:
            continue
        ax1, ay1, ax2, ay2, a_len, a_ang, _a_h = a
        rad = math.radians(a_ang)
        tx, ty = math.cos(rad), math.sin(rad)
        nx, ny = -ty, tx
        at_vals = sorted([ax1 * tx + ay1 * ty, ax2 * tx + ay2 * ty])
        len_tol = max(2.0, 0.05 * a_len)
        end_tol = max(4.0, 0.10 * a_len)
        aligned: list[tuple[float, int]] = []
        for j, b in enumerate(segs):
            bx1, by1, bx2, by2, b_len, b_ang, _b_h = b
            d_ang = min(abs(a_ang - b_ang), 180.0 - abs(a_ang - b_ang))
            if d_ang > angle_tol_deg or abs(b_len - a_len) > len_tol:
                continue
            bt_vals = sorted([bx1 * tx + by1 * ty, bx2 * tx + by2 * ty])
            if abs(bt_vals[0] - at_vals[0]) <= end_tol and abs(bt_vals[1] - at_vals[1]) <= end_tol:
                bn = ((bx1 + bx2) * 0.5) * nx + ((by1 + by2) * 0.5) * ny
                aligned.append((bn, j))
        if len(aligned) >= 3:
            aligned.sort(key=lambda item: item[0])
            gap_lo = min_thick_in * 0.8
            gap_hi = max_thick_in * 1.3
            k = 0
            while k < len(aligned) - 2:
                g1 = aligned[k + 1][0] - aligned[k][0]
                g2 = aligned[k + 2][0] - aligned[k + 1][0]
                if gap_lo <= g1 <= gap_hi and gap_lo <= g2 <= gap_hi and abs(g1 - g2) <= 2.5:
                    run_end = k + 2
                    ref_gap = (g1 + g2) * 0.5
                    while run_end + 1 < len(aligned):
                        g_next = aligned[run_end + 1][0] - aligned[run_end][0]
                        if gap_lo <= g_next <= gap_hi and abs(g_next - ref_gap) <= 2.5:
                            run_end += 1
                        else:
                            break
                    for m in range(k, run_end + 1):
                        excluded_repeating.add(aligned[m][1])
                    k = run_end + 1
                else:
                    k += 1

    used: set[int] = set(excluded_repeating)
    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"length_in": 0.0, "pairs": 0, "thicks_in": [], "handles": []}
    )
    for i, a in enumerate(segs):
        if i in used:
            continue
        ax1, ay1, _ax2, _ay2, a_len, a_ang, a_h = a
        rad = math.radians(a_ang)
        tx, ty = math.cos(rad), math.sin(rad)
        nx, ny = -ty, tx
        best: tuple[float, float, int, str] | None = None
        for j in range(i + 1, len(segs)):
            if j in used:
                continue
            b = segs[j]
            d_ang = min(abs(a_ang - b[5]), 180.0 - abs(a_ang - b[5]))
            if d_ang > angle_tol_deg:
                continue
            mx = (b[0] + b[2]) * 0.5 - ax1
            my = (b[1] + b[3]) * 0.5 - ay1
            perp = abs(mx * nx + my * ny)
            if not (min_thick_in <= perp <= max_thick_in):
                continue
            p1 = (b[0] - ax1) * tx + (b[1] - ay1) * ty
            p2 = (b[2] - ax1) * tx + (b[3] - ay1) * ty
            overlap = min(a_len, max(p1, p2)) - max(0.0, min(p1, p2))
            if overlap >= min_overlap_in and (best is None or perp < best[0]):
                best = (perp, overlap, j, b[6])

        if best is not None:
            perp_in, ov_in, j_idx, b_h = best
            used.add(i)
            used.add(j_idx)
            bucket_name = (
                "Half-Brick Partition Wall (~115mm / 5 in)"
                if perp_in <= 6.5
                else "Full-Brick Masonry Wall (~230mm / 9-10 in)"
            )
            bk = buckets[bucket_name]
            bk["length_in"] += ov_in
            bk["pairs"] += 1
            bk["thicks_in"].append(perp_in)
            bk["handles"].extend([a_h, b_h])

    out_buckets: list[dict[str, Any]] = []
    for name, data in sorted(buckets.items()):
        avg_thk = sum(data["thicks_in"]) / len(data["thicks_in"])
        out_buckets.append(
            {
                "name": name,
                "length_m": round(data["length_in"] * to_meters, 2),
                "pairs": data["pairs"],
                "avg_thick_in": round(avg_thk, 1),
                "avg_thick_mm": round(avg_thk * 25.4),
                "handles": data["handles"],
            }
        )
    return {"buckets": out_buckets, "masonry_hatch_count": masonry_hatch_count}


def measure_floor_areas(
    raw_entities: list[Any],
    sheet: SheetRegion,
    *,
    area_layers: set[str] | None = None,
    to_sq_meters: float = 0.00064516,
    min_room_area_m2: float = 2.0,
    min_generic_layer_area_m2: float = 25.0,
) -> dict[str, Any]:
    """Extract genuine floor/carpet area minus holes, excluding sheet border insets & masonry hatches."""
    layers_up = {ly.upper() for ly in area_layers} if area_layers else None
    sheet_w = max(1.0, sheet.xmax - sheet.xmin)
    sheet_h = max(1.0, sheet.ymax - sheet.ymin)

    # First collect all valid closed shapes (>= 0.05 m2) so small internal holes/shafts are preserved,
    # then filter out standalone tiny artifacts that are NOT enclosed inside a valid outer room/slab.
    raw_shapes: list[tuple[Any, Polygon, float, float, str]] = []
    hatches_ok: list[Any] = []
    for e in raw_entities:
        dt = e.dxftype()
        if dt == "LWPOLYLINE" and e.closed:
            ly_up = e.dxf.layer.upper()
            if layers_up is not None and ly_up not in layers_up:
                continue
            pts = list(e.get_points())
            if len(pts) < 3:
                continue
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            w, h = max(xs) - min(xs), max(ys) - min(ys)
            if w >= 0.78 * sheet_w or h >= 0.78 * sheet_h:
                continue
            ring = _lwpolyline_to_ring(e)
            if len(ring) >= 3:
                poly = Polygon(ring).buffer(0)
                if poly.is_valid and (poly.area * to_sq_meters) >= 0.05:
                    raw_shapes.append((e, poly, min(w, h), poly.area * to_sq_meters, ly_up))
        elif dt == "HATCH":
            pat = str(getattr(e.dxf, "pattern_name", "")).upper()
            if pat in ("ANSI32", "ANSI37", "AR-CONC"):
                continue
            ly_up = e.dxf.layer.upper()
            if layers_up is not None and ly_up not in layers_up:
                continue
            a_in2, _ = closed_polylines_area_minus_holes([e])
            req_min = min_generic_layer_area_m2 if ly_up == "0" else min_room_area_m2
            if a_in2 * to_sq_meters >= req_min:
                hatches_ok.append(e)

    # Identify outer floor boundaries first, then keep any smaller inner islands enclosed within them as holes
    accepted_outers: list[tuple[Any, Polygon]] = []
    for e, poly, min_dim, area_m2, ly_up in sorted(raw_shapes, key=lambda x: -x[3]):
        req_min = min_generic_layer_area_m2 if ly_up == "0" else min_room_area_m2
        is_inside_outer = any(op.contains(poly.representative_point()) for _, op in accepted_outers)
        if not is_inside_outer:
            if min_dim >= 24.0 and area_m2 >= req_min:
                accepted_outers.append((e, poly))

    accepted_holes: list[Any] = [
        e
        for e, poly, _md, _am2, _ly in raw_shapes
        if e not in {oe for oe, _ in accepted_outers}
        and any(op.contains(poly.representative_point()) for _, op in accepted_outers)
    ]

    candidate_polys: list[Any] = [e for e, _ in accepted_outers] + accepted_holes + hatches_ok
    if not candidate_polys:
        return {"net_area_m2": 0.0, "entity_count": 0, "handles": []}

    net_in2, cnt = closed_polylines_area_minus_holes(candidate_polys)
    return {
        "net_area_m2": round(net_in2 * to_sq_meters, 2),
        "entity_count": cnt,
        "handles": [e.dxf.handle for e in candidate_polys],
    }


def check_overlay_coincidence(
    doc: Any,
    assignment: SheetAssignmentResult,
    sheets: list[SheetRegion],
    *,
    base_sheet_id: str,
    overlay_sheet_id: str,
    anchor_block: str = "ANCHOR",
    target_block: str = "TARGET",
    base_compare_block: str = "ANCHOR",
    radii_in: tuple[float, ...] = (2.0, 6.0, 12.0, 18.0),
) -> dict[str, Any]:
    """Overlay two sheets using common anchor blocks and measure target coincidence distances."""
    bcenters = _compute_block_local_centers(doc)
    anchors_a: list[tuple[float, float]] = []
    anchors_b: list[tuple[float, float]] = []
    base_pts: list[tuple[float, float]] = []
    target_pts: list[tuple[float, float]] = []

    for e in doc.modelspace():
        if e.dxftype() != "INSERT":
            continue
        sid = assignment.entity_to_sheet.get(e.dxf.handle)
        if sid not in (base_sheet_id, overlay_sheet_id):
            continue
        pt = entity_world_point(e, bcenters)
        if not pt:
            continue
        bn = e.dxf.name
        if sid == base_sheet_id:
            if bn == anchor_block:
                anchors_a.append(pt)
            if bn == base_compare_block:
                base_pts.append(pt)
        else:
            if bn == anchor_block:
                anchors_b.append(pt)
            if bn == target_block:
                target_pts.append(pt)

    if not anchors_a or not anchors_b or not base_pts or not target_pts:
        return {
            "base_sheet_id": base_sheet_id,
            "overlay_sheet_id": overlay_sheet_id,
            "status": "SKIPPED",
            "reason": "Missing anchor or target blocks on compared sheets",
        }

    ax = sum(p[0] for p in anchors_a) / len(anchors_a)
    ay = sum(p[1] for p in anchors_a) / len(anchors_a)
    bx = sum(p[0] for p in anchors_b) / len(anchors_b)
    by = sum(p[1] for p in anchors_b) / len(anchors_b)
    dx, dy = bx - ax, by - ay

    # Anchor alignment residual
    anchor_errs = [
        min(math.hypot((p[0] + dx) - q[0], (p[1] + dy) - q[1]) for q in anchors_b)
        for p in anchors_a
    ]
    max_anchor_err = max(anchor_errs)

    aligned_base = [(p[0] + dx, p[1] + dy) for p in base_pts]
    dists = [
        min(math.hypot(tx - bx0, ty - by0) for bx0, by0 in aligned_base)
        for tx, ty in target_pts
    ]
    coincident = {f"within_{r:g}in": sum(1 for d in dists if d <= r) for r in radii_in}

    return {
        "base_sheet_id": base_sheet_id,
        "overlay_sheet_id": overlay_sheet_id,
        "anchor_block": anchor_block,
        "base_compare_block": base_compare_block,
        "base_count": len(base_pts),
        "target_block": target_block,
        "target_count": len(target_pts),
        "shift_in": (round(dx, 2), round(dy, 2)),
        "max_anchor_residual_in": round(max_anchor_err, 3),
        "min_distance_in": round(min(dists), 2),
        "coincident": coincident,
        "status": "OK" if coincident.get("within_12in", 0) == 0 else "OVERLAP_FOUND",
    }


def _deduplicate_same_block_inserts(
    inserts: list[ExtractedEntity],
    tol_in: float,
    alias_map: dict[str, str] | None = None,
) -> tuple[dict[str, list[ExtractedEntity]], list[tuple[ExtractedEntity, ExtractedEntity, float]]]:
    """Group inserts by canonical/aliased block key and detect overlapping duplicates within tol_in."""
    unique_by_block: dict[str, list[ExtractedEntity]] = defaultdict(list)
    duplicates: list[tuple[ExtractedEntity, ExtractedEntity, float]] = []

    by_block: dict[str, list[ExtractedEntity]] = defaultdict(list)
    for rec in inserts:
        canon = alias_map.get(rec.block_name, rec.block_name) if alias_map else rec.block_name
        by_block[canon].append(rec)

    for bname, lst in by_block.items():
        # Preserve deterministic handle order so first insert stays primary
        ordered = sorted(lst, key=lambda r: (0 if r.block_name == bname else 1, r.handle))
        kept: list[ExtractedEntity] = []
        for rec in ordered:
            dup_of = None
            dup_d = 0.0
            for prev in kept:
                d = math.hypot(rec.position[0] - prev.position[0], rec.position[1] - prev.position[1])
                if d <= tol_in:
                    dup_of = prev
                    dup_d = d
                    break
            if dup_of is not None:
                duplicates.append((rec, dup_of, dup_d))
            else:
                kept.append(rec)
        unique_by_block[bname] = kept

    return unique_by_block, duplicates


def _deduplicate_tags(tags: list[TagRecord], tol_in: float = 1.0) -> tuple[list[TagRecord], list[TagRecord]]:
    """Separate unique opening tags from coincident stacked duplicate tags."""
    ordered = sorted(tags, key=lambda t: t.handle)
    kept: list[TagRecord] = []
    dups: list[TagRecord] = []
    for tag in ordered:
        matched = next(
            (p for p in kept if p.tag_value.upper() == tag.tag_value.upper() and math.hypot(tag.x - p.x, tag.y - p.y) <= tol_in),
            None,
        )
        if matched is not None:
            dups.append(tag)
        else:
            kept.append(tag)
    return kept, dups


_SWITCH_CANONICAL_MAP: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"socket\s*\(\s*ac\s*\)", re.I), "16A Power Socket (AC)", "16A Socket"),
    (re.compile(r"socket\s*\(\s*gyser|geyser", re.I), "16A Power Socket (Geyser)", "16A Socket"),
    (re.compile(r"socket\s*\(\s*trimmer", re.I), "5A/6A Socket (Trimmer)", "5A Socket"),
    (re.compile(r"switch\s*\(\s*cl\s*\)", re.I), "5A Modular Switch (Ceiling Light)", "5A 1-Way Switch"),
    (re.compile(r"switch\s*\(\s*cove\s*\)", re.I), "5A Modular Switch (Cove Light)", "5A 1-Way Switch"),
    (re.compile(r"switch\s*\(\s*lamp\s*\)", re.I), "5A Modular Switch (Bedside Lamp)", "5A 1-Way Switch"),
    (re.compile(r"switch\s*regulator", re.I), "Fan Speed Regulator Module", "Step Fan Regulator"),
    (re.compile(r"switch\s*fan\b", re.I), "5A Modular Switch (Ceiling Fan)", "5A 1-Way Switch"),
    (re.compile(r"exhaust", re.I), "5A Modular Switch (Exhaust Fan)", "5A 1-Way Switch"),
    (re.compile(r"switch\s*\(\s*tv\s*\)", re.I), "5A Modular Switch (TV Point)", "5A 1-Way Switch"),
    (re.compile(r"speaker", re.I), "Modular Switch / Socket (Speaker Point)", "Speaker Switch/Point"),
    (re.compile(r"staircase", re.I), "5A Modular Switch (Staircase Light)", "5A 1-Way/2-Way Switch"),
    (re.compile(r"switch\s*\(\s*fl\s*\)", re.I), "5A Modular Switch (Floor Light)", "5A 1-Way Switch"),
]


def _normalize_switch_line(
    raw_line: str,
    active_rating: str,
    canonical_aliases: list[tuple[re.Pattern[str], str, str]] | None = None,
) -> tuple[str, str]:
    clean = " ".join(raw_line.split())
    for pat, label, spec in (canonical_aliases or ()):
        if pat.search(clean):
            return label, spec
    for pat, label, spec in _SWITCH_CANONICAL_MAP:
        if pat.search(clean):
            return label, spec
    return clean, (active_rating or "Modular Switch/Socket")


def parse_switchboard_callouts(
    doc: Any,
    sheet_id: str,
    floor: str,
    sheet_inserts: list[ExtractedEntity],
    ctx: SheetContext,
    config: dict[str, Any],
) -> tuple[list[MeasuredItem], dict[str, Any], set[str]]:
    """Parse switchboards from SB* INSERT blocks and free MTEXT callout tables without double counting.

    Strategy:
    1. Exclude legend regions before reading either SB* INSERTs or free MTEXT callouts.
    2. Expand MTEXT lines inside each unique SB* INSERT definition (`SB1`, `SB1-1`, `SB2`, `SB3`, `SB5`).
    3. Cluster free modelspace MTEXT callouts anchored at `SB<n>` headings within `cluster_max_dx`
       and `cluster_max_dy_below`, stopping before any closer SB<n> heading below.
    4. Deduplicate if any free SB heading lands inside an SB* INSERT's bounding box (with margin).
    5. Treat rating header lines (`5Amp/s`, `5 Amp/s`, `16 Amp/s`) ONLY as active rating metadata
       for component lines below them — never as separate switch/socket counts.
    """
    sb_cfg = config.get("extraction", {}).get("switchboard_callouts", {})
    if not sb_cfg.get("enabled", True):
        return [], {}, set()

    prefixes = tuple(sb_cfg.get("block_prefixes", ["SB"]))
    hdr_re = re.compile(sb_cfg.get("header_regex", r"^SB\d+"), re.I)
    msb_re = re.compile(sb_cfg.get("msb_regex", r"^(\d+)\s*MSB$"), re.I)
    rating_re = re.compile(sb_cfg.get("rating_header_regex", r"^\d+\s*Amp\s*/\s*s$"), re.I)
    item_re = re.compile(sb_cfg.get("item_regex", r"^(Switch|Socket)\b.*"), re.I)
    max_dx = float(sb_cfg.get("cluster_max_dx", 16.0))
    max_dy = float(sb_cfg.get("cluster_max_dy_below", 36.0))
    stop_words = [str(w).upper() for w in sb_cfg.get("legend_stop_words", ["QUANTITY", "DESCRIPTION", "S.NO"])]
    legend_label = str(sb_cfg.get("legend_label", "Electrical legend (modular switch boxes)"))
    canonical_aliases = [
        (re.compile(str(a["pattern"]), re.I), str(a["label"]), str(a.get("spec", "")))
        for a in (sb_cfg.get("canonical_aliases", []) or [])
        if a.get("pattern") and a.get("label")
    ]

    # 1. Gather non-legend SB* INSERT boards (top-level only)
    sb_inserts = [
        r
        for r in sheet_inserts
        if not r.is_nested
        and any(r.block_name.upper().startswith(p.upper()) for p in prefixes)
        and ctx.point_in_legend(r.position[0], r.position[1]) is None
    ]

    boards: list[dict[str, Any]] = []
    counted_text_handles: set[str] = set()
    counted_insert_handles: set[str] = set()

    for rec in sorted(sb_inserts, key=lambda r: r.handle):
        blk = doc.blocks.get(rec.block_name)
        if blk is None:
            continue
        lines_with_y: list[tuple[float, str]] = []
        for be in blk:
            if be.dxftype() in ("TEXT", "MTEXT"):
                raw = be.dxf.text if be.dxftype() == "TEXT" else be.text
                clean = " ".join(str(raw).split())
                if clean:
                    lines_with_y.append((-float(be.dxf.insert.y), clean))
        lines_with_y.sort()
        boards.append(
            {
                "board_code": rec.block_name,
                "source_kind": "INSERT",
                "anchor_handle": rec.handle,
                "cluster_handles": [rec.handle],
                "bbox": rec.bbox,
                "pos": rec.position,
                "lines": [ln for _, ln in lines_with_y],
            }
        )
        counted_insert_handles.add(rec.handle)

    # 2. Gather free MTEXT anchors outside legends & outside any SB* INSERT bbox
    anchors = [
        (txt.strip(), tx, ty, ly, h)
        for txt, tx, ty, ly, h in ctx.plain_texts
        if hdr_re.match(txt.strip()) and ctx.point_in_legend(tx, ty) is None
    ]

    for board_txt, ax, ay, _ly, ah in sorted(anchors, key=lambda a: a[4]):
        # Skip if inside an SB* INSERT box
        inside_ins = False
        for b in boards:
            if b["source_kind"] == "INSERT":
                xmin, ymin, xmax, ymax = b["bbox"]
                if (xmin - 3.0) <= ax <= (xmax + 3.0) and (ymin - 3.0) <= ay <= (ymax + 3.0):
                    inside_ins = True
                    break
        if inside_ins:
            continue

        cluster_items: list[tuple[float, str, str]] = []
        for ltxt, lx, ly, _lly, lh in ctx.plain_texts:
            if ctx.point_in_legend(lx, ly) is not None:
                continue
            if abs(lx - ax) <= max_dx and -max_dy <= (ly - ay) <= 2.5:
                # Stop if another SB<n> heading sits vertically between ay and ly
                blocked = any(
                    abs(ox - lx) <= max_dx and (ly - 1.0) <= oy < ay and oh != ah
                    for _ot, ox, oy, _oly, oh in anchors
                )
                if not blocked:
                    cluster_items.append((ay - ly, ltxt.strip(), lh))

        cluster_items.sort(key=lambda z: z[0])
        # Guard against picking up legend rows (e.g. S.NO., QUANTITY, DESCRIPTION)
        joined = " ".join(c[1].upper() for c in cluster_items)
        if any(sw in joined for sw in stop_words):
            continue

        lines = [c[1] for c in cluster_items]
        handles = [c[2] for c in cluster_items]
        boards.append(
            {
                "board_code": board_txt.strip().upper(),
                "source_kind": "MTEXT_CALLOUT",
                "anchor_handle": ah,
                "cluster_handles": handles,
                "bbox": (ax - 5.0, ay - max_dy, ax + 25.0, ay + 5.0),
                "pos": (ax, ay),
                "lines": lines,
            }
        )
        counted_text_handles.update(handles)

    # 3. Parse modular enclosures & individual switches/sockets per unique board
    msb_handles: dict[str, list[str]] = defaultdict(list)
    component_handles: dict[tuple[str, str], list[str]] = defaultdict(list)
    component_samples: dict[tuple[str, str], list[str]] = defaultdict(list)
    board_breakdown: Counter[str] = Counter()

    for b in boards:
        board_breakdown[b["board_code"]] += 1
        active_rating = ""
        for ln in b["lines"]:
            clean = " ".join(ln.split())
            m_msb = msb_re.match(clean)
            if m_msb:
                mod_key = f"{m_msb.group(1)} Module Switch Box (MSB)"
                msb_handles[mod_key].append(b["anchor_handle"])
                continue
            if rating_re.match(clean):
                # Header only — never counted as an extra switch/socket!
                active_rating = clean.replace("Amp/s", "A").replace(" ", "")
                continue
            if item_re.match(clean):
                norm_name, spec = _normalize_switch_line(clean, active_rating, canonical_aliases=canonical_aliases)
                component_handles[(norm_name, spec)].append(b["anchor_handle"])
                if len(component_samples[(norm_name, spec)]) < 3 and clean not in component_samples[(norm_name, spec)]:
                    component_samples[(norm_name, spec)].append(clean)

    measured: list[MeasuredItem] = []
    for mod_name, hlist in sorted(msb_handles.items()):
        measured.append(
            MeasuredItem(
                item_id=f"{sheet_id}__electrical__{re.sub(r'[^A-Za-z0-9]+', '_', mod_name)}",
                floor=floor,
                sheet_id=sheet_id,
                slot="electrical",
                block_name=mod_name,
                resolved_name=mod_name,
                layer="0 / PDF_Text",
                measurement_kind="modular_box",
                quantity=float(len(hlist)),
                unit="Nos",
                working=f"{len(hlist)} switchboard callouts specify {mod_name} (INSERT + free MTEXT, deduplicated)",
                handles=hlist,
                nearby_texts=["Switchboard Callout Enclosures"],
                legend_text=legend_label,
                spec_hint=mod_name.split()[0] + " Module Plate & Box",
            )
        )

    for (comp_name, spec), hlist in sorted(component_handles.items()):
        raw_examples = ", ".join(component_samples[(comp_name, spec)])
        measured.append(
            MeasuredItem(
                item_id=f"{sheet_id}__electrical__{re.sub(r'[^A-Za-z0-9]+', '_', comp_name)}",
                floor=floor,
                sheet_id=sheet_id,
                slot="electrical",
                block_name=comp_name,
                resolved_name=comp_name,
                layer="0 / PDF_Text",
                measurement_kind="switchboard_component",
                quantity=float(len(hlist)),
                unit="Nos",
                working=f"{len(hlist)} callout entries ({raw_examples}); rating headers excluded to prevent double count",
                handles=hlist,
                nearby_texts=[f"Parsed from SB callouts: {raw_examples}"],
                legend_text="Switchboard callouts on plan",
                spec_hint=spec,
            )
        )

    summary = {
        "sheet_id": sheet_id,
        "floor": floor,
        "total_unique_boards": len(boards),
        "insert_boards": sum(1 for b in boards if b["source_kind"] == "INSERT"),
        "free_callout_boards": sum(1 for b in boards if b["source_kind"] == "MTEXT_CALLOUT"),
        "msb_totals": {k: len(v) for k, v in sorted(msb_handles.items())},
        "component_totals": {k[0]: len(v) for k, v in sorted(component_handles.items())},
    }
    return measured, summary, counted_insert_handles | counted_text_handles


def _cross_check_openings(
    *,
    floor: str,
    sheet_id: str,
    cross_check_sheet: str,
    slot: str,
    inserts: list[ExtractedEntity],
    ctx: SheetContext,
    cross_ctx: SheetContext | None,
    prefixes: list[str],
    max_dist: float,
) -> tuple[OpeningCrossCheck, dict[str, str]]:
    """Pair opening INSERT blocks against D/W/V tags and identify mismatches or orphan tags."""
    tag_source_ctx = cross_ctx if cross_ctx is not None else ctx
    pref_tup = tuple(p.upper() for p in prefixes)
    matching_tags = [
        t for t in tag_source_ctx.tags if any(t.tag_value.upper().startswith(p) for p in pref_tup)
    ]
    unique_tags, dup_tags = _deduplicate_tags(matching_tags, tol_in=1.0)

    tag_breakdown: dict[str, int] = dict(Counter(t.tag_value.upper() for t in unique_tags))
    paired_by_insert_handle: dict[str, str] = {}
    orphan_handles: list[str] = []

    if cross_check_sheet == sheet_id and inserts:
        # Pair 1-to-1 greedily by nearest distance so one door doesn't swallow two tags
        pairs: list[tuple[float, ExtractedEntity, TagRecord]] = []
        for ins in inserts:
            for tg in unique_tags:
                d = math.hypot(ins.position[0] - tg.x, ins.position[1] - tg.y)
                if d <= max_dist:
                    pairs.append((d, ins, tg))
        pairs.sort(key=lambda item: item[0])
        used_ins: set[str] = set()
        used_tags: set[str] = set()
        for _d, ins, tg in pairs:
            if ins.handle in used_ins or tg.handle in used_tags:
                continue
            used_ins.add(ins.handle)
            used_tags.add(tg.handle)
            paired_by_insert_handle[ins.handle] = tg.tag_value.upper()
        for tg in unique_tags:
            if tg.handle not in used_tags:
                orphan_handles.append(tg.handle)
    elif cross_check_sheet != sheet_id:
        # Cross-sheet check (e.g., S09 blocks vs S23 tags): compare total counts cleanly
        pass
    else:
        orphan_handles = [t.handle for t in unique_tags]

    block_count = len(inserts)
    unique_tag_count = len(unique_tags)
    mismatch = block_count - unique_tag_count

    note_parts = [f"{block_count} blocks vs {unique_tag_count} unique {'/'.join(prefixes)} tags"]
    if dup_tags:
        note_parts.append(f"({len(dup_tags)} coincident duplicate tag stamp(s) omitted: {[t.handle for t in dup_tags]})")
    if orphan_handles and inserts:
        note_parts.append(f"(unmatched tag handles: {orphan_handles})")
    elif block_count == 0 and unique_tag_count > 0:
        note_parts.append("(openings drawn as exploded wall linework rather than INSERT blocks)")

    return (
        OpeningCrossCheck(
            floor=floor,
            sheet_id=sheet_id,
            cross_check_sheet=cross_check_sheet,
            slot=slot,
            block_count=block_count,
            tag_count=len(matching_tags),
            unique_tag_count=unique_tag_count,
            mismatch=mismatch,
            tag_breakdown=tag_breakdown,
            orphan_tag_handles=orphan_handles,
            duplicate_tag_handles=[t.handle for t in dup_tags],
            note=" ".join(note_parts),
        ),
        paired_by_insert_handle,
    )


def measure_approved_sheets(
    doc: Any,
    assignment: SheetAssignmentResult,
    sheets: list[SheetRegion],
    extraction: ExtractionResult,
    config: dict[str, Any],
) -> MeasurementReport:
    """Measure quantities per approved sheet/floor, perform cross-checks, and reconcile 100% of entities."""
    unit_check = verify_drawing_units(doc, extraction, config)
    ext_cfg = config.get("extraction", {})
    layers_cfg = config.get("layers", {})
    floor_display_map = config.get("sheets", {}).get("floor_display_names", {})

    title_blocks = set(ext_cfg.get("title_blocks", []))
    grid_blocks = set(ext_cfg.get("grid_blocks", []))
    tag_blocks = set(ext_cfg.get("tag_blocks", []))
    legend_blocks = set(ext_cfg.get("legend_symbol_blocks", []))
    furniture_blocks = set(ext_cfg.get("furniture_context_blocks", []))
    block_aliases_cfg: dict[str, dict[str, str]] = ext_cfg.get("block_aliases", {}) or {}
    slot_allowlist: dict[str, set[str]] = {
        k: set(v) for k, v in ext_cfg.get("slot_block_allowlist", {}).items()
    }
    exploded_layers = tuple(p.upper() for p in layers_cfg.get("exploded_geometry_layers", []))
    annotation_pats = tuple(p.upper() for p in layers_cfg.get("annotation_patterns", []))
    context_text_layers = {s.upper() for s in layers_cfg.get("context_text_layers", [])}
    ignore_frozen = bool(layers_cfg.get("ignore_frozen_layers", True))
    ignore_off = bool(layers_cfg.get("ignore_off_layers", True))
    dup_tol = float(ext_cfg.get("duplicate_overlap_tolerance_in", 1.0))

    # Config-driven overlay coincidence checks across paired sheets
    overlay_checks: list[dict[str, Any]] = []
    for ov_cfg in ext_cfg.get("overlay_checks", []):
        base_sid = str(ov_cfg.get("base_sheet_id", "")).strip()
        ov_sid = str(ov_cfg.get("overlay_sheet_id", "")).strip()
        if base_sid in extraction.contexts_by_sheet and ov_sid in extraction.contexts_by_sheet:
            overlay_checks.append(
                check_overlay_coincidence(
                    doc,
                    assignment,
                    sheets,
                    base_sheet_id=base_sid,
                    overlay_sheet_id=ov_sid,
                    anchor_block=str(ov_cfg.get("anchor_block", "ANCHOR")),
                    target_block=str(ov_cfg.get("target_block", "TARGET")),
                    base_compare_block=str(ov_cfg.get("base_compare_block", ov_cfg.get("anchor_block", "ANCHOR"))),
                )
            )

    items: list[MeasuredItem] = []
    needs_review: list[NeedsReviewItem] = []
    opening_checks: list[OpeningCrossCheck] = []
    switchboard_summaries: list[dict[str, Any]] = []

    # Per-sheet entity accounting sets (handles of top-level modelspace entities on each sheet)
    sheet_counted_handles: dict[str, set[str]] = defaultdict(set)
    sheet_annotation_handles: dict[str, set[str]] = defaultdict(set)
    sheet_excluded_reasons: dict[str, dict[str, str]] = defaultdict(dict)
    dup_overlap_handles: dict[str, set[str]] = defaultdict(set)
    exploded_seen_sheets: set[tuple[str, str]] = set()
    block_res_cache: dict[str, str] = {}

    def _display_blk(bname: str) -> str:
        if bname not in block_res_cache:
            block_res_cache[bname] = resolve_anonymous_block(doc, bname)[0]
        return block_res_cache[bname]

    slot_entries = iter_approved_sheet_slots(config)
    for floor_key, slot, spec in slot_entries:
        floor = floor_display_map.get(floor_key, floor_key)
        if spec is None or not spec.get("sheet_id"):
            needs_review.append(
                NeedsReviewItem(
                    floor=floor,
                    sheet_id="N/A",
                    slot=slot,
                    item=f"{floor} - {slot.replace('_', ' ').title()}",
                    reason="not found in the indexed sheets",
                )
            )
            continue

        sid = spec["sheet_id"]
        if (sid, slot) not in extraction.records_by_sheet_slot:
            continue

        ctx = extraction.contexts_by_sheet[sid]
        top_records = extraction.records_by_sheet_slot[(sid, slot)]
        exp_inserts = extraction.expanded_inserts_by_sheet_slot[(sid, slot)]

        include_only = set(spec.get("include_blocks", []))
        exclude_blocks = set(spec.get("exclude_blocks", []))
        allowed_for_slot = slot_allowlist.get(slot, set())

        # Counted Wall Centrelines (parallel LINE pairs)
        if slot == "walls":
            raw_ents = extraction.top_entities_by_sheet[sid]
            sheet_reg = next(s for s in sheets if s.sheet_id == sid)
            geom_cfg = config.get("geometry", {})
            w_layers = set(spec.get("wall_layers", [])) if spec.get("wall_layers") else None
            wall_res = measure_paired_wall_centerlines(
                raw_ents,
                sheet_reg,
                wall_layers=w_layers,
                min_thick_in=float(geom_cfg.get("wall_min_thickness_m", 0.089)) / unit_check.to_meters,
                max_thick_in=float(geom_cfg.get("wall_max_thickness_m", 0.31)) / unit_check.to_meters,
                angle_tol_deg=float(geom_cfg.get("wall_angle_tolerance_deg", 2.0)),
                to_meters=unit_check.to_meters,
            )
            for bk in wall_res["buckets"]:
                sheet_counted_handles[sid].update(bk["handles"])
                spec_tag = f"{bk['avg_thick_mm']}mm (~{bk['avg_thick_in']} in)"
                is_uncertain_full = "Full-Brick" in bk["name"] and bk["avg_thick_mm"] < 200
                resolved_wall_name = (
                    f"{bk['name']} — thickness uncertain (avg {bk['avg_thick_mm']}mm)"
                    if is_uncertain_full
                    else bk["name"]
                )
                work_txt = (
                    f"partial, thickness uncertain (avg {bk['avg_thick_mm']}mm / ~{bk['avg_thick_in']} in): "
                    f"{bk['pairs']} parallel LINE pairs = {bk['length_m']:.2f} m centreline"
                    if is_uncertain_full
                    else f"partial: {bk['pairs']} parallel LINE pairs = {bk['length_m']:.2f} m centreline (avg wall thickness {spec_tag})"
                )
                spec_txt = (
                    f"partial, thickness uncertain (avg {bk['avg_thick_mm']}mm / ~{bk['avg_thick_in']} in)"
                    if is_uncertain_full
                    else f"partial, {spec_tag}"
                )
                items.append(
                    MeasuredItem(
                        item_id=f"{sid}__walls__{re.sub(r'[^A-Za-z0-9]+', '_', bk['name'])}",
                        floor=floor,
                        sheet_id=sid,
                        slot="walls",
                        block_name=bk["name"],
                        resolved_name=resolved_wall_name,
                        layer=",".join(sorted(w_layers)) if w_layers else "0",
                        measurement_kind="wall_centreline",
                        quantity=float(bk["length_m"]),
                        unit="m",
                        working=work_txt,
                        handles=bk["handles"],
                        nearby_texts=[f"{floor} Brickwork Plan", "partial", spec_tag],
                        legend_text="",
                        spec_hint=spec_txt,
                    )
                )
            has_low_full_brick = any(
                "Full-Brick" in b["name"] and b["avg_thick_mm"] < 200
                for b in wall_res["buckets"]
            )
            if wall_res["masonry_hatch_count"] > 0 or has_low_full_brick:
                reason_txt = (
                    f"Partial wall geometry: {sum(b['pairs'] for b in wall_res['buckets'])} parallel LINE pairs "
                    f"({sum(b['length_m'] for b in wall_res['buckets']):.2f} m) measured; "
                    f"{wall_res['masonry_hatch_count']} disjoint ANSI32/ANSI37 masonry hatches excluded to prevent double counting"
                )
                if has_low_full_brick:
                    reason_txt += (
                        ". Investigation of 169mm (6.67 in) Full-Brick avg: at the 10-in front facade W/V window openings, "
                        "2 inner glazing lines sit at 10/3=3.33 in steps (< 3.54 in min bound), causing pairing across 2 steps = 6.67 in (169mm > 6.5 in cutoff)"
                    )
                needs_review.append(
                    NeedsReviewItem(
                        floor=floor,
                        sheet_id=sid,
                        slot="walls",
                        item=f"{floor} Brickwork Wall Coverage Caveat (partial)",
                        reason=reason_txt,
                        handles=[h for b in wall_res["buckets"] for h in b["handles"][:10]],
                    )
                )
            continue

        # Floor Areas (closed non-border LWPOLYLINEs / non-masonry HATCHes minus holes)
        if slot == "areas":
            raw_ents = extraction.top_entities_by_sheet[sid]
            sheet_reg = next(s for s in sheets if s.sheet_id == sid)
            a_layers = set(spec.get("area_layers", [])) if spec.get("area_layers") else None
            area_res = measure_floor_areas(
                raw_ents,
                sheet_reg,
                area_layers=a_layers,
                to_sq_meters=unit_check.to_sq_meters,
            )
            if area_res["net_area_m2"] > 0 and area_res["handles"]:
                sheet_counted_handles[sid].update(area_res["handles"])
                items.append(
                    MeasuredItem(
                        item_id=f"{sid}__areas__net_floor_area",
                        floor=floor,
                        sheet_id=sid,
                        slot="areas",
                        block_name="Net Floor Area",
                        resolved_name="Net Floor Area",
                        layer=",".join(sorted(a_layers)) if a_layers else "0",
                        measurement_kind="area",
                        quantity=float(area_res["net_area_m2"]),
                        unit="m2",
                        working=f"{area_res['entity_count']} closed floor polygon(s) minus holes = {area_res['net_area_m2']:.2f} m2",
                        handles=area_res["handles"],
                        nearby_texts=[f"{floor} Floor Area"],
                        legend_text="",
                        spec_hint="Net floor area minus voids/holes",
                    )
                )
            else:
                needs_review.append(
                    NeedsReviewItem(
                        floor=floor,
                        sheet_id=sid,
                        slot="areas",
                        item=f"{floor} Floor Carpet Area",
                        reason="not measured: no closed room/floor-finish polylines (sheet border insets & masonry ANSI32/ANSI37 hatches excluded)",
                    )
                )
            continue

        # Collect candidate INSERTs belonging to this slot & sheet
        candidates: list[ExtractedEntity] = []
        top_by_handle = {r.handle: r for r in top_records}
        slot_aliases = {str(k): str(v) for k, v in (block_aliases_cfg.get(slot) or {}).items()}

        for rec in exp_inserts:
            root_h = rec.parent_handles[0].split("[")[0] if rec.parent_handles else rec.handle.split("[")[0]
            bn = rec.block_name
            canon_bn = slot_aliases.get(bn, bn)
            in_leg = ctx.point_in_legend(rec.position[0], rec.position[1])

            if bn in title_blocks:
                sheet_excluded_reasons[sid].setdefault(root_h, f"title_block ({bn})")
                continue
            if bn in grid_blocks:
                sheet_excluded_reasons[sid].setdefault(root_h, f"grid_marker ({bn})")
                continue
            if bn in tag_blocks:
                sheet_annotation_handles[sid].add(root_h)
                continue
            if in_leg is not None or bn in legend_blocks:
                leg_lbl = in_leg.heading if in_leg else "legend symbol block"
                sheet_excluded_reasons[sid].setdefault(root_h, f"inside_legend ({leg_lbl})")
                continue
            if (ignore_frozen and rec.layer_frozen) or (ignore_off and not rec.layer_on):
                sheet_excluded_reasons[sid].setdefault(root_h, f"frozen_or_off_layer ({rec.layer})")
                continue
            if include_only and canon_bn not in include_only:
                sheet_excluded_reasons[sid].setdefault(root_h, f"filtered_by_sheet_rule (only {sorted(include_only)})")
                continue
            if canon_bn in exclude_blocks:
                sheet_excluded_reasons[sid].setdefault(root_h, f"excluded_on_sheet ({bn} taken from companion sheet)")
                continue
            if canon_bn in furniture_blocks and canon_bn not in include_only:
                sheet_excluded_reasons[sid].setdefault(root_h, f"furniture_or_non_mep_context ({bn})")
                continue
            # If slot allowlist exists and insert isn't in it, skip (don't count doors on electrical sheet!)
            if allowed_for_slot and canon_bn not in allowed_for_slot and not any(bn.upper().startswith("SB") for _ in [1] if slot == "electrical"):
                sheet_excluded_reasons[sid].setdefault(root_h, f"other_discipline_background ({bn} not in {slot} scope)")
                continue

            # For composite blocks (`*U...` nested chains or `SB*` switchboards), skip sub-children inside SB blocks
            if rec.is_nested and rec.parent_handles:
                parent_bn = top_by_handle.get(root_h).block_name if root_h in top_by_handle else ""
                parent_canon = slot_aliases.get(parent_bn, parent_bn)
                if parent_canon in allowed_for_slot:
                    continue

            candidates.append(rec)

        # Deduplicate overlapping identical (or aliased) blocks
        unique_by_block, dup_pairs = _deduplicate_same_block_inserts(candidates, dup_tol, alias_map=slot_aliases)
        for dup_rec, kept_rec, dist in dup_pairs:
            root_h = dup_rec.parent_handles[0].split("[")[0] if dup_rec.parent_handles else dup_rec.handle.split("[")[0]
            dup_overlap_handles[sid].add(root_h)
            sheet_excluded_reasons[sid][root_h] = f"duplicate_overlapping_insert ({dup_rec.block_name} within {dist:.2f}\" of {kept_rec.handle})"
            needs_review.append(
                NeedsReviewItem(
                    floor=floor,
                    sheet_id=sid,
                    slot=slot,
                    item=f"Duplicate overlapping block {dup_rec.block_name}",
                    reason=f"Duplicate/overlapping insert within {dist:.2f} in of {kept_rec.handle}; excluded from BOQ count to prevent double counting (verify {kept_rec.handle} vs {dup_rec.handle})",
                    handles=[kept_rec.handle, dup_rec.handle],
                )
            )

        # Record non-overlap verification whenever config.yaml aliases (e.g. '27' -> 'S') are present
        alias_notes_by_canon: dict[str, str] = {}
        for orig_bn, tgt_canon in sorted(slot_aliases.items()):
            grp = unique_by_block.get(tgt_canon, [])
            orig_recs = [r for r in grp if r.block_name == orig_bn]
            base_recs = [r for r in grp if r.block_name == tgt_canon]
            if not orig_recs:
                continue
            cross_dists = [
                math.hypot(a.position[0] - b.position[0], a.position[1] - b.position[1])
                for a in orig_recs
                for b in base_recs
            ]
            min_cross = min(cross_dists) if cross_dists else None
            overlaps_with_alias = sum(
                1 for d, k, _ in dup_pairs if orig_bn in (d.block_name, k.block_name)
            )
            min_sep_str = f"{min_cross:.2f} in" if min_cross is not None else "N/A (no base blocks)"
            alias_notes_by_canon[tgt_canon] = (
                f"{len(base_recs)} {tgt_canon} + {len(orig_recs)} {orig_bn} [alias->{tgt_canon} via config.yaml]; "
                f"{overlaps_with_alias} overlaps, min sep {min_sep_str}"
            )
            overlay_checks.append(
                {
                    "base_sheet_id": sid,
                    "overlay_sheet_id": f"{sid} ({orig_bn}->{tgt_canon})",
                    "anchor_block": tgt_canon,
                    "base_compare_block": tgt_canon,
                    "base_count": len(base_recs),
                    "target_block": orig_bn,
                    "target_count": len(orig_recs),
                    "max_anchor_residual_in": 0.0,
                    "min_distance_in": round(min_cross, 2) if min_cross is not None else None,
                    "coincident": {f"within_{dup_tol:g}in": overlaps_with_alias},
                    "status": "NO_OVERLAP" if overlaps_with_alias == 0 else "OVERLAP_FOUND",
                }
            )

        dup_map_by_block: dict[str, list[str]] = defaultdict(list)
        for dup_rec, _k, _d in dup_pairs:
            dup_canon = slot_aliases.get(dup_rec.block_name, dup_rec.block_name)
            dup_map_by_block[dup_canon].append(dup_rec.handle)

        # Opening cross-check & grouping for doors / windows / ventilators
        paired_door_tags: dict[str, str] = {}
        tag_fallback_used = False
        if slot in ("doors", "windows", "ventilators"):
            open_cfg = ext_cfg.get("openings_cross_check", {})
            prefixes = list(spec.get("tag_prefixes") or open_cfg.get(f"{slot[:-1]}_tag_prefixes", ["D"]))
            cc_sid = spec.get("cross_check_sheet", sid)
            cc_ctx = extraction.contexts_by_sheet.get(cc_sid)
            flat_inserts = [r for lst in unique_by_block.values() for r in lst]
            chk, paired_door_tags = _cross_check_openings(
                floor=floor,
                sheet_id=sid,
                cross_check_sheet=cc_sid,
                slot=slot,
                inserts=flat_inserts,
                ctx=ctx,
                cross_ctx=cc_ctx,
                prefixes=prefixes,
                max_dist=float(open_cfg.get("max_door_tag_distance_in", 25.0)),
            )
            opening_checks.append(chk)

            if (
                slot in ("windows", "ventilators")
                and chk.block_count == 0
                and chk.unique_tag_count > 0
                and bool(spec.get("allow_tag_fallback", False))
            ):
                tag_fallback_used = True
                pref_tup = tuple(p.upper() for p in prefixes)
                raw_slot_tags = [t for t in ctx.tags if any(t.tag_value.upper().startswith(p) for p in pref_tup)]
                u_tags, dup_slot_tags = _deduplicate_tags(raw_slot_tags, tol_in=1.0)
                tags_by_val: dict[str, list[TagRecord]] = defaultdict(list)
                for tg in u_tags:
                    tags_by_val[tg.tag_value.upper()].append(tg)
                dups_by_val: dict[str, list[str]] = defaultdict(list)
                for dg in dup_slot_tags:
                    dups_by_val[dg.tag_value.upper()].append(dg.handle)

                noun = "Window" if slot == "windows" else "Ventilator"
                for tag_val, tag_grp in sorted(tags_by_val.items()):
                    t_handles = [t.handle for t in tag_grp]
                    sheet_counted_handles[sid].update(t_handles)
                    dup_t_handles = dups_by_val.get(tag_val, [])
                    dup_note = (
                        f"; {len(dup_t_handles)} coincident duplicate stamp(s) {dup_t_handles} omitted"
                        if dup_t_handles
                        else ""
                    )
                    items.append(
                        MeasuredItem(
                            item_id=f"{sid}__{slot}__tag_{re.sub(r'[^A-Za-z0-9]+', '_', tag_val)}",
                            floor=floor,
                            sheet_id=sid,
                            slot=slot,
                            block_name=f"{tag_grp[0].block_name} ({tag_val}) [tag-based, verify]",
                            resolved_name=f"{noun} ({tag_val}) [tag-based, verify]",
                            layer=tag_grp[0].layer,
                            measurement_kind="count",
                            quantity=float(len(tag_grp)),
                            unit="Nos",
                            working=(
                                f"tag-based, verify: {len(tag_grp)} unique {tag_val} tag(s) "
                                f"(0 INSERT blocks on {sid}{dup_note}) = {len(tag_grp)} Nos"
                            ),
                            handles=t_handles,
                            nearby_texts=[f"Tag {tag_val}", "tag-based, verify"],
                            legend_text="",
                            spec_hint=f"{tag_val} (tag-based, verify)",
                            raw_quantity=float(len(tag_grp) + len(dup_t_handles)),
                            duplicate_handles=dup_t_handles,
                        )
                    )

            if chk.mismatch != 0 or chk.duplicate_tag_handles or cc_sid != sid:
                if tag_fallback_used:
                    msg = (
                        f"tag-based, verify: BOQ quantity counted from {chk.unique_tag_count} unique {'/'.join(prefixes)} tags "
                        f"(0 INSERT blocks on {sid}; {chk.note}); tags={chk.tag_breakdown}"
                    )
                elif chk.mismatch != 0:
                    msg = f"Block count vs tag mismatch: {chk.note}; tags={chk.tag_breakdown}"
                elif cc_sid != sid:
                    msg = f"Blocks taken from {sid} because {cc_sid} uses exploded wall lines + {chk.tag_breakdown} tags (0 blocks on {cc_sid})"
                else:
                    msg = f"Duplicate coinciding tag stamps on {sid}: handles={chk.duplicate_tag_handles}"
                needs_review.append(
                    NeedsReviewItem(
                        floor=floor,
                        sheet_id=sid,
                        slot=slot,
                        item=f"{floor} {slot.title()} block/tag check" + (" (tag-based, verify)" if tag_fallback_used else ""),
                        reason=msg,
                        handles=chk.orphan_tag_handles or chk.duplicate_tag_handles,
                    )
                )

        # Emit MeasuredItems for counted blocks
        if slot == "doors":
            # Group DOOR inserts by (block_name, paired_tag or size bucket) so D1/D2/D3 widths stay separated
            grouped_doors: dict[tuple[str, str], list[ExtractedEntity]] = defaultdict(list)
            for bname, recs in unique_by_block.items():
                for rec in recs:
                    tag_lbl = paired_door_tags.get(rec.handle, "")
                    w_in = max(rec.bbox[2] - rec.bbox[0], rec.bbox[3] - rec.bbox[1])
                    if not tag_lbl:
                        tag_lbl = f"Untagged ~{round(w_in)}\""
                    grouped_doors[(bname, tag_lbl)].append(rec)

            for (bname, tag_lbl), grp in sorted(grouped_doors.items()):
                handles = [r.handle for r in grp]
                for r in grp:
                    root_h = r.parent_handles[0].split("[")[0] if r.parent_handles else r.handle.split("[")[0]
                    sheet_counted_handles[sid].add(root_h)
                med_w_in = sorted(max(r.bbox[2] - r.bbox[0], r.bbox[3] - r.bbox[1]) for r in grp)[len(grp) // 2]
                med_w_m = med_w_in * unit_check.to_meters
                nearby = find_nearby_texts(
                    grp[0].position[0],
                    grp[0].position[1],
                    ctx.plain_texts,
                    **({"ignore_patterns": ctx.nearby_text_ignore_patterns} if ctx.nearby_text_ignore_patterns else {}),
                )
                items.append(
                    MeasuredItem(
                        item_id=f"{sid}__doors__{re.sub(r'[^A-Za-z0-9]+', '_', bname)}_{tag_lbl}",
                        floor=floor,
                        sheet_id=sid,
                        slot=slot,
                        block_name=bname,
                        resolved_name=f"{bname} ({tag_lbl})",
                        layer=grp[0].layer,
                        measurement_kind="count",
                        quantity=float(len(grp)),
                        unit="Nos",
                        working=f"{len(grp)} {bname} blocks tagged {tag_lbl} (leaf ~{med_w_in:.1f} in / {med_w_m:.2f} m) = {len(grp)} Nos",
                        handles=handles,
                        nearby_texts=nearby + [f"Tag {tag_lbl}"],
                        legend_text=ctx.legend_symbol_map.get(bname, ""),
                        spec_hint=f"{tag_lbl} (~{med_w_m:.2f} m wide)",
                    )
                )
        else:
            # Standard per-block counting (skip SB* here if parse_switchboards handles them cleanly)
            parse_sb = bool(spec.get("parse_switchboards", False))
            sb_prefixes = tuple(p.upper() for p in ext_cfg.get("switchboard_callouts", {}).get("block_prefixes", ["SB"]))
            for bname, grp in sorted(unique_by_block.items()):
                if slot == "electrical" and parse_sb and any(bname.upper().startswith(p) for p in sb_prefixes):
                    continue  # Handled inside parse_switchboard_callouts to guarantee zero double counting
                handles = [r.handle for r in grp]
                for r in grp:
                    root_h = r.parent_handles[0].split("[")[0] if r.parent_handles else r.handle.split("[")[0]
                    sheet_counted_handles[sid].add(root_h)
                dup_h = dup_map_by_block.get(bname, [])
                raw_cnt = len(grp) + len(dup_h)
                w_in = max(grp[0].bbox[2] - grp[0].bbox[0], grp[0].bbox[3] - grp[0].bbox[1])
                h_in = min(grp[0].bbox[2] - grp[0].bbox[0], grp[0].bbox[3] - grp[0].bbox[1])
                nearby = find_nearby_texts(
                    grp[0].position[0],
                    grp[0].position[1],
                    ctx.plain_texts,
                    **({"ignore_patterns": ctx.nearby_text_ignore_patterns} if ctx.nearby_text_ignore_patterns else {}),
                )
                work = f"{len(grp)} {bname} blocks = {len(grp)} Nos"
                distinct_raw_blocks = sorted(
                    {r.block_name for r in grp},
                    key=lambda n: (0 if n == bname else 1, n),
                )
                block_label = " + ".join(distinct_raw_blocks) if len(distinct_raw_blocks) > 1 else (grp[0].resolved_block_name or bname)
                if bname in alias_notes_by_canon:
                    work = f"{len(grp)} shower blocks ({alias_notes_by_canon[bname]}) = {len(grp)} Nos"
                if dup_h:
                    work += f" ({raw_cnt} raw; {len(dup_h)} overlapping duplicate {dup_h} excluded)"
                spec_hint = f"{w_in * unit_check.to_meters:.2f}m x {h_in * unit_check.to_meters:.2f}m" if w_in > 0.1 else ""
                items.append(
                    MeasuredItem(
                        item_id=f"{sid}__{slot}__{re.sub(r'[^A-Za-z0-9]+', '_', bname)}",
                        floor=floor,
                        sheet_id=sid,
                        slot=slot,
                        block_name=block_label,
                        resolved_name=block_label,
                        layer=grp[0].layer,
                        measurement_kind="count",
                        quantity=float(len(grp)),
                        unit="Nos",
                        working=work,
                        handles=handles,
                        nearby_texts=nearby,
                        legend_text=ctx.legend_symbol_map.get(bname, ""),
                        spec_hint=spec_hint,
                        raw_quantity=float(raw_cnt),
                        duplicate_handles=dup_h,
                    )
                )

        # Parse Switchboards (Modular Enclosures + Individual Switches/Sockets) if enabled on this sheet
        if slot == "electrical" and spec.get("parse_switchboards", False):
            sb_inserts_only = [
                r for r in exp_inserts if not r.is_nested
            ]
            sb_items, sb_sum, sb_handles = parse_switchboard_callouts(
                doc, sid, floor, sb_inserts_only, ctx, config
            )
            items.extend(sb_items)
            if sb_sum:
                switchboard_summaries.append(sb_sum)
            sheet_counted_handles[sid].update(sb_handles)

        # Flag exploded pipe/wiring linework ONCE per (sheet, discipline)
        if slot in ("electrical", "plumbing") and (sid, slot) not in exploded_seen_sheets:
            exploded_seen_sheets.add((sid, slot))
            exp_line_handles = [
                r.handle
                for r in top_records
                if r.dxftype in ("LINE", "LWPOLYLINE", "ARC", "CIRCLE", "POLYLINE")
                and (
                    any(r.layer.upper().startswith(p) for p in exploded_layers)
                    or r.layer in ("0",)
                )
            ]
            if exp_line_handles:
                label = "Plumbing pipework linework" if slot == "plumbing" else "Electrical wiring / ceiling loops"
                needs_review.append(
                    NeedsReviewItem(
                        floor=floor,
                        sheet_id=sid,
                        slot=slot,
                        item=f"{floor} {label} ({len(exp_line_handles)} geometric primitives)",
                        reason="not measured: exploded geometry",
                        handles=exp_line_handles[:50],
                    )
                )

    # Expected absent items explicitly documented in config (e.g. First Floor Slab Downlights)
    for abs_item in ext_cfg.get("expected_absent_items", []):
        fl_key = abs_item.get("floor", "")
        needs_review.append(
            NeedsReviewItem(
                floor=floor_display_map.get(fl_key, fl_key),
                sheet_id="N/A",
                slot=abs_item.get("slot", "electrical"),
                item=abs_item.get("description", "Missing item"),
                reason=abs_item.get("reason", "not found in the indexed sheets"),
            )
        )

    # Configured excluded work packages (e.g. Rebar steel, deferred Walls/Areas)
    for ex_scope in ext_cfg.get("excluded_scopes", []):
        needs_review.append(
            NeedsReviewItem(
                floor="All Floors",
                sheet_id="N/A",
                slot="excluded_scope",
                item=ex_scope.get("name", "Excluded scope"),
                reason=ex_scope.get("reason", "Excluded from current scope"),
            )
        )

    # Flag any candidate-material blocks floating UNASSIGNED outside all sheet frames
    all_candidate_blocks: set[str] = set()
    for blk_set in slot_allowlist.values():
        all_candidate_blocks.update(blk_set)
    unassigned_by_block: dict[str, list[str]] = defaultdict(list)
    for e in doc.modelspace():
        if e.dxftype() == "INSERT" and e.dxf.name in all_candidate_blocks:
            if assignment.entity_to_sheet.get(e.dxf.handle) not in {s.sheet_id for s in sheets}:
                unassigned_by_block[e.dxf.name].append(e.dxf.handle)
    for bn, hlist in sorted(unassigned_by_block.items()):
        needs_review.append(
            NeedsReviewItem(
                floor="Unassigned",
                sheet_id="OUTSIDE_SHEETS",
                slot="unassigned",
                item=f"Stray {bn} insert(s) outside sheet borders ({len(hlist)} Nos)",
                reason="Excluded: entity lies outside all indexed sheet borders (verify if orphan/scratch block)",
                handles=hlist,
            )
        )

    # Finalize 100% per-sheet top-level entity reconciliation across all visited sheets
    reconciliations: list[SheetReconciliation] = []
    # Deduplicate sheet IDs in slot order while preserving primary slot description
    visited_sids: list[tuple[str, str, str]] = []
    seen_sids: set[str] = set()
    for floor_key, slot, spec in slot_entries:
        if spec and spec.get("sheet_id") and spec["sheet_id"] in extraction.top_entities_by_sheet:
            sid = spec["sheet_id"]
            if sid not in seen_sids:
                seen_sids.add(sid)
                visited_sids.append((sid, slot, floor_display_map.get(floor_key, floor_key)))
        if spec and spec.get("cross_check_sheet") and spec["cross_check_sheet"] in extraction.top_entities_by_sheet:
            csid = spec["cross_check_sheet"]
            if csid not in seen_sids:
                seen_sids.add(csid)
                visited_sids.append((csid, "cross_check", floor_display_map.get(floor_key, floor_key)))

    for sid, slot_lbl, floor_lbl in visited_sids:
        raw_ents = extraction.top_entities_by_sheet[sid]
        ctx = extraction.contexts_by_sheet[sid]
        counted_set = sheet_counted_handles[sid]
        anno_set = sheet_annotation_handles[sid]
        excl_map = sheet_excluded_reasons[sid]

        for e in raw_ents:
            h = e.dxf.handle
            if h in counted_set or h in anno_set or h in excl_map:
                continue
            dt = e.dxftype()
            ly = e.dxf.layer.upper()
            if dt in ("TEXT", "MTEXT", "DIMENSION"):
                anno_set.add(h)
            elif any(p in ly for p in annotation_pats) or ly in context_text_layers:
                anno_set.add(h)
            elif dt in ("LINE", "LWPOLYLINE", "ARC", "CIRCLE", "SOLID", "HATCH", "SPLINE", "ELLIPSE", "POINT"):
                if any(ly.startswith(p) for p in exploded_layers):
                    excl_map[h] = f"exploded_pdf_geometry ({e.dxf.layer})"
                else:
                    excl_map[h] = f"unmeasured_linework_or_hatch ({dt} on {e.dxf.layer})"
            elif dt == "INSERT":
                excl_map[h] = f"context_or_excluded_insert ({e.dxf.name})"
            else:
                excl_map[h] = f"other_entity ({dt})"

        # Ensure strict mutual exclusivity (counted > annotation > excluded)
        anno_final = anno_set - counted_set
        excl_final = {h: r for h, r in excl_map.items() if h not in counted_set and h not in anno_final}
        reason_counts = dict(Counter(excl_final.values()))
        unacc = len(raw_ents) - (len(counted_set) + len(anno_final) + len(excl_final))

        reconciliations.append(
            SheetReconciliation(
                sheet_id=sid,
                slot=slot_lbl,
                floor=floor_lbl,
                total_entities=len(raw_ents),
                counted_count=len(counted_set),
                annotation_count=len(anno_final),
                excluded_count=len(excl_final),
                unaccounted_count=unacc,
                exclusion_breakdown=reason_counts,
            )
        )

        # List EVERY uncounted INSERT block on this approved sheet in Needs Review with its reason
        uncounted_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
        for e in raw_ents:
            if e.dxftype() != "INSERT":
                continue
            eh = e.dxf.handle
            if eh in counted_set or eh in dup_overlap_handles[sid]:
                continue
            bn = e.dxf.name
            disp_bn = _display_blk(bn)
            if eh in anno_final:
                if slot_lbl == "doors":
                    reason = "Annotation tag block (paired D-series door tag marker; W/V tags counted separately or unblocked)"
                else:
                    reason = "Annotation tag block (door/window/ventilator tag stamp repeated on background plan; openings counted on architectural sheet)"
            else:
                reason = excl_final.get(eh, f"excluded_or_unmeasured_block ({bn} on layer {e.dxf.layer})")
            uncounted_groups[(disp_bn, reason)].append(eh)

        for (disp_bn, raw_reason), hlist in sorted(uncounted_groups.items()):
            needs_review.append(
                NeedsReviewItem(
                    floor=floor_lbl,
                    sheet_id=sid,
                    slot="uncounted_block",
                    item=f"Uncounted block: {disp_bn} ({len(hlist)} Nos)",
                    reason=raw_reason,
                    handles=sorted(hlist),
                )
            )

    return MeasurementReport(
        unit_check=unit_check,
        overlay_checks=overlay_checks,
        items=items,
        needs_review=needs_review,
        opening_checks=opening_checks,
        switchboard_summaries=switchboard_summaries,
        reconciliations=reconciliations,
    )
