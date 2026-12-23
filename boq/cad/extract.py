"""CAD entity extractor for approved sheets.

Extracts modelspace entities with full handles, layers, world transforms,
recursive nested block expansion, MINSERT array expansion, anonymous *U
resolution, and context-based exclusion annotations.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from ezdxf.math import Matrix44, Vec3

from .context import SheetContext, collect_sheet_context, entity_plain_text
from .sheets import SheetAssignmentResult, SheetRegion, _compute_block_local_centers, entity_world_point


@dataclass
class ExtractedEntity:
    """Single top-level modelspace record OR expanded nested/MINSERT block occurrence."""

    handle: str
    dxftype: str
    layer: str
    layer_on: bool
    layer_frozen: bool
    sheet_id: str
    slot: str
    floor: str
    block_name: str = ""
    resolved_block_name: str = ""
    anonymous_children: list[str] = field(default_factory=list)
    position: tuple[float, float] = (0.0, 0.0)
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    xscale: float = 1.0
    yscale: float = 1.0
    rotation: float = 0.0
    is_mirrored: bool = False
    attributes: dict[str, str] = field(default_factory=dict)
    text_plain: str = ""
    is_nested: bool = False
    nested_depth: int = 0
    parent_handles: list[str] = field(default_factory=list)
    is_minsert: bool = False
    minsert_index: tuple[int, int] = (0, 0)
    role: str = "unclassified"
    exclusion_reason: str = ""


@dataclass
class ExtractionResult:
    """Complete extraction payload across all approved (sheet_id, slot) entries."""

    top_entities_by_sheet: dict[str, list[Any]]
    records_by_sheet_slot: dict[tuple[str, str], list[ExtractedEntity]]
    expanded_inserts_by_sheet_slot: dict[tuple[str, str], list[ExtractedEntity]]
    contexts_by_sheet: dict[str, SheetContext]
    sheet_total_entity_counts: dict[str, int]


def _is_mirrored_matrix(mat: Matrix44) -> bool:
    """Return True if a 2D affine matrix reverses XY orientation (negative determinant)."""
    o = mat.transform(Vec3(0.0, 0.0, 0.0))
    vx = mat.transform(Vec3(1.0, 0.0, 0.0)) - o
    vy = mat.transform(Vec3(0.0, 1.0, 0.0)) - o
    cross = vx.x * vy.y - vx.y * vy.x
    return cross < 0.0


def _effective_xy_scales_and_rot(mat: Matrix44) -> tuple[float, float, float]:
    """Compute world X/Y scale magnitudes and X-axis rotation angle in degrees."""
    o = mat.transform(Vec3(0.0, 0.0, 0.0))
    vx = mat.transform(Vec3(1.0, 0.0, 0.0)) - o
    vy = mat.transform(Vec3(0.0, 1.0, 0.0)) - o
    sx = math.hypot(vx.x, vx.y)
    sy = math.hypot(vy.x, vy.y)
    rot_deg = math.degrees(math.atan2(vx.y, vx.x)) % 360.0
    return sx, sy, rot_deg


def resolve_anonymous_block(doc: Any, block_name: str, _depth: int = 0) -> tuple[str, list[str]]:
    """Resolve anonymous *U / *D / *X block names to named child blocks where present."""
    if _depth > 6 or not block_name:
        return block_name, []
    is_anon = block_name.startswith("*U") or block_name.startswith("*D") or block_name.startswith("A$")
    blk = doc.blocks.get(block_name)
    if blk is None:
        return block_name, []
    named_children: list[str] = []
    for ent in blk:
        if ent.dxftype() == "INSERT":
            cname = ent.dxf.name
            res, sub = resolve_anonymous_block(doc, cname, _depth + 1)
            for item in ([res] if not res.startswith("*") else []) + sub:
                if item not in named_children:
                    named_children.append(item)
    if is_anon and named_children:
        return f"{block_name} [{'+'.join(named_children[:3])}]", named_children
    return block_name, named_children


def _block_local_bbox_points(blk: Any, depth: int = 0, doc: Any = None) -> list[tuple[float, float]]:
    """Collect representative local points of a block definition for world transform & sizing."""
    pts: list[tuple[float, float]] = []
    if blk is None or depth > 4:
        return pts
    for e in blk:
        t = e.dxftype()
        if t == "LINE":
            pts.append((float(e.dxf.start.x), float(e.dxf.start.y)))
            pts.append((float(e.dxf.end.x), float(e.dxf.end.y)))
        elif t == "LWPOLYLINE":
            for p in e.get_points():
                pts.append((float(p[0]), float(p[1])))
        elif t in ("CIRCLE", "ARC"):
            c, r = e.dxf.center, float(e.dxf.radius)
            pts.extend([(c.x - r, c.y - r), (c.x + r, c.y + r)])
        elif t == "SOLID":
            for attr in ("vtx0", "vtx1", "vtx2", "vtx3"):
                v = getattr(e.dxf, attr, None)
                if v is not None:
                    pts.append((float(v.x), float(v.y)))
        elif t == "INSERT" and doc is not None:
            child_blk = doc.blocks.get(e.dxf.name)
            cpts = _block_local_bbox_points(child_blk, depth + 1, doc)
            if cpts:
                m = e.matrix44()
                for cx, cy in cpts[:12]:
                    tp = m.transform(Vec3(cx, cy, 0.0))
                    pts.append((float(tp.x), float(tp.y)))
    return pts


def _transform_local_points_bbox(pts: list[tuple[float, float]], mat: Matrix44) -> tuple[tuple[float, float], tuple[float, float, float, float]]:
    if not pts:
        p = mat.transform(Vec3(0.0, 0.0, 0.0))
        return (float(p.x), float(p.y)), (float(p.x), float(p.y), float(p.x), float(p.y))
    wpts = [mat.transform(Vec3(x, y, 0.0)) for x, y in pts]
    xs = [float(p.x) for p in wpts]
    ys = [float(p.y) for p in wpts]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    return ((xmin + xmax) * 0.5, (ymin + ymax) * 0.5), (xmin, ymin, xmax, ymax)


def expand_insert_recursive(
    insert_entity: Any,
    doc: Any,
    layer_state: dict[str, tuple[bool, bool]],
    *,
    sheet_id: str,
    slot: str,
    floor: str,
    parent_matrix: Matrix44 | None = None,
    parent_handles: list[str] | None = None,
    depth: int = 0,
    max_depth: int = 6,
    local_points_cache: dict[str, list[tuple[float, float]]] | None = None,
    skip_descend_blocks: set[str] | None = None,
) -> list[ExtractedEntity]:
    """Recursively expand an INSERT (including nested INSERTs and MINSERT arrays).

    Uses Matrix44 stacking: `M_child_to_world = child_local_matrix @ parent_matrix`
    (since ezdxf transforms points via `mat.transform(pt)` where columns are basis vectors?
    Wait — verify explicitly: ezdxf Matrix44 uses row-vector multiplication v * M, so
    applying M1 first then M2 is `M1 @ M2`!).
    """
    if depth > max_depth or insert_entity.dxftype() != "INSERT":
        return []
    if local_points_cache is None:
        local_points_cache = {}
    if parent_handles is None:
        parent_handles = []
    if skip_descend_blocks is None:
        skip_descend_blocks = set()

    bname = insert_entity.dxf.name
    blk = doc.blocks.get(bname)
    if bname not in local_points_cache:
        local_points_cache[bname] = _block_local_bbox_points(blk, 0, doc)
    local_pts = local_points_cache[bname]

    base_mat = insert_entity.matrix44()
    world_mat = (base_mat @ parent_matrix) if parent_matrix is not None else base_mat

    rows = max(1, int(getattr(insert_entity.dxf, "row_count", 1) or 1))
    cols = max(1, int(getattr(insert_entity.dxf, "column_count", 1) or 1))
    row_sp = float(getattr(insert_entity.dxf, "row_spacing", 0.0) or 0.0)
    col_sp = float(getattr(insert_entity.dxf, "column_spacing", 0.0) or 0.0)
    is_minsert = rows > 1 or cols > 1

    # Array steps are in the INSERT's own OCS (prior to rotation/scale/extrusion in base_mat)
    # Wait: in DXF MINSERT, column/row spacing is along rotated X/Y in OCS after rotation, scaled by 1:
    # Let's translate in OCS BEFORE matrix44? Actually matrix44 transforms block local -> OCS -> WCS,
    # Wait: MINSERT shifts insert origin in OCS rotated by `rotation` (NOT scaled by block xscale!).
    rot_rad = math.radians(float(getattr(insert_entity.dxf, "rotation", 0.0) or 0.0))
    cos_r, sin_r = math.cos(rot_rad), math.sin(rot_rad)

    attribs = {a.dxf.tag: str(a.dxf.text).strip() for a in getattr(insert_entity, "attribs", [])}
    resolved_name, anon_children = resolve_anonymous_block(doc, bname)
    layer = insert_entity.dxf.layer
    layer_on, layer_frozen = layer_state.get(layer, (True, False))

    results: list[ExtractedEntity] = []
    for r in range(rows):
        for c in range(cols):
            if r == 0 and c == 0:
                occ_mat = world_mat
            else:
                dx_ocs = c * col_sp * cos_r - r * row_sp * sin_r
                dy_ocs = c * col_sp * sin_r + r * row_sp * cos_r
                # Apply translation in OCS (after base_mat except insertion? Easy exact form:
                # compose translation right after base_mat before parent_matrix)
                shift_ocs = Matrix44.translate(dx_ocs, dy_ocs, 0.0)
                occ_mat = (base_mat @ shift_ocs @ parent_matrix) if parent_matrix is not None else (base_mat @ shift_ocs)

            center_pt, bbox = _transform_local_points_bbox(local_pts, occ_mat)
            sx, sy, rot_deg = _effective_xy_scales_and_rot(occ_mat)
            mirrored = _is_mirrored_matrix(occ_mat)
            occ_handle = (
                insert_entity.dxf.handle
                if not is_minsert
                else f"{insert_entity.dxf.handle}[{r},{c}]"
            )
            rec = ExtractedEntity(
                handle=occ_handle,
                dxftype="INSERT",
                layer=layer,
                layer_on=layer_on,
                layer_frozen=layer_frozen,
                sheet_id=sheet_id,
                slot=slot,
                floor=floor,
                block_name=bname,
                resolved_block_name=resolved_name,
                anonymous_children=anon_children,
                position=center_pt,
                bbox=bbox,
                xscale=sx,
                yscale=sy,
                rotation=rot_deg,
                is_mirrored=mirrored,
                attributes=dict(attribs),
                is_nested=(depth > 0),
                nested_depth=depth,
                parent_handles=list(parent_handles),
                is_minsert=is_minsert,
                minsert_index=(r, c),
            )
            results.append(rec)

            # Descend into nested INSERTs inside blk unless this block is a title/noise wrapper
            if blk is not None and bname not in skip_descend_blocks and depth < max_depth:
                child_parents = parent_handles + [occ_handle]
                for child in blk:
                    if child.dxftype() == "INSERT":
                        results.extend(
                            expand_insert_recursive(
                                child,
                                doc,
                                layer_state,
                                sheet_id=sheet_id,
                                slot=slot,
                                floor=floor,
                                parent_matrix=occ_mat,
                                parent_handles=child_parents,
                                depth=depth + 1,
                                max_depth=max_depth,
                                local_points_cache=local_points_cache,
                                skip_descend_blocks=skip_descend_blocks,
                            )
                        )
    return results


def iter_approved_sheet_slots(config: dict[str, Any]) -> list[tuple[str, str, dict[str, Any] | None]]:
    """Flatten config['sheets']['approved_sources'] into (floor_key, slot, spec_or_None)."""
    approved = config.get("sheets", {}).get("approved_sources", {})
    entries: list[tuple[str, str, dict[str, Any] | None]] = []
    for floor_key, slots in approved.items():
        if not isinstance(slots, dict):
            continue
        for slot, val in slots.items():
            if val is None:
                entries.append((floor_key, slot, None))
            elif isinstance(val, str):
                entries.append((floor_key, slot, {"sheet_id": val}))
            elif isinstance(val, dict):
                entries.append((floor_key, slot, val))
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        entries.append((floor_key, slot, {"sheet_id": item}))
                    elif isinstance(item, dict):
                        entries.append((floor_key, slot, item))
    return entries


def extract_approved_sheets(
    doc: Any,
    assignment: SheetAssignmentResult,
    sheets: list[SheetRegion],
    config: dict[str, Any],
    *,
    sheet_titles: dict[str, str] | None = None,
) -> ExtractionResult:
    """Extract top-level modelspace entities and expanded blocks for all approved sheets."""
    by_sid = {s.sheet_id: s for s in sheets}
    bcenters = _compute_block_local_centers(doc)
    ext_cfg = config.get("extraction", {})
    title_blocks = set(ext_cfg.get("title_blocks", []))
    grid_blocks = set(ext_cfg.get("grid_blocks", []))
    skip_descend = title_blocks | grid_blocks

    # Cache layer state (on / frozen)
    layer_state: dict[str, tuple[bool, bool]] = {}
    for layer in doc.layers:
        layer_state[layer.dxf.name] = (bool(layer.is_on()), bool(layer.is_frozen()))

    # Determine which sheets appear anywhere in approved_sources (+ cross_check_sheet references)
    slot_entries = iter_approved_sheet_slots(config)
    needed_sheets: set[str] = set()
    for _fl, _sl, spec in slot_entries:
        if spec and spec.get("sheet_id"):
            needed_sheets.add(spec["sheet_id"])
            if spec.get("cross_check_sheet"):
                needed_sheets.add(spec["cross_check_sheet"])

    # Partition modelspace entities into needed sheets in a single O(N) pass
    top_entities_by_sheet: dict[str, list[Any]] = {sid: [] for sid in needed_sheets if sid in by_sid}
    msp = doc.modelspace()
    for e in msp:
        sid = assignment.entity_to_sheet.get(e.dxf.handle)
        if sid in top_entities_by_sheet:
            top_entities_by_sheet[sid].append(e)

    # Collect SheetContext once per needed sheet
    contexts_by_sheet: dict[str, SheetContext] = {}
    floor_display_map = config.get("sheets", {}).get("floor_display_names", {})
    sheet_floor_guess: dict[str, str] = {}
    for floor_key, _slot, spec in slot_entries:
        if spec and spec.get("sheet_id"):
            sheet_floor_guess[spec["sheet_id"]] = floor_display_map.get(floor_key, floor_key)

    for sid, ents in top_entities_by_sheet.items():
        title = (sheet_titles or {}).get(sid, "")
        contexts_by_sheet[sid] = collect_sheet_context(
            doc,
            by_sid[sid],
            ents,
            config,
            sheet_title=title,
            floor_label=sheet_floor_guess.get(sid, ""),
            block_centers=bcenters,
        )

    local_points_cache: dict[str, list[tuple[float, float]]] = {}
    records_by_sheet_slot: dict[tuple[str, str], list[ExtractedEntity]] = {}
    expanded_inserts_by_sheet_slot: dict[tuple[str, str], list[ExtractedEntity]] = {}

    for floor_key, slot, spec in slot_entries:
        if not spec or not spec.get("sheet_id"):
            continue
        sid = spec["sheet_id"]
        if sid not in top_entities_by_sheet:
            continue
        floor_label = floor_display_map.get(floor_key, floor_key)
        top_records: list[ExtractedEntity] = []
        expanded_inserts: list[ExtractedEntity] = []

        for e in top_entities_by_sheet[sid]:
            dtype = e.dxftype()
            layer = e.dxf.layer
            l_on, l_frozen = layer_state.get(layer, (True, False))
            pt = entity_world_point(e, bcenters) or (0.0, 0.0)

            if dtype == "INSERT":
                occ_list = expand_insert_recursive(
                    e,
                    doc,
                    layer_state,
                    sheet_id=sid,
                    slot=slot,
                    floor=floor_label,
                    local_points_cache=local_points_cache,
                    skip_descend_blocks=skip_descend,
                )
                if occ_list:
                    top_records.append(occ_list[0])
                    expanded_inserts.extend(occ_list)
            else:
                txt = entity_plain_text(e) if dtype in ("TEXT", "MTEXT") else ""
                top_records.append(
                    ExtractedEntity(
                        handle=e.dxf.handle,
                        dxftype=dtype,
                        layer=layer,
                        layer_on=l_on,
                        layer_frozen=l_frozen,
                        sheet_id=sid,
                        slot=slot,
                        floor=floor_label,
                        position=pt,
                        bbox=(pt[0], pt[1], pt[0], pt[1]),
                        text_plain=txt,
                    )
                )

        records_by_sheet_slot[(sid, slot)] = top_records
        expanded_inserts_by_sheet_slot[(sid, slot)] = expanded_inserts

    sheet_total_entity_counts = {sid: len(ents) for sid, ents in top_entities_by_sheet.items()}
    return ExtractionResult(
        top_entities_by_sheet=top_entities_by_sheet,
        records_by_sheet_slot=records_by_sheet_slot,
        expanded_inserts_by_sheet_slot=expanded_inserts_by_sheet_slot,
        contexts_by_sheet=contexts_by_sheet,
        sheet_total_entity_counts=sheet_total_entity_counts,
    )

