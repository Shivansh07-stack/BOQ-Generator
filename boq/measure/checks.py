"""Overlay coincidence audit, overlapping-insert deduplication, and opening block/tag cross-checks."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Any

from cad.context import SheetContext, TagRecord
from cad.extract import ExtractedEntity
from cad.sheets import SheetAssignmentResult, SheetRegion, _compute_block_local_centers, entity_world_point
from .models import OpeningCrossCheck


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
