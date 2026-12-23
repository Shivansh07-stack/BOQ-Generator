"""Switchboard callout parser: SB* INSERT blocks + free MTEXT clusters without double counting rating headers."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any

from cad.context import SheetContext
from cad.extract import ExtractedEntity
from .models import MeasuredItem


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
