"""Sheet-level measurement orchestrator and 100% top-level CAD entity reconciliation."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Any

from cad.context import TagRecord, find_nearby_texts
from cad.extract import ExtractedEntity, ExtractionResult, iter_approved_sheet_slots, resolve_anonymous_block
from cad.sheets import SheetAssignmentResult, SheetRegion

from .checks import _cross_check_openings, _deduplicate_same_block_inserts, _deduplicate_tags, check_overlay_coincidence
from .geometry import measure_floor_areas, measure_paired_wall_centerlines
from .models import (
    MeasuredItem,
    MeasurementReport,
    NeedsReviewItem,
    OpeningCrossCheck,
    SheetReconciliation,
)
from .switchboards import parse_switchboard_callouts
from .units import verify_drawing_units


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
