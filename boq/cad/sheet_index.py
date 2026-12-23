"""Step 3 (Sheet-First): Build sheet index (title, discipline, floor, scale) from CAD text (no vision API)."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ezdxf
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .sheets import SheetAssignmentResult, SheetRegion, _clean_text


BOILERPLATE_TITLE_STRINGS = {
    "CODE",
    "CLIENT NAME",
    "PROJECT TYPE",
    "DATE",
    "DRAWN BY",
    "CHECKED BY",
    "SCALE BY",
    "SCALE",
    "SHEET NO.",
    "SHEET NO",
    "PROPOSAL COPY",
    "ADVANCE COPY",
    "GFC",
    "N.T.S.",
    "NTS",
    "N.T.S",
}

DATE_RE = re.compile(r"^\d{1,2}[/-]\d{1,2}[/-]\d{2,4}$")
SCALE_RE = re.compile(
    r"^(?:N\.?T\.?S\.?|1\s*:\s*\d+|\d+(?:/\d+)?[\"']?\s*=\s*\d+['\"\d-]*)$",
    re.IGNORECASE,
)
SHEET_CODE_RE = re.compile(r"^[A-Z]{1,4}\s*-\s*\d+(?:\s*R\s*-\s*\d+)?$|^[A-Z]-\w+$", re.IGNORECASE)
INITIALS_RE = re.compile(r"^(?:[A-Z]\.){1,3}$")

FLOOR_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bBASEMENT\b", re.I), "Basement"),
    (re.compile(r"\bSTILT\b", re.I), "Stilt"),
    (re.compile(r"\bGROUND\s*FLOOR\b|\bG\.?F\.?\b", re.I), "Ground Floor"),
    (re.compile(r"\bFIRST\s*FLOOR\b|\b1ST\s*FLOOR\b|\bF\.?F\.?\b", re.I), "First Floor"),
    (re.compile(r"\bSECOND\s*FLOOR\b|\b2ND\s*FLOOR\b|\bS\.?F\.?\b", re.I), "Second Floor"),
    (re.compile(r"\bTHIRD\s*FLOOR\b|\b3RD\s*FLOOR\b|\bT\.?F\.?\b", re.I), "Third Floor"),
    (re.compile(r"\bFOURTH\s*FLOOR\b|\b4TH\s*FLOOR\b", re.I), "Fourth Floor"),
    (re.compile(r"\bTERRACE\b|\bROOF\b|\bMUMTY\b", re.I), "Terrace / Roof"),
    (re.compile(r"\bTYPICAL\b", re.I), "Typical Floor"),
]


@dataclass
class SheetIndexRow:
    """Indexed metadata for one drawing sheet."""

    sheet_id: str
    sheet_no: str
    title: str
    discipline: str
    floor: str
    scale: str
    date: str
    frame_size_in: str
    entity_count: int
    insert_count: int
    pdf_entity_count: int
    pdf_ratio: float
    extraction_source: str
    needs_review: str
    notes: str
    png_path: str
    # Extra internal diagnostics used later by Step 4 source-sheet proposer
    top_blocks: str = ""
    top_layers: str = ""


def _extract_strip_and_body_texts(
    sheet: SheetRegion,
    entities: list[Any],
) -> tuple[list[tuple[float, float, str, str]], list[tuple[float, float, str, str]]]:
    """Return (strip_texts, body_texts) as lists of (x, y, layer, cleaned_text)."""
    strip_texts: list[tuple[float, float, str, str]] = []
    body_texts: list[tuple[float, float, str, str]] = []

    for e in entities:
        etype = e.dxftype()
        if etype not in ("TEXT", "MTEXT"):
            continue
        raw = e.plain_text() if etype == "MTEXT" else getattr(e.dxf, "text", "")
        txt = _clean_text(raw)
        if not txt:
            continue
        ins = e.dxf.insert
        x, y = float(ins.x), float(ins.y)
        layer = getattr(e.dxf, "layer", "0")

        if sheet.title_strip_position == "bottom":
            # Include the title band just above and below frame_ymin
            in_strip = y <= sheet.frame_ymin + 35.0
        elif sheet.title_strip_position == "right":
            in_strip = x >= sheet.frame_xmax - 35.0
        else:
            in_strip = y <= sheet.frame_ymin + 90.0

        if in_strip:
            strip_texts.append((x, y, layer, txt))
        else:
            body_texts.append((x, y, layer, txt))

    return strip_texts, body_texts


def _infer_floor(candidates: list[str]) -> str:
    """Infer floor from ordered candidate strings (title first, then project-type box, then body)."""
    found: list[str] = []
    for text in candidates:
        for pat, label in FLOOR_PATTERNS:
            if pat.search(text) and label not in found:
                found.append(label)
    if not found:
        return "Unknown"
    if len(found) == 1:
        return found[0]
    # If title explicitly specifies a floor, return the first match from highest-priority text
    return found[0]


def _infer_discipline(
    title: str,
    sheet_no: str,
    body_texts: list[str],
    entities: list[Any],
    sheet_rules: dict[str, Any] | None = None,
) -> str:
    """Infer engineering discipline from title, sheet code, layers, and configured block rules."""
    rules = sheet_rules or {}
    combined = " | ".join([title] + body_texts[:25]).upper()
    layer_counts = Counter(getattr(e.dxf, "layer", "0").upper() for e in entities)
    block_counts = Counter(
        getattr(e.dxf, "name", "").upper() for e in entities if e.dxftype() == "INSERT"
    )

    # 1. Explicit title keywords (highest signal)
    if any(k in title.upper() for k in ("PLUMBING", "SANITARY", "DRAINAGE", "WATER SUPPLY", "SOIL", "WASTE", "SEWER", "RAIN WATER", "TERRACE LOOPING")):
        return "Plumbing / Sanitary"
    if any(k in title.upper() for k in ("ELECTRICAL", "LIGHTING", "CONDUIT", "POWER LAYOUT", "WIRING")):
        return "Electrical"
    if any(k in title.upper() for k in ("SLAB BEAM", "BEAM", "LINTEL", "SHUTTERING", "FOOTING", "COLUMN", "FOUNDATION", "REINFORCEMENT", "STEEL", "CENTER LINE", "CENTRE LINE", "GRID LINE", "PLINTH")):
        return "Structural"
    if "FURNITURE" in title.upper() or "INTERIOR" in title.upper():
        return "Furniture / Interior"
    if any(k in title.upper() for k in ("STAIRCASE SECTION", "SECTION", "ELEVATION", "DETAIL")):
        if "BEAM" in title.upper() or "SLAB" in title.upper():
            return "Structural"
        return "Section / Detail"
    if any(k in title.upper() for k in ("FLOOR PLAN", "BRICKWORK", "BRICK WORK", "DIMENTION", "DIMENSION", "WORKING PLAN", "TERRACE PLAN", "DOOR")):
        return "Architecture"

    # 2. Layer & configured block fallback (config-driven, no sample names hardcoded in code)
    plumb_prefixes = tuple(p.upper() for p in rules.get("plumbing_layer_prefixes", []))
    plumb_headings = tuple(h.upper() for h in rules.get("plumbing_headings", ["SANITARY LEGEND", "PLUMBING SHAFT"]))
    elec_blocks = {b.upper() for b in rules.get("electrical_blocks", ["LIGHT", "FAN"])}
    elec_headings = tuple(h.upper() for h in rules.get("electrical_headings", ["ELECTRICAL LEGEND"]))
    furn_prefixes = tuple(p.upper() for p in rules.get("furniture_sheet_code_prefixes", []))
    furn_blocks = {b.upper() for b in rules.get("furniture_blocks", [])}
    sec_headings = tuple(h.upper() for h in rules.get("section_headings", ["SECTION-"]))
    door_blocks = {b.upper() for b in rules.get("door_blocks", ["DOOR"])}

    if (plumb_prefixes and any(ly.startswith(plumb_prefixes) for ly in layer_counts)) or any(h in combined for h in plumb_headings):
        return "Plumbing / Sanitary"
    if any(h in combined for h in elec_headings) or any(b in block_counts for b in elec_blocks):
        return "Electrical"
    if furn_prefixes and sheet_no.upper().startswith(furn_prefixes):
        if any(b in block_counts for b in furn_blocks):
            return "Furniture / Interior"
    if any(k in combined for k in sec_headings):
        return "Section / Detail"
    if any(b in block_counts for b in door_blocks):
        return "Architecture"

    return "Unclear"


def _parse_sheet_text(
    sheet: SheetRegion,
    entities: list[Any],
    sheet_rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically extract title, sheet_no, scale, date, floor, discipline from CAD text."""
    rules = sheet_rules or {}
    boilerplate_kws = tuple(k.upper() for k in rules.get("project_boilerplate_keywords", []))
    boilerplate_set = BOILERPLATE_TITLE_STRINGS | set(boilerplate_kws)
    strip_texts, body_texts = _extract_strip_and_body_texts(sheet, entities)

    # Locate anchor positions in the title strip
    sheet_no_pos: tuple[float, float] | None = None
    scale_pos: tuple[float, float] | None = None
    date_val = ""
    scale_val = ""
    sheet_no_val = ""
    project_floor_candidates: list[str] = []
    title_candidates: list[tuple[int, float, str]] = []

    for x, y, _layer, txt in strip_texts:
        up = txt.upper().strip()
        if up.startswith("SHEET NO"):
            sheet_no_pos = (x, y)
            continue
        if up in ("SCALE BY", "SCALE"):
            scale_pos = (x, y)
            continue
        if up in boilerplate_set or (boilerplate_kws and any(kw in up for kw in boilerplate_kws)):
            if up in ("N.T.S.", "NTS", "N.T.S"):
                scale_val = "N.T.S."
            continue
        if DATE_RE.match(up):
            date_val = txt
            continue
        if INITIALS_RE.match(up):
            continue
        if SCALE_RE.match(up):
            scale_val = txt
            continue
        if SHEET_CODE_RE.match(up):
            sheet_no_val = txt
            continue

        # Check if this is purely a floor label (e.g. "FIRST FLOOR", "BASEMENT") vs a full drawing title
        is_pure_floor = any(
            up == f for f in ("BASEMENT", "GROUND FLOOR", "FIRST FLOOR", "SECOND FLOOR", "THIRD FLOOR", "FOURTH FLOOR", "TERRACE")
        )
        if is_pure_floor:
            project_floor_candidates.append(txt)
            continue

        # Prioritize likely drawing titles: longer strings or containing PLAN/LAYOUT/SECTION/DETAILS/LEGEND
        score = 0
        if any(k in up for k in ("PLAN", "LAYOUT", "SECTION", "DETAIL", "ELEVATION", "SCHEDULE", "LEGEND", "PLUMBING", "ELECTRICAL", "BEAM", "LINTEL", "SHUTTERING", "BRICK", "FURNITURE")):
            score += 10
        if len(txt) >= 8:
            score += 2
        # In bottom title strips, the main title sits slightly higher (closer to frame_ymin)
        title_candidates.append((score, y, txt))

    # Nearest text to SHEET NO. anchor if regex didn't catch a non-standard code
    if not sheet_no_val and sheet_no_pos is not None:
        sx, sy = sheet_no_pos
        near = [
            (math.hypot(x - sx, y - sy), txt)
            for x, y, _l, txt in strip_texts
            if (x, y) != sheet_no_pos
            and txt.upper() not in BOILERPLATE_TITLE_STRINGS
            and math.hypot(x - sx, y - sy) < 60.0
        ]
        if near:
            near.sort(key=lambda item: item[0])
            sheet_no_val = near[0][1]

    if not scale_val and scale_pos is not None:
        sx, sy = scale_pos
        near = [
            (math.hypot(x - sx, y - sy), txt)
            for x, y, _l, txt in strip_texts
            if (x, y) != scale_pos
            if txt.upper() not in boilerplate_set
            and not (boilerplate_kws and any(kw in txt.upper() for kw in boilerplate_kws))
            and math.hypot(x - sx, y - sy) < 85.0
        ]
        if near:
            near.sort(key=lambda item: item[0])
            scale_val = near[0][1]

    # Pick best title candidate; if multiple share top score, join or take highest Y / longest
    title_val = ""
    if title_candidates:
        title_candidates.sort(key=lambda item: (-item[0], -item[1], -len(item[2])))
        title_val = title_candidates[0][2]

    # Fallback: check body headings if title strip had no full drawing title
    body_strs = [t[3] for t in body_texts]
    if not title_val:
        for btxt in body_strs:
            up = btxt.upper()
            if len(btxt) <= 80 and any(
                k in up for k in ("LEGEND", "LAYOUT", "FLOOR PLAN", "SECTION", "PLUMBING", "ELECTRICAL")
            ):
                title_val = btxt
                break

    floor_val = _infer_floor(([title_val] if title_val else []) + project_floor_candidates + body_strs[:40])
    discipline_val = _infer_discipline(title_val, sheet_no_val, body_strs, entities, sheet_rules=rules)

    # Check if text is unclear so it can be flagged to Needs Review with its sheet PNG
    pdf_ratio = (sheet.pdf_entity_count / sheet.entity_count) if sheet.entity_count else 0.0
    unclear_reasons: list[str] = []
    if not title_val:
        unclear_reasons.append("missing title text")
    if discipline_val == "Unclear":
        unclear_reasons.append("unclear discipline")
    if floor_val == "Unknown" and discipline_val not in ("Section / Detail", "Plumbing / Sanitary"):
        unclear_reasons.append("unclear floor")
    if not scale_val:
        unclear_reasons.append("missing scale")

    return {
        "sheet_no": sheet_no_val,
        "title": title_val or "Unknown",
        "discipline": discipline_val,
        "floor": floor_val,
        "scale": scale_val or "Unknown",
        "date": date_val,
        "pdf_ratio": pdf_ratio,
        "unclear": bool(unclear_reasons),
        "unclear_reasons": unclear_reasons,
    }


