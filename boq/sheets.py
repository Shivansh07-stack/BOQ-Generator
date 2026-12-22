"""Step 2 (Sheet-First): Detect sheet borders/title blocks, assign every entity to a sheet, and render PNGs."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import ezdxf
from ezdxf import bbox as ezdxf_bbox
from ezdxf.addons.drawing import Frontend, RenderContext
from ezdxf.addons.drawing.config import (
    BackgroundPolicy,
    ColorPolicy,
    Configuration,
    HatchPolicy,
)
from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
from ezdxf.entities import DXFEntity
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt


TITLE_ANCHOR_KEYWORDS = (
    "SHEET NO.",
    "CLIENT NAME",
    "DRAWN BY",
    "PROJECT TYPE",
)


@dataclass
class SheetRegion:
    """Represents one physical drawing sheet laid out inside Modelspace."""

    sheet_id: str
    frame_handle: str
    frame_layer: str
    # Inner drawing frame (from closed border polyline)
    frame_xmin: float
    frame_ymin: float
    frame_xmax: float
    frame_ymax: float
    # Expanded capture box including attached title strip (bottom or right)
    xmin: float
    ymin: float
    xmax: float
    ymax: float
    title_strip_position: str  # "bottom" | "right" | "inside"
    anchor_text: str = ""
    entity_count: int = 0
    insert_count: int = 0
    pdf_entity_count: int = 0
    png_path: str = ""

    @property
    def width(self) -> float:
        return self.frame_xmax - self.frame_xmin

    @property
    def height(self) -> float:
        return self.frame_ymax - self.frame_ymin


@dataclass
class SheetAssignmentResult:
    """Maps every modelspace entity handle to a sheet_id (or UNASSIGNED / MULTI_SHEET_WRAPPER)."""

    sheets: list[SheetRegion]
    entity_to_sheet: dict[str, str]
    unassigned_handles: list[str] = field(default_factory=list)
    wrapper_handles: list[str] = field(default_factory=list)
    sheet_entities: dict[str, list[DXFEntity]] = field(default_factory=dict)


def _clean_text(raw: str) -> str:
    text = raw.replace(r"\P", " ").replace("\n", " ").replace("\r", " ")
    if text.startswith("{") and text.endswith("}") and ";" in text:
        text = text.rsplit(";", 1)[-1].rstrip("}")
    return " ".join(text.split())


def _compute_block_local_centers(doc: ezdxf.document.Drawing) -> dict[str, tuple[float, float, float]]:
    """Precompute local bounding-box centers only for non-dimension blocks (avoids DIMASSOC copy warnings)."""
    msp = doc.modelspace()
    inserted_names = {
        getattr(e.dxf, "name", "")
        for e in msp
        if e.dxftype() == "INSERT"
    }
    cache = ezdxf_bbox.Cache()
    centers: dict[str, tuple[float, float, float]] = {}
    for bname in inserted_names:
        if not bname or bname.startswith("*D"):
            continue
        blk = doc.blocks.get(bname)
        if blk is None:
            continue
        try:
            box = ezdxf_bbox.extents(blk, fast=True, cache=cache)
            if box.has_data:
                c = box.center
                centers[bname] = (float(c.x), float(c.y), float(c.z))
                continue
        except Exception:
            pass
        centers[bname] = (0.0, 0.0, 0.0)
    return centers


def entity_world_point(
    entity: DXFEntity,
    block_centers: dict[str, tuple[float, float, float]],
) -> tuple[float, float] | None:
    """Return a reliable 2D world-space representative point for a modelspace entity."""
    etype = entity.dxftype()

    if etype == "INSERT":
        bname = getattr(entity.dxf, "name", "")
        local_center = block_centers.get(bname, (0.0, 0.0, 0.0))
        try:
            pt = entity.matrix44().transform(local_center)
            return float(pt.x), float(pt.y)
        except Exception:
            ins = getattr(entity.dxf, "insert", None)
            return (float(ins.x), float(ins.y)) if ins is not None else None

    if etype == "LINE":
        s, e = entity.dxf.start, entity.dxf.end
        return (float(s.x) + float(e.x)) * 0.5, (float(s.y) + float(e.y)) * 0.5

    if etype == "LWPOLYLINE":
        try:
            pts = list(entity.get_points("xy"))
            if pts:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                return (min(xs) + max(xs)) * 0.5, (min(ys) + max(ys)) * 0.5
        except Exception:
            return None

    if etype == "POLYLINE":
        try:
            pts = [(v.dxf.location.x, v.dxf.location.y) for v in entity.vertices]
            if pts:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                return (min(xs) + max(xs)) * 0.5, (min(ys) + max(ys)) * 0.5
        except Exception:
            return None

    if etype in ("CIRCLE", "ARC", "ELLIPSE"):
        c = entity.dxf.center
        return float(c.x), float(c.y)

    if etype in ("TEXT", "MTEXT"):
        ins = entity.dxf.insert
        return float(ins.x), float(ins.y)

    if etype == "POINT":
        loc = entity.dxf.location
        return float(loc.x), float(loc.y)

    if etype in ("SOLID", "TRACE", "3DFACE"):
        pts = []
        for attr in ("vtx0", "vtx1", "vtx2", "vtx3"):
            if entity.dxf.hasattr(attr):
                v = getattr(entity.dxf, attr)
                pts.append((float(v.x), float(v.y)))
        if pts:
            return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)

    if etype == "HATCH":
        try:
            xs: list[float] = []
            ys: list[float] = []
            for path in entity.paths:
                if hasattr(path, "vertices"):
                    for vx, vy, *_ in path.vertices:
                        xs.append(float(vx))
                        ys.append(float(vy))
                elif hasattr(path, "edges"):
                    for edge in path.edges:
                        for attr in ("start", "end", "center"):
                            if hasattr(edge, attr):
                                pt = getattr(edge, attr)
                                xs.append(float(pt[0]))
                                ys.append(float(pt[1]))
            if xs and ys:
                return (min(xs) + max(xs)) * 0.5, (min(ys) + max(ys)) * 0.5
        except Exception:
            return None

    if etype == "DIMENSION":
        for attr in ("text_midpoint", "defpoint", "defpoint2"):
            if entity.dxf.hasattr(attr):
                pt = getattr(entity.dxf, attr)
                return float(pt.x), float(pt.y)

    if etype == "LEADER":
        try:
            verts = list(entity.vertices)
            if verts:
                return float(verts[0].x), float(verts[0].y)
        except Exception:
            return None

    if etype == "MULTILEADER":
        try:
            ctx = entity.context
            if ctx is not None:
                if ctx.mtext is not None:
                    ins = ctx.mtext.insert
                    return float(ins.x), float(ins.y)
                if ctx.leaders:
                    for ld in ctx.leaders:
                        for line in ld.lines:
                            if line.vertices:
                                v = line.vertices[0]
                                return float(v.x), float(v.y)
                bp = getattr(ctx, "base_point", None)
                if bp is not None:
                    return float(bp.x), float(bp.y)
        except Exception:
            return None

    if etype == "SPLINE":
        try:
            pts = list(entity.control_points) or list(entity.fit_points)
            if len(pts) > 0:
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                return (min(xs) + max(xs)) * 0.5, (min(ys) + max(ys)) * 0.5
        except Exception:
            return None

    # Generic fallback
    for attr in ("insert", "location", "center", "start"):
        if entity.dxf.hasattr(attr):
            pt = getattr(entity.dxf, attr)
            return float(pt.x), float(pt.y)
    return None


def _find_title_anchors(msp: ezdxf.layouts.Modelspace) -> list[tuple[float, float, str]]:
    """Locate title-block anchor texts (e.g. 'SHEET NO.') across modelspace."""
    anchors: list[tuple[float, float, str]] = []
    for e in msp:
        if e.dxftype() not in ("TEXT", "MTEXT"):
            continue
        raw = e.plain_text() if e.dxftype() == "MTEXT" else getattr(e.dxf, "text", "")
        txt = _clean_text(raw).upper()
        if txt == "SHEET NO." or txt.startswith("SHEET NO"):
            ins = e.dxf.insert
            anchors.append((float(ins.x), float(ins.y), txt))

    if anchors:
        return anchors

    # Fallback: cluster generic title keywords if SHEET NO. is absent
    for e in msp:
        if e.dxftype() not in ("TEXT", "MTEXT"):
            continue
        raw = e.plain_text() if e.dxftype() == "MTEXT" else getattr(e.dxf, "text", "")
        txt = _clean_text(raw).upper()
        if any(kw in txt for kw in TITLE_ANCHOR_KEYWORDS):
            ins = e.dxf.insert
            anchors.append((float(ins.x), float(ins.y), txt))
    return anchors


def detect_sheets(
    doc: ezdxf.document.Drawing,
    *,
    min_frame_width: float = 250.0,
    max_frame_width: float = 2500.0,
    min_frame_height: float = 400.0,
    max_frame_height: float = 2500.0,
    title_strip_margin: float = 150.0,
) -> list[SheetRegion]:
    """Detect all sheet border frames and attach their title strips."""
    msp = doc.modelspace()

    # 1. Collect closed polyline candidate sheet frames
    candidates: list[dict[str, Any]] = []
    for e in msp:
        if e.dxftype() == "LWPOLYLINE" and e.closed:
            try:
                pts = list(e.get_points("xy"))
            except Exception:
                continue
            if len(pts) < 4:
                continue
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            xmin, xmax = min(xs), max(xs)
            ymin, ymax = min(ys), max(ys)
            w, h = xmax - xmin, ymax - ymin
            if min_frame_width <= w <= max_frame_width and min_frame_height <= h <= max_frame_height:
                candidates.append(
                    {
                        "handle": e.dxf.handle,
                        "layer": getattr(e.dxf, "layer", "0"),
                        "xmin": xmin,
                        "ymin": ymin,
                        "xmax": xmax,
                        "ymax": ymax,
                        "w": w,
                        "h": h,
                        "area": w * h,
                    }
                )

    anchors = _find_title_anchors(msp)
    selected: list[tuple[dict[str, Any], float, float, str, str]] = []
    used_handles: set[str] = set()

    # 2. Match each title anchor to its smallest containing/adjacent frame polyline
    for ax, ay, atxt in anchors:
        matches: list[tuple[float, str, dict[str, Any]]] = []
        for c in candidates:
            # Portrait sheet: title strip hangs below ymin
            in_bottom = (
                (c["xmin"] - 30.0) <= ax <= (c["xmax"] + 30.0)
                and (c["ymin"] - title_strip_margin) <= ay <= (c["ymin"] + 40.0)
            )
            # Landscape / rotated sheet: title strip sits to the right of xmax
            in_right = (
                (c["xmax"] - 40.0) <= ax <= (c["xmax"] + title_strip_margin)
                and (c["ymin"] - 30.0) <= ay <= (c["ymax"] + 30.0)
            )
            # Inside frame: title block sits inside bottom/right corner
            in_inside = (
                c["xmin"] <= ax <= c["xmax"]
                and c["ymin"] <= ay <= c["ymax"]
            )
            if in_bottom:
                matches.append((c["area"], "bottom", c))
            elif in_right:
                matches.append((c["area"], "right", c))
            elif in_inside:
                matches.append((c["area"] * 1.1, "inside", c))

        if not matches:
            continue
        matches.sort(key=lambda item: item[0])
        _, strip_pos, chosen = matches[0]
        if chosen["handle"] in used_handles:
            continue
        used_handles.add(chosen["handle"])
        selected.append((chosen, ax, ay, strip_pos, atxt))

    # 3. Fallback: single-sheet drawing with no explicit frame polylines
    if not selected:
        box = ezdxf_bbox.extents(msp, fast=True)
        if not box.has_data:
            return []
        return [
            SheetRegion(
                sheet_id="S01",
                frame_handle="MODELSPACE",
                frame_layer="0",
                frame_xmin=float(box.extmin.x),
                frame_ymin=float(box.extmin.y),
                frame_xmax=float(box.extmax.x),
                frame_ymax=float(box.extmax.y),
                xmin=float(box.extmin.x) - 10.0,
                ymin=float(box.extmin.y) - 10.0,
                xmax=float(box.extmax.x) + 10.0,
                ymax=float(box.extmax.y) + 10.0,
                title_strip_position="inside",
                anchor_text="FULL_MODELSPACE",
            )
        ]

    # Sort sheets top-to-bottom (binned rows of ~400 units), then left-to-right
    selected.sort(key=lambda item: (-round(item[0]["ymax"] / 400.0), item[0]["xmin"]))

    # Find exact title-strip bottom/right border line when present, otherwise use standard pad
    regions: list[SheetRegion] = []
    pad = 12.0
    for idx, (c, ax, ay, strip_pos, atxt) in enumerate(selected, start=1):
        xmin = c["xmin"] - pad
        ymin = c["ymin"] - pad
        xmax = c["xmax"] + pad
        ymax = c["ymax"] + pad

        if strip_pos == "bottom":
            # Expand down past anchor Y to encompass the entire title strip (typically ~65-90 units)
            ymin = min(ymin, ay - 55.0, c["ymin"] - 85.0)
        elif strip_pos == "right":
            xmax = max(xmax, ax + 60.0, c["xmax"] + 85.0)

        regions.append(
            SheetRegion(
                sheet_id=f"S{idx:02d}",
                frame_handle=c["handle"],
                frame_layer=c["layer"],
                frame_xmin=c["xmin"],
                frame_ymin=c["ymin"],
                frame_xmax=c["xmax"],
                frame_ymax=c["ymax"],
                xmin=xmin,
                ymin=ymin,
                xmax=xmax,
                ymax=ymax,
                title_strip_position=strip_pos,
                anchor_text=atxt,
            )
        )

    return regions


def assign_entities_to_sheets(
    doc: ezdxf.document.Drawing,
    sheets: list[SheetRegion],
    *,
    snap_margin: float = 25.0,
) -> SheetAssignmentResult:
    """Assign every modelspace entity to its containing sheet, wrapper, or UNASSIGNED."""
    msp = doc.modelspace()
    block_centers = _compute_block_local_centers(doc)
    sheet_map = {s.sheet_id: s for s in sheets}
    sheet_entities: dict[str, list[DXFEntity]] = {s.sheet_id: [] for s in sheets}
    entity_to_sheet: dict[str, str] = {}
    unassigned_handles: list[str] = []
    wrapper_handles: list[str] = []

    for entity in msp:
        handle = entity.dxf.handle
        etype = entity.dxftype()
        layer = getattr(entity.dxf, "layer", "0")

        # Exclude giant multi-sheet wrapper polylines (e.g. >2500 units spanning multiple sheets)
        if etype == "LWPOLYLINE" and entity.closed:
            try:
                pts = list(entity.get_points("xy"))
                if len(pts) >= 4:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    w = max(xs) - min(xs)
                    h = max(ys) - min(ys)
                    if w > 2500.0 or h > 2500.0:
                        contained = sum(
                            1
                            for s in sheets
                            if min(xs) <= s.frame_xmin and max(xs) >= s.frame_xmax
                            and min(ys) <= s.frame_ymin and max(ys) >= s.frame_ymax
                        )
                        if contained >= 2:
                            entity_to_sheet[handle] = "MULTI_SHEET_WRAPPER"
                            wrapper_handles.append(handle)
                            continue
            except Exception:
                pass

        pt = entity_world_point(entity, block_centers)
        if pt is None:
            entity_to_sheet[handle] = "UNASSIGNED"
            unassigned_handles.append(handle)
            continue

        px, py = pt
        assigned_id: str | None = None

        # 1. Exact inclusion inside sheet bounding box (including title strip)
        for s in sheets:
            if s.xmin <= px <= s.xmax and s.ymin <= py <= s.ymax:
                assigned_id = s.sheet_id
                break

        # 2. Snap entities sitting within snap_margin (e.g. 25 units) of a single sheet edge
        if assigned_id is None and snap_margin > 0:
            best_dist = snap_margin
            for s in sheets:
                dx = max(s.xmin - px, 0.0, px - s.xmax)
                dy = max(s.ymin - py, 0.0, py - s.ymax)
                dist = math.hypot(dx, dy)
                if dist <= best_dist:
                    best_dist = dist
                    assigned_id = s.sheet_id

        if assigned_id is None:
            entity_to_sheet[handle] = "UNASSIGNED"
            unassigned_handles.append(handle)
            continue

        entity_to_sheet[handle] = assigned_id
        sheet_entities[assigned_id].append(entity)
        reg = sheet_map[assigned_id]
        reg.entity_count += 1
        if etype == "INSERT":
            reg.insert_count += 1
        if layer.upper().startswith("PDF"):
            reg.pdf_entity_count += 1

    return SheetAssignmentResult(
        sheets=sheets,
        entity_to_sheet=entity_to_sheet,
        unassigned_handles=unassigned_handles,
        wrapper_handles=wrapper_handles,
        sheet_entities=sheet_entities,
    )


def render_sheets_to_png(
    doc: ezdxf.document.Drawing,
    assignment: SheetAssignmentResult,
    output_dir: str | Path,
    *,
    dpi: int = 150,
    show_off_text_layers: list[str] | None = None,
) -> dict[str, Path]:
    """Render each detected sheet's assigned entities to a clean white-background PNG."""
    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # Temporarily turn ON off-text layers (e.g. TEXT/TXT) during PNG rendering so room names are readable,
    # then restore original layer on/off state afterwards.
    restored_layers: list[tuple[str, bool]] = []
    for lname in (show_off_text_layers or []):
        if lname in doc.layers:
            layer = doc.layers.get(lname)
            if not layer.is_on():
                restored_layers.append((lname, False))
                layer.on()

    rendered: dict[str, Path] = {}
    try:
        ctx = RenderContext(doc)
        cfg = Configuration(
            background_policy=BackgroundPolicy.WHITE,
            color_policy=ColorPolicy.COLOR_SWAP_BW,
            hatch_policy=HatchPolicy.NORMAL,
            hatching_timeout=2.0,
            lineweight_scaling=0.5,
            min_lineweight=0.15,
        )

        for sheet in assignment.sheets:
            ents = assignment.sheet_entities.get(sheet.sheet_id, [])
            w = max(sheet.xmax - sheet.xmin, 10.0)
            h = max(sheet.ymax - sheet.ymin, 10.0)
            # Target ~10-14 inches figure size proportional to aspect ratio
            scale = 10.0 / min(w, h)
            fig_w = min(max(w * scale, 6.0), 18.0)
            fig_h = min(max(h * scale, 6.0), 18.0)

            fig = plt.figure(figsize=(fig_w, fig_h), dpi=dpi)
            ax = fig.add_axes([0, 0, 1, 1])
            backend = MatplotlibBackend(ax)
            Frontend(ctx, backend, config=cfg).draw_entities(ents)
            ax.set_xlim(sheet.xmin, sheet.xmax)
            ax.set_ylim(sheet.ymin, sheet.ymax)
            ax.set_aspect("equal", adjustable="box")
            ax.axis("off")

            png_file = out_dir / f"{sheet.sheet_id}.png"
            fig.savefig(png_file, dpi=dpi, facecolor="white")
            plt.close(fig)

            sheet.png_path = str(png_file)
            rendered[sheet.sheet_id] = png_file
    finally:
        for lname, was_on in restored_layers:
            if not was_on and lname in doc.layers:
                doc.layers.get(lname).off()

    return rendered


