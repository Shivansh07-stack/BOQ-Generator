"""Drawing context discovery: legends, title blocks, tags, room labels, and nearby text."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from .sheets import SheetRegion, _compute_block_local_centers, entity_world_point


_MTEXT_GROUP_RE = re.compile(r"\\(?:f|F|H|W|Q|T|C|p|A)[^;]*;")
_MTEXT_SIMPLE_CTRL_RE = re.compile(r"\\[LlOoKk~]|\\P")


def strip_mtext_codes(raw: str) -> str:
    """Convert raw AutoCAD TEXT/MTEXT formatting codes into clean plain text."""
    if not raw:
        return ""
    text = raw.replace("\\P", "\n").replace("\\N", " ")
    text = _MTEXT_GROUP_RE.sub("", text)
    text = _MTEXT_SIMPLE_CTRL_RE.sub(" ", text)
    text = text.replace("{", "").replace("}", "")
    text = text.replace("%%c", "dia ").replace("%%C", "dia ").replace("%%d", " deg").replace("%%D", " deg")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return " | ".join(ln for ln in lines if ln)


def entity_plain_text(entity: Any) -> str:
    """Return stripped plain text for TEXT or MTEXT entities."""
    dtype = entity.dxftype()
    if dtype == "TEXT":
        return strip_mtext_codes(str(getattr(entity.dxf, "text", "") or ""))
    if dtype == "MTEXT":
        raw = getattr(entity, "text", None)
        if callable(raw):
            raw = entity.plain_text()
        return strip_mtext_codes(str(raw or ""))
    return ""


@dataclass
class LegendBox:
    """Detected legend region on a sheet with optional parsed symbol->description pairs."""

    sheet_id: str
    heading: str
    heading_handle: str
    xmin: float
    ymin: float
    xmax: float
    ymax: float
    detection_method: str
    symbol_map: dict[str, str] = field(default_factory=dict)

    def contains(self, x: float, y: float, margin: float = 1.0) -> bool:
        return (self.xmin - margin) <= x <= (self.xmax + margin) and (self.ymin - margin) <= y <= (self.ymax + margin)


@dataclass
class TagRecord:
    """A door, window, or ventilator callout tag (e.g., D1, W1, V) found on a sheet."""

    handle: str
    sheet_id: str
    tag_value: str
    block_name: str
    x: float
    y: float
    layer: str


@dataclass
class SheetContext:
    """Extracted semantic context for one sheet (legends, titles, tags, notes, room labels)."""

    sheet_id: str
    sheet_title: str
    floor_label: str
    legend_boxes: list[LegendBox]
    tags: list[TagRecord]
    plain_texts: list[tuple[str, float, float, str, str]]  # (text, x, y, layer, handle)
    notes: list[str]
    legend_symbol_map: dict[str, str]
    nearby_text_ignore_patterns: tuple[str, ...] = ()

    def point_in_legend(self, x: float, y: float, margin: float = 2.0) -> LegendBox | None:
        for box in self.legend_boxes:
            if box.contains(x, y, margin=margin):
                return box
        return None


def _entity_line_segments(entity: Any) -> list[tuple[float, float, float, float]]:
    """Extract 2D line segments from LINE or LWPOLYLINE for frame/table detection."""
    dtype = entity.dxftype()
    if dtype == "LINE":
        s, e = entity.dxf.start, entity.dxf.end
        return [(float(s.x), float(s.y), float(e.x), float(e.y))]
    if dtype == "LWPOLYLINE":
        pts = [(float(p[0]), float(p[1])) for p in entity.get_points()]
        if len(pts) < 2:
            return []
        segs = [(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]) for i in range(len(pts) - 1)]
        if entity.closed and len(pts) > 2:
            segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))
        return segs
    return []


def _bbox_of_polyline(entity: Any) -> tuple[float, float, float, float] | None:
    if entity.dxftype() != "LWPOLYLINE":
        return None
    pts = list(entity.get_points())
    if len(pts) < 3:
        return None
    xs = [float(p[0]) for p in pts]
    ys = [float(p[1]) for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def detect_legend_boxes(
    sheet: SheetRegion,
    raw_entities: Iterable[Any],
    plain_texts: list[tuple[str, float, float, str, str]],
    legend_headings: list[str],
    block_centers: dict[str, tuple[float, float]],
) -> list[LegendBox]:
    """Detect legend frames geometrically around headings matching legend_headings.

    Supports three CAD drawing styles without hardcoded coordinates:
    1. A closed LWPOLYLINE box enclosing the legend heading (e.g. test DXFs / standard CAD).
    2. A connected cluster of LINE table grid segments surrounding the legend heading
       (e.g. S34 SANITARY LEGEND:- table drawn from individual LINE entities).
    3. A fallback band directly beneath the legend heading covering aligned table text.
    """
    heading_tokens = [h.strip().upper() for h in legend_headings if h.strip()]
    entities_list = list(raw_entities)

    # Candidate LWPOLYLINE rectangles smaller than half the sheet size
    sheet_area = max(1.0, (sheet.xmax - sheet.xmin) * (sheet.ymax - sheet.ymin))
    rect_boxes: list[tuple[float, float, float, float]] = []
    sheet_lines: list[tuple[float, float, float, float]] = []
    for e in entities_list:
        if e.dxftype() == "LWPOLYLINE":
            bb = _bbox_of_polyline(e)
            if bb is not None:
                w, h = bb[2] - bb[0], bb[3] - bb[1]
                if 20.0 <= w <= 600.0 and 15.0 <= h <= 600.0 and (w * h) < 0.35 * sheet_area:
                    rect_boxes.append(bb)
        elif e.dxftype() == "LINE":
            sheet_lines.extend(_entity_line_segments(e))

    detected: list[LegendBox] = []
    for txt, hx, hy, _layer, handle in plain_texts:
        up = txt.upper().strip()
        if not up or not any(tok in up for tok in heading_tokens):
            continue
        # Exclude long prose sentences that merely mention the word legend
        if len(up) > 60:
            continue

        # Strategy 1: Closed LWPOLYLINE containing (hx, hy)
        enclosing = [
            bb
            for bb in rect_boxes
            if (bb[0] - 8.0) <= hx <= (bb[2] + 8.0) and (bb[1] - 8.0) <= hy <= (bb[3] + 8.0)
        ]
        if enclosing:
            # Choose tightest enclosing box that isn't tiny
            big_enough = [bb for bb in enclosing if (bb[2] - bb[0]) >= 35.0 and (bb[3] - bb[1]) >= 25.0]
            chosen = min(big_enough or enclosing, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
            box = LegendBox(
                sheet_id=sheet.sheet_id,
                heading=txt,
                heading_handle=handle,
                xmin=chosen[0],
                ymin=chosen[1],
                xmax=chosen[2],
                ymax=chosen[3],
                detection_method="lwpolyline_enclosure",
            )
            detected.append(box)
            continue

        # Strategy 2: Connected LINE table grid around heading
        near_lines = [
            seg
            for seg in sheet_lines
            if min(seg[0], seg[2]) >= hx - 80.0
            and max(seg[0], seg[2]) <= hx + 260.0
            and min(seg[1], seg[3]) >= hy - 260.0
            and max(seg[1], seg[3]) <= hy + 40.0
            and math.hypot(seg[2] - seg[0], seg[3] - seg[1]) <= 260.0
        ]
        if near_lines:
            # Seed BFS from lines within 25 units of the heading point (hx, hy)
            def seg_dist_to_pt(seg: tuple[float, float, float, float], px: float, py: float) -> float:
                x1, y1, x2, y2 = seg
                vx, vy = x2 - x1, y2 - y1
                denom = vx * vx + vy * vy
                if denom < 1e-9:
                    return math.hypot(px - x1, py - y1)
                t = max(0.0, min(1.0, ((px - x1) * vx + (py - y1) * vy) / denom))
                return math.hypot(px - (x1 + t * vx), py - (y1 + t * vy))

            seeds = [i for i, seg in enumerate(near_lines) if seg_dist_to_pt(seg, hx, hy) <= 30.0]
            if seeds:
                visited = set(seeds)
                queue = list(seeds)
                while queue:
                    idx = queue.pop()
                    sx1, sy1, sx2, sy2 = near_lines[idx]
                    sbb = (min(sx1, sx2) - 3.0, min(sy1, sy2) - 3.0, max(sx1, sx2) + 3.0, max(sy1, sy2) + 3.0)
                    for j, oseg in enumerate(near_lines):
                        if j in visited:
                            continue
                        ox1, oy1, ox2, oy2 = oseg
                        if max(ox1, ox2) < sbb[0] or min(ox1, ox2) > sbb[2] or max(oy1, oy2) < sbb[1] or min(oy1, oy2) > sbb[3]:
                            continue
                        visited.add(j)
                        queue.append(j)
                comp_segs = [near_lines[i] for i in visited]
                xs = [s[0] for s in comp_segs] + [s[2] for s in comp_segs]
                ys = [s[1] for s in comp_segs] + [s[3] for s in comp_segs]
                w, h = max(xs) - min(xs), max(ys) - min(ys)
                if 30.0 <= w <= 350.0 and 20.0 <= h <= 350.0:
                    detected.append(
                        LegendBox(
                            sheet_id=sheet.sheet_id,
                            heading=txt,
                            heading_handle=handle,
                            xmin=min(xs) - 5.0,
                            ymin=min(ys) - 5.0,
                            xmax=max(xs) + 5.0,
                            ymax=max(ys) + 5.0,
                            detection_method="connected_line_table",
                        )
                    )
                    continue

        # Strategy 3: Band beneath heading covering vertically stacked legend entries
        row_texts = [
            (tx, ty, t)
            for t, tx, ty, _ly, _h in plain_texts
            if (hx - 40.0) <= tx <= (hx + 160.0) and (hy - 180.0) <= ty <= (hy + 12.0)
        ]
        if row_texts:
            xs = [p[0] for p in row_texts] + [hx]
            ys = [p[1] for p in row_texts] + [hy]
            detected.append(
                LegendBox(
                    sheet_id=sheet.sheet_id,
                    heading=txt,
                    heading_handle=handle,
                    xmin=min(xs) - 25.0,
                    ymin=min(ys) - 15.0,
                    xmax=max(xs) + 45.0,
                    ymax=max(ys) + 12.0,
                    detection_method="heading_text_band",
                )
            )

    # Parse symbol -> description mappings inside each legend box by clustering Y rows
    for box in detected:
        inside_rows: list[tuple[float, float, str]] = []
        for t, tx, ty, _ly, _h in plain_texts:
            if box.contains(tx, ty, margin=2.0) and t != box.heading:
                inside_rows.append((ty, tx, t))
        # Also pair INSERT blocks inside the legend box with right-hand text on same row
        row_buckets: dict[int, list[tuple[float, str]]] = defaultdict(list)
        for ty, tx, t in inside_rows:
            row_key = round(ty / 5.0)
            row_buckets[row_key].append((tx, t))
        for e in entities_list:
            if e.dxftype() == "INSERT":
                pt = entity_world_point(e, block_centers)
                if pt and box.contains(pt[0], pt[1], margin=2.0):
                    row_key = round(pt[1] / 5.0)
                    row_buckets[row_key].append((pt[0], f"__BLK__:{e.dxf.name}"))
        for _rk, cols in row_buckets.items():
            cols.sort(key=lambda c: c[0])
            blk_names = [val.split(":", 1)[1] for _x, val in cols if val.startswith("__BLK__:")]
            txt_vals = [val for _x, val in cols if not val.startswith("__BLK__:")]
            if blk_names and txt_vals:
                desc = " ".join(txt_vals)
                for b in blk_names:
                    box.symbol_map[b] = desc
            elif len(txt_vals) >= 2:
                # e.g., code in col 0 ("SB1") -> description in col 1
                box.symbol_map[txt_vals[0]] = " ".join(txt_vals[1:])

    return detected


def find_nearby_texts(
    x: float,
    y: float,
    plain_texts: list[tuple[str, float, float, str, str]],
    radius: float = 60.0,
    ignore_patterns: tuple[str, ...] = ("OTHER PROPERTY", "MR."),
    max_items: int = 4,
) -> list[str]:
    """Return nearest meaningful labels within radius of (x, y), deduplicated in distance order."""
    hits: list[tuple[float, str]] = []
    pats_up = tuple(str(pat).upper() for pat in ignore_patterns if str(pat).strip())
    for txt, tx, ty, _ly, _h in plain_texts:
        if not txt or len(txt) > 60:
            continue
        up = txt.upper()
        if any(pat in up for pat in pats_up):
            continue
        d = math.hypot(tx - x, ty - y)
        if d <= radius:
            hits.append((d, txt))
    hits.sort(key=lambda item: item[0])
    seen: set[str] = set()
    out: list[str] = []
    for _d, val in hits:
        if val not in seen:
            seen.add(val)
            out.append(val)
        if len(out) >= max_items:
            break
    return out


def collect_sheet_context(
    doc: Any,
    sheet: SheetRegion,
    raw_entities: list[Any],
    config: dict[str, Any],
    *,
    sheet_title: str = "",
    floor_label: str = "",
    block_centers: dict[str, tuple[float, float]] | None = None,
) -> SheetContext:
    """Build SheetContext for one sheet: legends, opening tags, plain texts, notes."""
    if block_centers is None:
        block_centers = _compute_block_local_centers(doc)

    ext_cfg = config.get("extraction", {})
    legend_headings = list(ext_cfg.get("legend_headings", ["LEGEND"]))
    tag_block_names = set(ext_cfg.get("tag_blocks", []))
    ignore_pats = tuple(str(p).upper() for p in ext_cfg.get("nearby_text_ignore_patterns", ()))

    plain_texts: list[tuple[str, float, float, str, str]] = []
    tags: list[TagRecord] = []
    notes: list[str] = []

    for e in raw_entities:
        dtype = e.dxftype()
        if dtype in ("TEXT", "MTEXT"):
            txt = entity_plain_text(e)
            if not txt:
                continue
            pt = entity_world_point(e, block_centers)
            if not pt:
                continue
            plain_texts.append((txt, float(pt[0]), float(pt[1]), e.dxf.layer, e.dxf.handle))
            up = txt.upper()
            if "NOTE" in up and len(txt) <= 200:
                notes.append(txt)
        elif dtype == "INSERT" and e.dxf.name in tag_block_names:
            pt = entity_world_point(e, block_centers)
            if not pt:
                continue
            att_vals = [strip_mtext_codes(a.dxf.text).strip() for a in getattr(e, "attribs", [])]
            tag_val = next((v for v in att_vals if v), "")
            if tag_val:
                tags.append(
                    TagRecord(
                        handle=e.dxf.handle,
                        sheet_id=sheet.sheet_id,
                        tag_value=tag_val,
                        block_name=e.dxf.name,
                        x=float(pt[0]),
                        y=float(pt[1]),
                        layer=e.dxf.layer,
                    )
                )

    legend_boxes = detect_legend_boxes(sheet, raw_entities, plain_texts, legend_headings, block_centers)
    legend_symbol_map: dict[str, str] = {}
    for b in legend_boxes:
        legend_symbol_map.update(b.symbol_map)

    return SheetContext(
        sheet_id=sheet.sheet_id,
        sheet_title=sheet_title,
        floor_label=floor_label,
        legend_boxes=legend_boxes,
        tags=tags,
        plain_texts=plain_texts,
        notes=notes,
        legend_symbol_map=legend_symbol_map,
        nearby_text_ignore_patterns=ignore_pats,
    )