def build_sheet_index(
    assignment: SheetAssignmentResult,
    config: dict[str, Any] | None = None,
    **_kwargs: Any,
) -> list[SheetIndexRow]:
    """Build SheetIndexRow list across all detected sheets (text-first, unclear sheets flagged for review)."""
    rules = (config or {}).get("extraction", {}).get("sheet_index_rules", {})
    noise_blocks = set(rules.get("noise_blocks", ["GRID"]))
    rows: list[SheetIndexRow] = []
    for sheet in assignment.sheets:
        ents = assignment.sheet_entities.get(sheet.sheet_id, [])
        parsed = _parse_sheet_text(sheet, ents, sheet_rules=rules)

        block_counts = Counter(
            getattr(e.dxf, "name", "") for e in ents if e.dxftype() == "INSERT"
        )
        # Filter noisy title-block markers configured in config.yaml
        content_blocks = [
            f"{b}:{c}"
            for b, c in block_counts.most_common(12)
            if b not in noise_blocks
        ][:6]
        layer_counts = Counter(getattr(e.dxf, "layer", "0") for e in ents)
        top_layers = ", ".join(f"{ly}:{c}" for ly, c in layer_counts.most_common(5))

        source = "text"
        notes_list: list[str] = []
        needs_review = "No"

        if parsed["pdf_ratio"] >= 0.70:
            notes_list.append(f"High PDF-import ratio ({parsed['pdf_ratio']*100:.0f}%)")

        if parsed["unclear"]:
            source = "text (unclear -> check PNG)"
            needs_review = "Yes"
            notes_list.extend(parsed["unclear_reasons"])

        rows.append(
            SheetIndexRow(
                sheet_id=sheet.sheet_id,
                sheet_no=parsed["sheet_no"],
                title=parsed["title"],
                discipline=parsed["discipline"],
                floor=parsed["floor"],
                scale=parsed["scale"],
                date=parsed["date"],
                frame_size_in=f"{sheet.width:.1f} x {sheet.height:.1f}",
                entity_count=sheet.entity_count,
                insert_count=sheet.insert_count,
                pdf_entity_count=sheet.pdf_entity_count,
                pdf_ratio=round(parsed["pdf_ratio"], 4),
                extraction_source=source,
                needs_review=needs_review,
                notes="; ".join(notes_list),
                png_path=sheet.png_path,
                top_blocks=", ".join(content_blocks),
                top_layers=top_layers,
            )
        )

    return rows


