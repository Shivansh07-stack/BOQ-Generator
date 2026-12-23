"""Linear (bulge arcs), paired parallel wall centreline, and area-minus-hole geometry measurements."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from ezdxf.math import bulge_to_arc
from shapely.geometry import Polygon

from cad.sheets import SheetRegion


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

    Returns buckets for '~5" (115-125mm) Partition Wall' and '~9"-10" (230mm) Full-Brick Wall'.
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
