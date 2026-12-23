"""Excel BOQ workbook exporter with live formulas, subtotals, Needs Review, Traceability, Sheet Index, and Run Info."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


_HEADER_FILL = PatternFill("solid", fgColor="1F4E78")
_HEADER_FONT = Font(bold=True, color="FFFFFF", size=11)
_SUBHEADER_FILL = PatternFill("solid", fgColor="D9E1F2")
_SUBHEADER_FONT = Font(bold=True, color="1F4E78", size=11)
_GRAND_FILL = PatternFill("solid", fgColor="B4C6E7")
_GRAND_FONT = Font(bold=True, color="000000", size=11)
_UNPRICED_FILL = PatternFill("solid", fgColor="FFF2CC")
_WARN_FILL = PatternFill("solid", fgColor="FCE4D6")
_ZEBRA_FILL = PatternFill("solid", fgColor="F9FAFC")
_THIN_BORDER = Border(
    left=Side(style="thin", color="D9D9D9"),
    right=Side(style="thin", color="D9D9D9"),
    top=Side(style="thin", color="D9D9D9"),
    bottom=Side(style="thin", color="D9D9D9"),
)


def _ne(val: Any, fallback: str = "N/A") -> Any:
    """Guarantee no cell is silently empty; unknown/blank strings state why or 'N/A'."""
    if val is None:
        return fallback
    if isinstance(val, str) and not val.strip():
        return fallback
    return val


def _style_header_row(ws: Any, row_idx: int, num_cols: int) -> None:
    ws.row_dimensions[row_idx].height = 24
    for col in range(1, num_cols + 1):
        c = ws.cell(row=row_idx, column=col)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = _THIN_BORDER


def _auto_fit_columns(ws: Any, *, max_width: int = 52, min_width: int = 10, fixed: dict[int, int] | None = None) -> None:
    fixed = fixed or {}
    for col_idx in range(1, ws.max_column + 1):
        col_letter = get_column_letter(col_idx)
        if col_idx in fixed:
            ws.column_dimensions[col_letter].width = fixed[col_idx]
            continue
        best = min_width
        for r in range(1, ws.max_row + 1):
            val = ws.cell(row=r, column=col_idx).value
            if val is None:
                continue
            s = str(val)
            if s.startswith("="):
                best = max(best, 16)
            else:
                line_max = max((len(part) for part in s.splitlines()), default=0)
                best = max(best, min(max_width, line_max + 3))
        ws.column_dimensions[col_letter].width = best


def export_boq_workbook(
    output_xlsx: str | Path,
    *,
    priced_rows: list[Any],
    measurement_report: Any,
    classifications: dict[str, Any],
    run_metadata: dict[str, Any],
    sheet_index_xlsx: str | Path | None = None,
) -> Path:
    """Write complete 5-sheet Excel BOQ workbook cleanly with live formulas."""
    wb = Workbook()

    # ------------------------------------------------------------------
    # Sheet 1: BOQ
    # ------------------------------------------------------------------
    ws_boq = wb.active
    ws_boq.title = "BOQ"

    boq_headers = [
        "Sr No",              # A
        "Floor",              # B
        "Sheet",              # C
        "Category",           # D
        "Material Name",      # E
        "Spec",               # F
        "Brand",              # G
        "Measurement",        # H
        "Quantity",           # I
        "Unit",               # J
        "Price (INR)",        # K
        "Amount (INR)",       # L (live formula)
        "Availability Status",# M
        "Rate Source",        # N
    ]
    ws_boq.append(boq_headers)
    _style_header_row(ws_boq, 1, len(boq_headers))

    unpriced_count = 0
    categories_seen: list[str] = []
    for row_offset, r in enumerate(priced_rows, start=2):
        if r.category not in categories_seen:
            categories_seen.append(r.category)
        is_unpriced = r.unit_price_inr is None
        if is_unpriced:
            unpriced_count += 1

        price_cell_val: Any = round(float(r.unit_price_inr), 2) if not is_unpriced else "Not priced (rate not found)"
        amount_formula = f'=IF(ISNUMBER(K{row_offset}),I{row_offset}*K{row_offset},"Unpriced (no rate)")'

        ws_boq.append(
            [
                r.sr_no,
                _ne(r.floor),
                _ne(r.sheet_id),
                _ne(r.category),
                _ne(r.material_name),
                _ne(r.spec, "Standard as per drawing"),
                _ne(r.brand, "Not specified"),
                _ne(r.measurement),
                float(r.quantity),
                _ne(r.unit),
                price_cell_val,
                amount_formula,
                _ne(r.availability_status, "Not found"),
                _ne(r.rate_source, "N/A"),
            ]
        )

        fill = _UNPRICED_FILL if is_unpriced else (_ZEBRA_FILL if row_offset % 2 == 1 else PatternFill(fill_type=None))
        for col_idx in range(1, len(boq_headers) + 1):
            c = ws_boq.cell(row=row_offset, column=col_idx)
            c.border = _THIN_BORDER
            if fill.fill_type:
                c.fill = fill
            c.alignment = Alignment(
                horizontal="right" if col_idx in (9, 11, 12) else ("center" if col_idx in (1, 3, 10) else "left"),
                vertical="center",
                wrap_text=True,
            )
        ws_boq.cell(row=row_offset, column=9).number_format = "#,##0.##"
        if not is_unpriced:
            ws_boq.cell(row=row_offset, column=11).number_format = "#,##0.00"
        ws_boq.cell(row=row_offset, column=12).number_format = "#,##0.00"

    last_item_row = max(2, 1 + len(priced_rows))
    ws_boq.auto_filter.ref = f"A1:N{last_item_row}"
    ws_boq.freeze_panes = "A2"

    # Summary block below item rows (live SUMIF / COUNTIFS formulas)
    summary_start = last_item_row + 2
    ws_boq.cell(row=summary_start, column=1, value="SUMMARY").font = _SUBHEADER_FONT
    ws_boq.cell(row=summary_start, column=4, value="Category Subtotals & Grand Total").font = _SUBHEADER_FONT
    ws_boq.cell(row=summary_start, column=8, value="Formula / Notes").font = _SUBHEADER_FONT
    ws_boq.cell(row=summary_start, column=9, value="Total Qty").font = _SUBHEADER_FONT
    ws_boq.cell(row=summary_start, column=12, value="Subtotal Amount (INR)").font = _SUBHEADER_FONT
    ws_boq.cell(row=summary_start, column=13, value="Unpriced Rows").font = _SUBHEADER_FONT
    for col in range(1, len(boq_headers) + 1):
        c = ws_boq.cell(row=summary_start, column=col)
        c.fill = _SUBHEADER_FILL
        c.border = _THIN_BORDER

    sub_first = summary_start + 1
    cur_r = sub_first
    for cat in categories_seen:
        cat_units = {_ne(r.unit) for r in priced_rows if r.category == cat}
        if len(cat_units) == 1:
            cat_unit = next(iter(cat_units))
            cat_qty_val: Any = f'=SUMIF($D$2:$D${last_item_row},D{cur_r},$I$2:$I${last_item_row})'
        else:
            cat_unit = "Mixed"
            cat_qty_val = "N/A (Mixed units)"

        ws_boq.cell(row=cur_r, column=1, value="SUBTOTAL")
        ws_boq.cell(row=cur_r, column=2, value="All Floors")
        ws_boq.cell(row=cur_r, column=3, value="All Sheets")
        ws_boq.cell(row=cur_r, column=4, value=cat)
        ws_boq.cell(row=cur_r, column=5, value=f"{cat} Category Subtotal (live SUMIF)")
        ws_boq.cell(row=cur_r, column=6, value="Category Summary")
        ws_boq.cell(row=cur_r, column=7, value="Various (Assumed / Sample)")
        ws_boq.cell(row=cur_r, column=8, value="Live Excel SUMIF over BOQ line rows")
        ws_boq.cell(row=cur_r, column=9, value=cat_qty_val)
        ws_boq.cell(row=cur_r, column=10, value=cat_unit)
        ws_boq.cell(row=cur_r, column=11, value="N/A (Subtotal)")
        ws_boq.cell(row=cur_r, column=12, value=f'=SUMIF($D$2:$D${last_item_row},D{cur_r},$L$2:$L${last_item_row})')
        ws_boq.cell(row=cur_r, column=13, value=f'=COUNTIFS($D$2:$D${last_item_row},D{cur_r},$M$2:$M${last_item_row},"Not found")')
        ws_boq.cell(row=cur_r, column=14, value="SAMPLE RATE (Mix)")
        for col in range(1, len(boq_headers) + 1):
            c = ws_boq.cell(row=cur_r, column=col)
            c.font = Font(bold=True)
            c.border = _THIN_BORDER
        if cat_unit != "Mixed":
            ws_boq.cell(row=cur_r, column=9).number_format = "#,##0.##"
        ws_boq.cell(row=cur_r, column=12).number_format = "#,##0.00"
        ws_boq.cell(row=cur_r, column=13).number_format = "0"
        cur_r += 1
    sub_last = max(sub_first, cur_r - 1)

    # Grand Total row (never sum incompatible units into a meaningless Total Qty)
    gt_row = cur_r
    all_units = {_ne(r.unit) for r in priced_rows}
    if len(all_units) == 1:
        gt_unit = next(iter(all_units))
        gt_qty_val: Any = f"=SUM(I{sub_first}:I{sub_last})"
    else:
        gt_unit = "Mixed"
        gt_qty_val = "N/A (Mixed units)"
    excl_note = (
        f"Excludes {unpriced_count} unpriced row(s) ('Not found'); brand, rate, and availability are sample/assumed"
        if unpriced_count
        else "Excludes 0 unpriced rows (all measured items matched); brand, rate, and availability are sample/assumed"
    )
    ws_boq.cell(row=gt_row, column=1, value="TOTAL")
    ws_boq.cell(row=gt_row, column=2, value="All Floors")
    ws_boq.cell(row=gt_row, column=3, value="All Sheets")
    ws_boq.cell(row=gt_row, column=4, value="ALL CATEGORIES")
    ws_boq.cell(row=gt_row, column=5, value="GRAND TOTAL (INR)")
    ws_boq.cell(row=gt_row, column=6, value="Workbook Total")
    ws_boq.cell(row=gt_row, column=7, value="Various (Assumed / Sample)")
    ws_boq.cell(row=gt_row, column=8, value=excl_note)
    ws_boq.cell(row=gt_row, column=9, value=gt_qty_val)
    ws_boq.cell(row=gt_row, column=10, value=gt_unit)
    ws_boq.cell(row=gt_row, column=11, value="N/A (Total)")
    ws_boq.cell(row=gt_row, column=12, value=f"=SUM(L{sub_first}:L{sub_last})")
    ws_boq.cell(row=gt_row, column=13, value=f"=SUM(M{sub_first}:M{sub_last})")
    ws_boq.cell(row=gt_row, column=14, value="SAMPLE RATE (Est.)")
    for col in range(1, len(boq_headers) + 1):
        c = ws_boq.cell(row=gt_row, column=col)
        c.fill = _GRAND_FILL
        c.font = _GRAND_FONT
        c.border = _THIN_BORDER
    if gt_unit != "Mixed":
        ws_boq.cell(row=gt_row, column=9).number_format = "#,##0.##"
    ws_boq.cell(row=gt_row, column=12).number_format = "#,##0.00"
    ws_boq.cell(row=gt_row, column=13).number_format = "0"

    _auto_fit_columns(
        ws_boq,
        fixed={1: 9, 2: 14, 3: 8, 4: 21, 5: 36, 6: 34, 7: 26, 8: 48, 9: 18, 10: 7, 11: 22, 12: 24, 13: 24, 14: 26},
    )

    # ------------------------------------------------------------------
    # Sheet 2: Needs Review
    # ------------------------------------------------------------------
    ws_rev = wb.create_sheet("Needs Review")
    rev_headers = [
        "Sr No",
        "Floor",
        "Sheet",
        "Slot / Scope",
        "Item",
        "Reason",
        "CAD Handles",
        "Classifier Source / Confidence",
        "Sheet Image Path",
        "Symbol Crop Image Path",
    ]
    ws_rev.append(rev_headers)
    _style_header_row(ws_rev, 1, len(rev_headers))

    rev_sr = 1
    # 2a. Measurement / drawing anomalies (missing sheets, exploded pipes/wiring, mismatches, duplicates, excluded scopes)
    for nr in measurement_report.needs_review:
        handles_str = ", ".join(nr.handles[:25]) + (f" ... ({len(nr.handles)} total)" if len(nr.handles) > 25 else "") if nr.handles else "None (sheet-level / missing check)"
        sheet_img = f"output/sheets/{nr.sheet_id}.png" if nr.sheet_id not in ("N/A", "OUTSIDE_SHEETS", "") else "N/A"
        ws_rev.append(
            [
                rev_sr,
                _ne(nr.floor),
                _ne(nr.sheet_id),
                _ne(nr.slot),
                _ne(nr.item),
                _ne(nr.reason),
                handles_str,
                "Rule / Geometry Audit",
                sheet_img,
                "N/A",
            ]
        )
        for col in range(1, len(rev_headers) + 1):
            c = ws_rev.cell(row=rev_sr + 1, column=col)
            c.fill = _WARN_FILL
            c.border = _THIN_BORDER
            c.alignment = Alignment(vertical="center", wrap_text=True)
        rev_sr += 1

    # 2b. Classification uncertainties (low confidence, missing evidence, mismatch, non-material)
    for it in measurement_report.items:
        cls = classifications.get(it.item_id)
        if cls and cls.needs_review:
            handles_str = ", ".join(it.handles[:20]) + (" ..." if len(it.handles) > 20 else "") if it.handles else "None"
            ws_rev.append(
                [
                    rev_sr,
                    _ne(it.floor),
                    _ne(it.sheet_id),
                    _ne(it.slot),
                    f"{it.resolved_name} -> {cls.material_name}",
                    _ne(cls.review_reason),
                    handles_str,
                    f"{cls.source} (conf={cls.confidence:.2f})",
                    _ne(cls.sheet_image_path, "N/A"),
                    _ne(cls.symbol_crop_path, "N/A"),
                ]
            )
            for col in range(1, len(rev_headers) + 1):
                c = ws_rev.cell(row=rev_sr + 1, column=col)
                c.fill = _UNPRICED_FILL
                c.border = _THIN_BORDER
                c.alignment = Alignment(vertical="center", wrap_text=True)
            rev_sr += 1

    # 2c. Also note unpriced BOQ rows if any
    for r in priced_rows:
        if r.unit_price_inr is None:
            ws_rev.append(
                [
                    rev_sr,
                    _ne(r.floor),
                    _ne(r.sheet_id),
                    _ne(r.slot),
                    f"BOQ #{r.sr_no}: {r.material_name}",
                    "No matching unit price found in rate_master.xlsx ('Not found')",
                    ", ".join(r.handles[:20]) if r.handles else "None",
                    f"{r.cls_source} (conf={r.confidence:.2f})",
                    f"output/sheets/{r.sheet_id}.png",
                    "N/A",
                ]
            )
            for col in range(1, len(rev_headers) + 1):
                c = ws_rev.cell(row=rev_sr + 1, column=col)
                c.fill = _UNPRICED_FILL
                c.border = _THIN_BORDER
                c.alignment = Alignment(vertical="center", wrap_text=True)
            rev_sr += 1

    ws_rev.freeze_panes = "A2"
    ws_rev.auto_filter.ref = f"A1:J{max(2, ws_rev.max_row)}"
    _auto_fit_columns(ws_rev, fixed={1: 7, 2: 14, 3: 14, 4: 18, 5: 38, 6: 48, 7: 34, 8: 22, 9: 28, 10: 28})

    # ------------------------------------------------------------------
    # Sheet 3: Traceability
    # ------------------------------------------------------------------
    ws_tr = wb.create_sheet("Traceability")
    tr_headers = [
        "BOQ Sr No",
        "Item ID",
        "Floor",
        "Sheet",
        "Slot",
        "Category",
        "Material Name",
        "Block / Symbol",
        "Layer",
        "Measurement Kind",
        "Working",
        "CAD Entity Count",
        "Entity Handles",
        "Classifier Source",
        "Confidence",
        "Evidence",
    ]
    ws_tr.append(tr_headers)
    _style_header_row(ws_tr, 1, len(tr_headers))

    for idx, r in enumerate(priced_rows, start=2):
        h_joined = ", ".join(r.handles) if r.handles else "None"
        if len(h_joined) > 30000:
            h_joined = h_joined[:29950] + " ...[truncated for Excel cell limit]"
        ws_tr.append(
            [
                r.sr_no,
                _ne(r.item_id),
                _ne(r.floor),
                _ne(r.sheet_id),
                _ne(r.slot),
                _ne(r.category),
                _ne(r.material_name),
                _ne(r.block_name),
                _ne(r.layer),
                _ne(r.measurement_kind),
                _ne(r.measurement),
                len(r.handles),
                h_joined,
                _ne(r.cls_source),
                round(float(r.confidence), 2),
                _ne(r.evidence),
            ]
        )
        for col in range(1, len(tr_headers) + 1):
            c = ws_tr.cell(row=idx, column=col)
            c.border = _THIN_BORDER
            c.alignment = Alignment(vertical="center", wrap_text=True)

    ws_tr.freeze_panes = "A2"
    ws_tr.auto_filter.ref = f"A1:P{max(2, ws_tr.max_row)}"
    _auto_fit_columns(
        ws_tr,
        fixed={1: 10, 2: 34, 3: 14, 4: 8, 5: 12, 6: 20, 7: 34, 8: 28, 9: 14, 10: 18, 11: 42, 12: 14, 13: 55, 14: 14, 15: 11, 16: 44},
    )

    # ------------------------------------------------------------------
    # Sheet 4: Sheet Index
    # ------------------------------------------------------------------
    ws_idx = wb.create_sheet("Sheet Index")
    if sheet_index_xlsx and Path(sheet_index_xlsx).is_file():
        idx_wb = load_workbook(sheet_index_xlsx, read_only=True, data_only=True)
        src_ws = idx_wb.active
        for r_i, row_vals in enumerate(src_ws.iter_rows(values_only=True), start=1):
            ws_idx.append([_ne(v) if r_i > 1 else v for v in row_vals])
        idx_wb.close()
        if ws_idx.max_row >= 1:
            _style_header_row(ws_idx, 1, ws_idx.max_column)
            ws_idx.freeze_panes = "A2"
            ws_idx.auto_filter.ref = f"A1:{get_column_letter(ws_idx.max_column)}{ws_idx.max_row}"
            _auto_fit_columns(ws_idx, max_width=40)
    else:
        ws_idx.append(["Sheet Index Status"])
        ws_idx.append(["sheet_index.xlsx not provided in this run (synthetic test or single-sheet input)"])
        _style_header_row(ws_idx, 1, 1)
        _auto_fit_columns(ws_idx)

    # ------------------------------------------------------------------
    # Sheet 5: Run Info
    # ------------------------------------------------------------------
    ws_info = wb.create_sheet("Run Info")
    ws_info.append(["Parameter", "Value", "Notes / Verification"])
    _style_header_row(ws_info, 1, 3)

    uc = measurement_report.unit_check
    info_rows = [
        ("Run Timestamp (UTC/Local)", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "Automated Step 4 BOQ export"),
        ("Source DWG / DXF File", _ne(run_metadata.get("input_file")), f"Converted DXF: {_ne(run_metadata.get('dxf_file'))}"),
        ("DXF Version & Drawing Units", f"{_ne(run_metadata.get('dxf_version', 'AC1032'))} | $INSUNITS={uc.insunits} ({uc.unit_name})", uc.note),
        ("Local LLM Model", _ne(run_metadata.get("llm_model")), _ne(run_metadata.get("llm_notes"), "All unique non-overridden items classified on CUDA GPU or disk cache")),
        ("Rate Master Source", _ne(run_metadata.get("rate_master_path")), "Invented rates explicitly marked 'SAMPLE RATE' in rate_master.xlsx"),
        ("BOQ Line Summary", f"{len(priced_rows)} BOQ rows ({unpriced_count} unpriced)", "Core Rule: code measures, local LLM classifies, rate_master prices"),
        ("Excluded Scopes", "; ".join(nr.item for nr in measurement_report.needs_review if nr.slot == "excluded_scope") or "None", "See Needs Review sheet for detailed reasons"),
    ]
    for k, v, n in info_rows:
        ws_info.append([k, v, n])

    # Overlay coincidence sub-table
    ws_info.append(["", "", ""])
    ws_info.append(["Overlay Check", "Result Status", "Alignment & Coincident Point Audit"])
    _style_header_row(ws_info, ws_info.max_row, 3)
    if measurement_report.overlay_checks:
        for ov in measurement_report.overlay_checks:
            ws_info.append(
                [
                    f"{ov.get('overlay_sheet_id')} ({ov.get('target_block')}) vs {ov.get('base_sheet_id')} ({ov.get('base_compare_block')})",
                    ov.get("status", "N/A"),
                    f"anchor_residual={ov.get('max_anchor_residual_in')} in, min_dist={ov.get('min_distance_in')} in, coincident={ov.get('coincident')}",
                ]
            )
    else:
        ws_info.append(["Overlay Checks", "N/A", "No overlay pairs configured for this run"])

    # Opening cross-check sub-table
    ws_info.append(["", "", ""])
    ws_info.append(["Floor / Sheet / Opening Slot", "Blocks vs Tags", "Audit Note"])
    _style_header_row(ws_info, ws_info.max_row, 3)
    for chk in measurement_report.opening_checks:
        ws_info.append(
            [
                f"{chk.floor} | {chk.sheet_id} (tags: {chk.cross_check_sheet}) | {chk.slot}",
                f"{chk.block_count} blocks vs {chk.unique_tag_count} unique tags (diff={chk.mismatch})",
                f"Tags={chk.tag_breakdown}; {chk.note}",
            ]
        )

    # Switchboard summary sub-table
    if measurement_report.switchboard_summaries:
        ws_info.append(["", "", ""])
        ws_info.append(["Switchboard Audit (Floor / Sheet)", "Unique Switchboards (INSERT + MTEXT)", "Modular Enclosures & Component Totals"])
        _style_header_row(ws_info, ws_info.max_row, 3)
        for sb in measurement_report.switchboard_summaries:
            ws_info.append(
                [
                    f"{sb['floor']} | {sb['sheet_id']}",
                    f"{sb['total_unique_boards']} unique boards ({sb['insert_boards']} INSERT + {sb['free_callout_boards']} free MTEXT)",
                    f"MSBs={sb['msb_totals']} | Components={sb['component_totals']}",
                ]
            )

    # Entity reconciliation sub-table
    ws_info.append(["", "", ""])
    ws_info.append(["Sheet Entity Reconciliation", "Counted / Annotation / Excluded / Unaccounted", "Exclusion Breakdown"])
    _style_header_row(ws_info, ws_info.max_row, 3)
    for rec in measurement_report.reconciliations:
        top_reasons = ", ".join(f"{k}: {v}" for k, v in sorted(rec.exclusion_breakdown.items(), key=lambda x: -x[1])[:5])
        ws_info.append(
            [
                f"{rec.sheet_id} ({rec.floor} / {rec.slot}) — Total={rec.total_entities}",
                f"counted={rec.counted_count}, annotation={rec.annotation_count}, excluded={rec.excluded_count}, unaccounted={rec.unaccounted_count}",
                top_reasons or "None",
            ]
        )

    ws_info.freeze_panes = "A2"
    _auto_fit_columns(ws_info, fixed={1: 42, 2: 46, 3: 74})

    out_path = Path(output_xlsx)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(out_path))
    return out_path