def export_sheet_index_excel(
    rows: list[SheetIndexRow],
    assignment: SheetAssignmentResult,
    output_excel_path: str | Path,
    doc: ezdxf.document.Drawing | None = None,
) -> Path:
    """Export Step 3 sheet index to output/sheet_index.xlsx with clean formatting & assignment audit."""
    out = Path(output_excel_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet Index"

    headers = [
        "Sheet ID",
        "Sheet No",
        "Title",
        "Discipline",
        "Floor",
        "Scale",
        "Date",
        "Frame Size (in)",
        "Entities",
        "Block Inserts",
        "PDF Entities",
        "PDF %",
        "Top Content Blocks",
        "Top Layers",
        "Extraction Source",
        "Needs Review",
        "Notes",
        "PNG Preview",
    ]
    ws.append(headers)

    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    review_fill = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
    pdf_fill = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")

    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for row_idx, r in enumerate(rows, start=2):
        rel_png = ""
        if r.png_path:
            try:
                rel_png = str(Path(r.png_path).relative_to(out.parent))
            except ValueError:
                rel_png = r.png_path

        ws.append(
            [
                r.sheet_id,
                r.sheet_no,
                r.title,
                r.discipline,
                r.floor,
                r.scale,
                r.date,
                r.frame_size_in,
                r.entity_count,
                r.insert_count,
                r.pdf_entity_count,
                r.pdf_ratio,
                r.top_blocks,
                r.top_layers,
                r.extraction_source,
                r.needs_review,
                r.notes,
                rel_png,
            ]
        )

        # Formats and clickable relative hyperlink to PNG
        ws.cell(row=row_idx, column=9).number_format = "#,##0"
        ws.cell(row=row_idx, column=10).number_format = "#,##0"
        ws.cell(row=row_idx, column=11).number_format = "#,##0"
        ws.cell(row=row_idx, column=12).number_format = "0.0%"
        if rel_png:
            png_cell = ws.cell(row=row_idx, column=18)
            png_cell.hyperlink = rel_png.replace("\\", "/")
            png_cell.style = "Hyperlink"

        if r.needs_review == "Yes":
            for c in range(1, len(headers) + 1):
                ws.cell(row=row_idx, column=c).fill = review_fill
        elif r.pdf_ratio >= 0.70:
            ws.cell(row=row_idx, column=12).fill = pdf_fill

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(rows) + 1}"

    widths = [10, 12, 42, 22, 16, 10, 13, 16, 10, 13, 12, 9, 36, 32, 24, 13, 32, 22]
    for col_idx, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = w

    # Second tab: Entity Assignment Reconciliation
    ws2 = wb.create_sheet("Assignment Summary")
    ws2.append(["Metric", "Count", "Notes"])
    for col_idx in range(1, 4):
        cell = ws2.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font

    total_msp = len(assignment.entity_to_sheet)
    assigned_cnt = sum(s.entity_count for s in assignment.sheets)
    ws2.append(["Total Modelspace Entities", total_msp, "All entities in Modelspace"])
    ws2.append(["Assigned to Detected Sheets", assigned_cnt, f"Across {len(assignment.sheets)} sheets"])
    ws2.append(
        [
            "Multi-Sheet Wrapper Polylines",
            len(assignment.wrapper_handles),
            "Outer framing polylines spanning 2+ sheets (excluded from single-sheet counts)",
        ]
    )
    ws2.append(
        [
            "Unassigned Entities",
            len(assignment.unassigned_handles),
            "Unframed sketches/options outside detected sheet frames (e.g. Elevation / Option 1 / Option 2)",
        ]
    )
    ws2.append(["Reconciled Total", assigned_cnt + len(assignment.wrapper_handles) + len(assignment.unassigned_handles), "Must equal Total Modelspace Entities"])

    if doc is not None and assignment.unassigned_handles:
        ws2.append([])
        ws2.append(["Unassigned Breakdown by Entity Type", "Count", "Layers"])
        type_counts: Counter[str] = Counter()
        type_layers: dict[str, Counter[str]] = {}
        for h in assignment.unassigned_handles:
            ent = doc.entitydb.get(h)
            if ent is None:
                continue
            et = ent.dxftype()
            ly = getattr(ent.dxf, "layer", "0")
            type_counts[et] += 1
            type_layers.setdefault(et, Counter())[ly] += 1
        for et, cnt in type_counts.most_common():
            ly_str = ", ".join(f"{l}:{c}" for l, c in type_layers[et].most_common(4))
            ws2.append([et, cnt, ly_str])

    ws2.column_dimensions["A"].width = 34
    ws2.column_dimensions["B"].width = 14
    ws2.column_dimensions["C"].width = 68

    wb.save(out)
    return out
