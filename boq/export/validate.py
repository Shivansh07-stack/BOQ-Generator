"""Post-export workbook auditor, entity reconciliation validator, and manual trace-table extractor."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openpyxl import load_workbook


@dataclass
class ValidationReport:
    """Result of auditing output/boq.xlsx and output/measurements.json."""

    passed: bool
    checks: list[tuple[str, bool, str]]


def validate_boq_workbook(
    boq_xlsx: str | Path,
    measurements_json: str | Path | None = None,
) -> ValidationReport:
    """Verify required sheets, columns, live formulas, no silently empty data cells, and 100% reconciliation."""
    checks: list[tuple[str, bool, str]] = []
    xlsx_path = Path(boq_xlsx)
    if not xlsx_path.is_file():
        return ValidationReport(False, [("Workbook exists", False, f"Missing file: {xlsx_path}")])

    wb = load_workbook(xlsx_path, data_only=False)
    required_sheets = {"BOQ", "Needs Review", "Traceability", "Sheet Index", "Run Info"}
    missing_sheets = sorted(required_sheets - set(wb.sheetnames))
    checks.append(("Required sheets present", not missing_sheets, f"Sheets={wb.sheetnames}, missing={missing_sheets}"))

    if "BOQ" in wb.sheetnames:
        ws = wb["BOQ"]
        hdrs = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
        req_cols = ["Floor", "Sheet", "Category", "Material Name", "Brand", "Measurement", "Quantity", "Unit", "Price (INR)", "Amount (INR)", "Availability Status"]
        missing_cols = [c for c in req_cols if c not in hdrs]
        checks.append(("Required BOQ columns", not missing_cols, f"Missing={missing_cols}"))
        checks.append(("Frozen header pane", ws.freeze_panes == "A2", f"freeze_panes={ws.freeze_panes}"))

        # Check line rows (rows where col A is an int Sr No)
        line_rows: list[int] = []
        subtotal_rows: list[int] = []
        total_rows: list[int] = []
        bad_formulas: list[str] = []
        bad_mixed_qty: list[str] = []
        empty_data_cells: list[str] = []
        sample_rate_rows = 0
        unpriced_rows = 0

        for r in range(2, ws.max_row + 1):
            sr = ws.cell(row=r, column=1).value
            if isinstance(sr, int):
                line_rows.append(r)
                for col in range(1, 15):
                    v = ws.cell(row=r, column=col).value
                    if v is None or (isinstance(v, str) and not v.strip()):
                        empty_data_cells.append(f"{ws.cell(row=r, column=col).coordinate}")
                amt_val = ws.cell(row=r, column=12).value
                if not (isinstance(amt_val, str) and amt_val.startswith("=")):
                    bad_formulas.append(f"L{r}={amt_val!r}")
                rs_val = str(ws.cell(row=r, column=14).value or "")
                if "SAMPLE RATE" in rs_val:
                    sample_rate_rows += 1
                if str(ws.cell(row=r, column=13).value or "") == "Not found":
                    unpriced_rows += 1
            elif sr == "SUBTOTAL":
                subtotal_rows.append(r)
                amt_val = ws.cell(row=r, column=12).value
                if not (isinstance(amt_val, str) and amt_val.startswith("=SUMIF(")):
                    bad_formulas.append(f"Subtotal L{r}={amt_val!r}")
                qty_val = ws.cell(row=r, column=9).value
                unit_val = str(ws.cell(row=r, column=10).value or "")
                if unit_val == "Mixed" and (isinstance(qty_val, (int, float)) or (isinstance(qty_val, str) and qty_val.startswith("="))):
                    bad_mixed_qty.append(f"Subtotal I{r}={qty_val!r} with Unit=Mixed")
            elif sr == "TOTAL":
                total_rows.append(r)
                amt_val = ws.cell(row=r, column=12).value
                if not (isinstance(amt_val, str) and amt_val.startswith("=SUM(")):
                    bad_formulas.append(f"Total L{r}={amt_val!r}")
                qty_val = ws.cell(row=r, column=9).value
                unit_val = str(ws.cell(row=r, column=10).value or "")
                if unit_val == "Mixed" and (isinstance(qty_val, (int, float)) or (isinstance(qty_val, str) and qty_val.startswith("="))):
                    bad_mixed_qty.append(f"Total I{r}={qty_val!r} with Unit=Mixed")

        checks.append(("BOQ line rows > 0", len(line_rows) > 0, f"{len(line_rows)} rows ({sample_rate_rows} SAMPLE RATE, {unpriced_rows} unpriced)"))
        checks.append(("Live Excel formulas on Amount/Subtotals/Total", not bad_formulas and bool(subtotal_rows) and bool(total_rows), f"subtotals={len(subtotal_rows)}, total={len(total_rows)}, errors={bad_formulas[:5]}"))
        checks.append(("No mixed-unit total quantity", not bad_mixed_qty, f"violations={bad_mixed_qty[:5]}"))
        checks.append(("Zero silently empty BOQ data cells", not empty_data_cells, f"empty_cells={empty_data_cells[:8]}"))

    if "Needs Review" in wb.sheetnames:
        ws_r = wb["Needs Review"]
        empty_rev: list[str] = []
        for r in range(2, ws_r.max_row + 1):
            for c in range(1, ws_r.max_column + 1):
                v = ws_r.cell(row=r, column=c).value
                if v is None or (isinstance(v, str) and not v.strip()):
                    empty_rev.append(ws_r.cell(row=r, column=c).coordinate)
        checks.append(("Needs Review populated without empty cells", ws_r.max_row >= 2 and not empty_rev, f"rows={ws_r.max_row - 1}, empty={empty_rev[:5]}"))

    if "Traceability" in wb.sheetnames and "BOQ" in wb.sheetnames:
        ws_t = wb["Traceability"]
        checks.append(("Traceability row count matches BOQ", (ws_t.max_row - 1) == len(line_rows), f"trace_rows={ws_t.max_row - 1} vs boq_rows={len(line_rows)}"))

    if measurements_json and Path(measurements_json).is_file():
        mdata = json.loads(Path(measurements_json).read_text(encoding="utf-8"))
        recs = mdata.get("reconciliations", [])
        bad_rec = [r["sheet_id"] for r in recs if int(r.get("unaccounted_count", 0)) != 0]
        checks.append(("100% Entity Reconciliation (unaccounted=0)", bool(recs) and not bad_rec, f"sheets={len(recs)}, non_zero={bad_rec}"))

    wb.close()
    passed = all(ok for _, ok, _ in checks)
    return ValidationReport(passed=passed, checks=checks)


def sample_traceability_rows(boq_xlsx: str | Path, limit: int = 10) -> list[dict[str, Any]]:
    """Extract diverse traceable rows across disciplines/floors for manual CAD verification."""
    wb = load_workbook(boq_xlsx, read_only=True, data_only=False)
    ws_b = wb["BOQ"]
    ws_t = wb["Traceability"]

    boq_by_sr: dict[int, dict[str, Any]] = {}
    for row in ws_b.iter_rows(min_row=2, values_only=True):
        if isinstance(row[0], int):
            boq_by_sr[row[0]] = {
                "sr_no": row[0],
                "floor": row[1],
                "sheet": row[2],
                "category": row[3],
                "material_name": row[4],
                "spec": row[5],
                "quantity": row[8],
                "unit": row[9],
                "price_inr": row[10],
            }

    all_trace: list[dict[str, Any]] = []
    for row in ws_t.iter_rows(min_row=2, values_only=True):
        sr = row[0]
        if isinstance(sr, int) and sr in boq_by_sr:
            rec = dict(boq_by_sr[sr])
            rec["block"] = row[7]
            rec["working"] = row[10]
            rec["handles"] = str(row[12] or "")
            rec["source"] = row[13]
            all_trace.append(rec)
    wb.close()

    # Pick diverse sample spanning Doors & Windows, Electrical, and Plumbing & Sanitary across floors
    selected: list[dict[str, Any]] = []
    seen_slots: set[tuple[str, str]] = set()
    for rec in all_trace:
        key = (rec["category"], rec["sheet"])
        if key not in seen_slots:
            selected.append(rec)
            seen_slots.add(key)
        if len(selected) >= limit:
            break
    for rec in all_trace:
        if len(selected) >= limit:
            break
        if rec not in selected:
            selected.append(rec)
    return selected[:limit]


if __name__ == "__main__":
    rep = validate_boq_workbook("output/boq.xlsx", "output/measurements.json")
    for name, ok, detail in rep.checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    print("\n--- 10 Sample Traceable BOQ Rows ---")
    for r in sample_traceability_rows("output/boq.xlsx", 10):
        h_short = r["handles"] if len(r["handles"]) <= 95 else r["handles"][:92] + "..."
        q = float(r["quantity"])
        qty_str = f"{int(q)}" if q.is_integer() else f"{q:.2f}"
        print(f"Sr#{r['sr_no']:2d} | {r['floor']:12s} | {r['sheet']} | {r['category']:19s} | {r['material_name']:32s} | {qty_str:>6s} {r['unit']:3s} | blk={r['block']} | handles={h_short}")
    raise SystemExit(0 if rep.passed else 1)