def save_sheet_assignment_cache(assignment: SheetAssignmentResult, path: str | Path) -> Path:
    """Persist sheet regions and entity->sheet mapping to JSON for fast downstream phases."""
    out = Path(path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "sheets": [asdict(s) for s in assignment.sheets],
        "entity_to_sheet": assignment.entity_to_sheet,
        "unassigned_count": len(assignment.unassigned_handles),
        "unassigned_handles": assignment.unassigned_handles,
        "wrapper_handles": assignment.wrapper_handles,
    }
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return out


def render_marked_up_sheets(
    doc: ezdxf.document.Drawing,
    assignment: SheetAssignmentResult,
    measurement_report: Any,
    output_dir: str | Path,
    *,
    dpi: int = 150,
    show_off_text_layers: list[str] | None = None,
) -> dict[str, Path]:
    """Render annotated PNGs per approved source sheet with counted items circled and color-coded."""
    from collections import defaultdict
    from matplotlib.patches import Circle, Patch

    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    bcenters = _compute_block_local_centers(doc)

    # Index handles on each sheet grouped by discipline category color
    slot_colors = {
        "electrical": "#16A34A",   # Green
        "plumbing": "#2563EB",     # Blue
        "doors": "#DC2626",        # Red
        "windows": "#9333EA",      # Purple
        "ventilators": "#0891B2",  # Cyan
        "walls": "#D97706",        # Amber
        "areas": "#0D9488",        # Teal
    }
    sheet_items_by_slot: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for it in measurement_report.items:
        for h in it.handles:
            root_h = h.split("[")[0]
            sheet_items_by_slot[it.sheet_id][it.slot].add(root_h)

    by_sid = {s.sheet_id: s for s in assignment.sheets}
    handle_pos_cache: dict[str, tuple[float, float]] = {}
    needed_handles = {h for slots in sheet_items_by_slot.values() for hs in slots.values() for h in hs}
    msp_ents: dict[str, Any] = {}
    for e in doc.modelspace():
        eh = e.dxf.handle
        if eh in needed_handles:
            msp_ents[eh] = e
            pt = entity_world_point(e, bcenters)
            if pt:
                handle_pos_cache[eh] = pt

    restored_layers: list[tuple[str, bool]] = []
    for lname in (show_off_text_layers or []):
        if lname in doc.layers:
            layer = doc.layers.get(lname)
            if not layer.is_on():
                restored_layers.append((lname, False))
                layer.on()

    rendered: dict[str, Path] = {}
    try:
        ctx = RenderContext(doc)
        cfg = Configuration(
            background_policy=BackgroundPolicy.WHITE,
            color_policy=ColorPolicy.COLOR_SWAP_BW,
            hatch_policy=HatchPolicy.NORMAL,
            hatching_timeout=2.0,
            lineweight_scaling=0.45,
            min_lineweight=0.15,
        )
        for sid, slot_map in sorted(sheet_items_by_slot.items()):
            if sid not in by_sid:
                continue
            sheet = by_sid[sid]
            ents = assignment.sheet_entities.get(sid, [])
            w = max(sheet.xmax - sheet.xmin, 10.0)
            h = max(sheet.ymax - sheet.ymin, 10.0)
            scale = 10.0 / min(w, h)
            fig_w = min(max(w * scale, 7.0), 16.0)
            fig_h = min(max(h * scale, 7.0), 16.0)

            fig = plt.figure(figsize=(fig_w, fig_h), dpi=dpi)
            ax = fig.add_axes([0.02, 0.02, 0.96, 0.92])
            backend = MatplotlibBackend(ax)
            Frontend(ctx, backend, config=cfg).draw_entities(ents)

            legend_handles = []
            marked_total = 0
            for slot, handles in sorted(slot_map.items()):
                col = slot_colors.get(slot, "#DC2626")
                legend_handles.append(Patch(facecolor="none", edgecolor=col, linewidth=2.0, label=f"{slot} ({len(handles)} handles)"))
                for eh in handles:
                    ent = msp_ents.get(eh)
                    if slot == "walls" and ent is not None and ent.dxftype() == "LINE":
                        ax.plot(
                            [ent.dxf.start.x, ent.dxf.end.x],
                            [ent.dxf.start.y, ent.dxf.end.y],
                            color=col,
                            linewidth=2.0,
                            alpha=0.85,
                            zorder=10,
                        )
                        marked_total += 1
                    elif eh in handle_pos_cache:
                        px, py = handle_pos_cache[eh]
                        r = 12.0 if slot in ("doors", "windows", "ventilators") else 9.0
                        circ = Circle((px, py), radius=r, fill=False, edgecolor=col, linewidth=1.6, alpha=0.9, zorder=10)
                        ax.add_patch(circ)
                        marked_total += 1

            ax.set_xlim(sheet.xmin, sheet.xmax)
            ax.set_ylim(sheet.ymin, sheet.ymax)
            ax.set_aspect("equal", adjustable="box")
            ax.axis("off")
            ax.set_title(f"{sid} — Counted CAD Entities Highlighted ({marked_total} marked)", fontsize=11, fontweight="bold", pad=6)
            if legend_handles:
                ax.legend(handles=legend_handles, loc="upper right", fontsize=8, framealpha=0.9)

            out_png = out_dir / f"{sid}_marked.png"
            fig.savefig(out_png, dpi=dpi, facecolor="white")
            plt.close(fig)
            rendered[sid] = out_png
    finally:
        for lname, was_on in restored_layers:
            if not was_on and lname in doc.layers:
                doc.layers.get(lname).off()

    return rendered
