"""CLI entrypoint for the Sheet-First Automated DWG/DXF -> BOQ pipeline."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


def load_config(config_path: str | Path) -> dict[str, Any]:
    """Load YAML pipeline configuration."""
    path = Path(config_path)
    if not path.is_file():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def run_step1_convert_and_profile(
    input_file: str | Path,
    config: dict[str, Any],
    *,
    output_dir: str | Path | None = None,
    reuse_dxf: bool = False,
    skip_profile_if_exists: bool = False,
) -> tuple[Path, Path]:
    """Step 1: Convert DWG -> DXF via ODA File Converter and generate output/profile.md."""
    from cad.convert import convert_dwg_to_dxf
    from cad.profile_dwg import write_profile_report
    conv_cfg = config.get("conversion", {})
    out_cfg = config.get("output", {})
    resolved_out_dir = Path(output_dir or out_cfg.get("dir", "output"))
    resolved_out_dir.mkdir(parents=True, exist_ok=True)

    src = Path(input_file)
    target_dxf = resolved_out_dir / f"{src.stem}.dxf"
    if reuse_dxf and target_dxf.is_file() and target_dxf.stat().st_size > 0:
        dxf_path = target_dxf.resolve()
        conv_meta = {
            "source_path": str(src),
            "output_dxf_path": str(dxf_path),
            "converter": "reused existing converted DXF",
            "detected_dwg_version": "AC1032",
        }
    else:
        dxf_path, conv_meta = convert_dwg_to_dxf(
            src,
            target_dxf,
            dxf_version=conv_cfg.get("target_dxf_version", "R2018"),
            audit=bool(conv_cfg.get("audit_on_convert", True)),
            replace=True,
            odafc_path=conv_cfg.get("odafc_path"),
        )

    profile_path = resolved_out_dir / "profile.md"
    if reuse_dxf and skip_profile_if_exists and profile_path.is_file() and profile_path.stat().st_size > 0:
        print(f"[Step 1] Reusing DXF & profile: {dxf_path} | {profile_path}")
        return dxf_path, profile_path

    profile, saved_md = write_profile_report(
        dxf_path,
        profile_path,
        source_path=src,
        conversion_meta=conv_meta,
    )

    print(f"[Step 1] DXF: {dxf_path}")
    print(f"[Step 1] Profile: {saved_md}")
    print(
        f"[Step 1] Version: {profile.dxf_version} | $INSUNITS: {profile.insunits_name} | "
        f"Layers: {len(profile.layers)} | Model entities: {sum(c for _, c in profile.model_entity_types)}"
    )
    return dxf_path, saved_md


def run_steps2_and_3_index(
    dxf_path: str | Path,
    config: dict[str, Any],
    *,
    output_dir: str | Path | None = None,
    skip_render: bool = False,
) -> Path:
    """Steps 2 & 3: Detect sheets, assign entities, render PNGs, and build output/sheet_index.xlsx."""
    import ezdxf
    from cad.sheet_index import build_sheet_index, export_sheet_index_excel
    from cad.sheets import (
        assign_entities_to_sheets,
        detect_sheets,
        render_sheets_to_png,
        save_sheet_assignment_cache,
    )
    out_cfg = config.get("output", {})
    sheet_cfg = config.get("sheets", {})
    resolved_out_dir = Path(output_dir or out_cfg.get("dir", "output"))
    sheets_png_dir = resolved_out_dir / "sheets"

    doc = ezdxf.readfile(str(dxf_path))
    sheets = detect_sheets(
        doc,
        min_frame_width=float(sheet_cfg.get("min_frame_width", 250.0)),
        max_frame_width=float(sheet_cfg.get("max_frame_width", 2500.0)),
        min_frame_height=float(sheet_cfg.get("min_frame_height", 400.0)),
        max_frame_height=float(sheet_cfg.get("max_frame_height", 2500.0)),
        title_strip_margin=float(sheet_cfg.get("title_strip_margin", 150.0)),
    )
    assignment = assign_entities_to_sheets(
        doc,
        sheets,
        snap_margin=float(sheet_cfg.get("entity_snap_margin", 25.0)),
    )
    print(
        f"[Step 2] Detected {len(sheets)} sheets | Assigned {len(assignment.entity_to_sheet)} entities "
        f"(unassigned={len(assignment.unassigned_handles)}, wrappers={len(assignment.wrapper_handles)})"
    )

    if skip_render:
        sheets_png_dir.mkdir(parents=True, exist_ok=True)
        for sheet in sheets:
            existing_png = sheets_png_dir / f"{sheet.sheet_id}.png"
            if existing_png.is_file():
                sheet.png_path = str(existing_png.resolve())
        print(f"[Step 2] Reused existing sheet PNGs in: {sheets_png_dir}")
    else:
        render_sheets_to_png(
            doc,
            assignment,
            sheets_png_dir,
            dpi=int(sheet_cfg.get("render_dpi", 150)),
            show_off_text_layers=list(sheet_cfg.get("show_off_text_layers_in_png", ["TEXT", "TXT"])),
        )
        print(f"[Step 2] Rendered {len(sheets)} sheet PNGs to: {sheets_png_dir}")

    cache_dir = Path(out_cfg.get("cache_dir", "cache"))
    save_sheet_assignment_cache(assignment, cache_dir / "sheet_assignment.json")

    rows = build_sheet_index(assignment, config=config)
    excel_path = export_sheet_index_excel(
        rows,
        assignment,
        resolved_out_dir / "sheet_index.xlsx",
        doc=doc,
    )
    review_cnt = sum(1 for r in rows if r.needs_review == "Yes")
    print(f"[Step 3] Saved sheet index: {excel_path} ({len(rows)} sheets, {review_cnt} flagged for review)")
    return excel_path


def run_step4_extract_and_measure(
    dxf_path: str | Path,
    config: dict,
    *,
    output_dir: str | Path | None = None,
) -> Path:
    """Step 2 (Measurement): Extract approved sheets, verify units, and measure quantities."""
    import dataclasses
    import json
    import ezdxf
    from openpyxl import load_workbook
    from cad.extract import extract_approved_sheets
    from measure import measure_approved_sheets
    from cad.sheets import assign_entities_to_sheets, detect_sheets

    out_dir = Path(output_dir or dxf_path.parent)
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.readfile(str(dxf_path))

    sheets_cfg = config.get("sheets", {})
    sheets = detect_sheets(
        doc,
        min_frame_width=float(sheets_cfg.get("min_frame_width", 250.0)),
        max_frame_width=float(sheets_cfg.get("max_frame_width", 2500.0)),
        min_frame_height=float(sheets_cfg.get("min_frame_height", 400.0)),
        max_frame_height=float(sheets_cfg.get("max_frame_height", 2500.0)),
        title_strip_margin=float(sheets_cfg.get("title_strip_margin", 150.0)),
    )
    assignment = assign_entities_to_sheets(
        doc, sheets, snap_margin=float(sheets_cfg.get("entity_snap_margin", 25.0))
    )

    sheet_titles: dict[str, str] = {}
    idx_xlsx = out_dir / "sheet_index.xlsx"
    if idx_xlsx.exists():
        wb = load_workbook(idx_xlsx, read_only=True, data_only=True)
        ws = wb.active
        for row in ws.iter_rows(min_row=2, values_only=True):
            if row and row[0]:
                sheet_titles[str(row[0])] = str(row[3] or "")
        wb.close()

    extraction = extract_approved_sheets(doc, assignment, sheets, config, sheet_titles=sheet_titles)
    report = measure_approved_sheets(doc, assignment, sheets, extraction, config)

    # Print clear summary for verification
    print(f"\n[Measure] Unit check [{report.unit_check.status}]: {report.unit_check.note}")
    for ov in report.overlay_checks:
        print(
            f"[Measure] Overlay {ov['overlay_sheet_id']}({ov.get('target_block')}) vs "
            f"{ov['base_sheet_id']}({ov.get('base_compare_block')}): status={ov['status']}, "
            f"anchor_err={ov.get('max_anchor_residual_in')}\", min_dist={ov.get('min_distance_in')}\", "
            f"coincident={ov.get('coincident')}"
        )
    print(f"\n[Measure] Measured items ({len(report.items)} rows):")
    for it in report.items:
        print(f"  {it.floor:13s} | {it.sheet_id} | {it.slot:11s} | {it.resolved_name:38s} | {int(it.quantity) if it.quantity.is_integer() else it.quantity:6} {it.unit:3s} | {it.working}")
    print(f"\n[Measure] Needs Review items ({len(report.needs_review)} rows):")
    for nr in report.needs_review:
        print(f"  {nr.floor:13s} | {nr.sheet_id:3s} | {nr.slot:11s} | {nr.item:45s} | {nr.reason}")
    print("\n[Measure] Sheet Entity Reconciliation:")
    for rec in report.reconciliations:
        print(
            f"  {rec.sheet_id} ({rec.floor} / {rec.slot}): total={rec.total_entities}, "
            f"counted={rec.counted_count}, annotation={rec.annotation_count}, "
            f"excluded={rec.excluded_count}, unaccounted={rec.unaccounted_count}"
        )

    out_json = out_dir / "measurements.json"
    out_json.write_text(json.dumps(dataclasses.asdict(report), indent=2), encoding="utf-8")
    print(f"\n[Measure] Saved measurements JSON: {out_json}")
    return out_json


def run_step5_classify(
    dxf_path: str | Path | None,
    config: dict,
    *,
    config_path: str | Path = "config.yaml",
    output_dir: str | Path | None = None,
    overrides_path: str | Path = "overrides.yaml",
) -> Path:
    """Step 3 (Classify): Classify unique measured items via overrides + isolated CUDA LLM worker."""
    import dataclasses
    import gc
    import json
    import subprocess
    import sys
    from types import SimpleNamespace
    from llm.classify import ClassifiedItemRecord, _render_symbol_crop
    import re as _re

    out_dir = Path(output_dir or (Path(dxf_path).parent if dxf_path else config.get("output", {}).get("dir", "output")))
    meas_path = out_dir / "measurements.json"
    if not meas_path.exists():
        raise FileNotFoundError(f"Measurements JSON not found at {meas_path}. Run --step measure first.")

    out_cls = out_dir / "classified.json"
    cmd = [
        sys.executable,
        "-u",
        "-m",
        "llm.classify",
        "--config",
        str(Path(config_path).resolve()),
        "--overrides",
        str(Path(overrides_path).resolve()),
        "--output-dir",
        str(out_dir.resolve()),
        "--batch-in",
        str(meas_path.resolve()),
        "--batch-out",
        str(out_cls.resolve()),
    ]
    subprocess.run(cmd, cwd=str(Path(__file__).resolve().parent), check=True)

    meas_data = json.loads(meas_path.read_text(encoding="utf-8"))
    item_objs = [SimpleNamespace(**row) for row in meas_data.get("items", [])]
    cls_raw = json.loads(out_cls.read_text(encoding="utf-8"))
    classified = {k: ClassifiedItemRecord(**v) for k, v in cls_raw.items()}

    # Render symbol crops only for items flagged as Needs Review
    need_crop = [it for it in item_objs if classified[it.item_id].needs_review and it.handles and it.measurement_kind == "count"]
    if need_crop and dxf_path and Path(dxf_path).is_file():
        import ezdxf

        doc = ezdxf.readfile(str(dxf_path))
        crops_dir = out_dir / "crops"
        seen_crops: dict[tuple[str, str], str] = {}
        for it in need_crop:
            key = (it.sheet_id, it.block_name)
            if key not in seen_crops:
                safe_blk = _re.sub(r"[^A-Za-z0-9_]+", "_", it.block_name)[:32]
                seen_crops[key] = _render_symbol_crop(doc, it.handles, crops_dir / f"{it.sheet_id}_{safe_blk}.png")
            classified[it.item_id].symbol_crop_path = seen_crops[key]
        del doc
        gc.collect()
        out_cls.write_text(
            json.dumps({k: dataclasses.asdict(v) for k, v in classified.items()}, indent=2),
            encoding="utf-8",
        )

    print(f"\n[Classify] Classified {len(item_objs)} rows ({len({c.unique_key for c in classified.values()})} unique types):")
    seen_u: set[str] = set()
    for it in item_objs:
        c = classified[it.item_id]
        if c.unique_key in seen_u:
            continue
        seen_u.add(c.unique_key)
        flag = f" [REVIEW: {c.review_reason}]" if c.needs_review else ""
        print(
            f"  {it.resolved_name:38s} -> {c.material_name:34s} | {c.category:19s} | "
            f"mat={c.is_material} | conf={c.confidence:.2f} | src={c.source}{flag}"
        )

    print(f"\n[Classify] Saved classifications JSON: {out_cls}")
    return out_cls


def run_step6_price_and_export(
    input_file: str | Path,
    dxf_path: str | Path,
    config: dict,
    *,
    output_dir: str | Path | None = None,
    skip_render: bool = False,
) -> Path:
    """Step 4 (Price & Export): Price classified items and write output/boq.xlsx."""
    import json
    from types import SimpleNamespace
    from llm.classify import ClassifiedItemRecord
    from export.excel import export_boq_workbook
    from export.pricing import ensure_sample_rate_master, price_items

    out_dir = Path(output_dir or Path(dxf_path).parent)
    meas_path = out_dir / "measurements.json"
    cls_path = out_dir / "classified.json"
    if not meas_path.exists() or not cls_path.exists():
        raise FileNotFoundError("Missing measurements.json or classified.json; run measure and classify first.")

    meas_raw = json.loads(meas_path.read_text(encoding="utf-8"))
    cls_raw = json.loads(cls_path.read_text(encoding="utf-8"))

    # Reconstruct lightweight namespace objects expected by excel.export_boq_workbook
    meas_report = SimpleNamespace(
        unit_check=SimpleNamespace(**meas_raw["unit_check"]),
        overlay_checks=meas_raw.get("overlay_checks", []),
        items=[SimpleNamespace(**it) for it in meas_raw.get("items", [])],
        needs_review=[SimpleNamespace(**nr) for nr in meas_raw.get("needs_review", [])],
        opening_checks=[SimpleNamespace(**oc) for oc in meas_raw.get("opening_checks", [])],
        switchboard_summaries=meas_raw.get("switchboard_summaries", []),
        reconciliations=[SimpleNamespace(**rc) for rc in meas_raw.get("reconciliations", [])],
    )
    classifications = {k: ClassifiedItemRecord(**v) for k, v in cls_raw.items()}

    pricing_cfg = config.get("pricing", {})
    rate_master_path = Path(pricing_cfg.get("rate_master_path", "data/rate_master.xlsx"))
    ensure_sample_rate_master(rate_master_path)

    priced_rows = price_items(
        meas_report.items,
        classifications,
        rate_master_path=rate_master_path,
        fuzzy_threshold=float(pricing_cfg.get("fuzzy_match_threshold", 72.0)),
    )

    llm_cfg = config.get("llm", {})
    run_meta = {
        "input_file": str(input_file),
        "dxf_file": str(dxf_path),
        "dxf_version": config.get("conversion", {}).get("target_dxf_version", "R2018"),
        "llm_model": f"{llm_cfg.get('model')} (fallback: {llm_cfg.get('fallback_model')})",
        "llm_notes": f"Classified {len(classifications)} rows via overrides.yaml + local GPU LLM / disk cache",
        "rate_master_path": str(rate_master_path),
    }

    boq_path = Path(config.get("output", {}).get("boq_excel_path", out_dir / "boq.xlsx"))
    if output_dir is not None:
        boq_path = Path(output_dir) / "boq.xlsx"
    idx_xlsx = out_dir / "sheet_index.xlsx"
    saved = export_boq_workbook(
        boq_path,
        priced_rows=priced_rows,
        measurement_report=meas_report,
        classifications=classifications,
        run_metadata=run_meta,
        sheet_index_xlsx=idx_xlsx if idx_xlsx.is_file() else None,
    )
    unpriced = sum(1 for r in priced_rows if r.unit_price_inr is None)
    grand = sum((r.quantity * r.unit_price_inr) for r in priced_rows if r.unit_price_inr is not None)
    print(f"\n[BOQ] Exported {saved} ({len(priced_rows)} rows, {unpriced} unpriced, Grand Total = INR {grand:,.2f})")

    # Render marked-up PNGs with counted items circled whenever rendering is enabled or any PNG is missing
    marked_dir = out_dir / "marked"
    active_sids = {it.sheet_id for it in meas_report.items}
    missing_marked = any(not (marked_dir / f"{sid}_marked.png").is_file() for sid in active_sids)
    if (not skip_render or missing_marked) and Path(dxf_path).is_file():
        import ezdxf
        from cad.sheets import assign_entities_to_sheets, detect_sheets, render_marked_up_sheets

        doc = ezdxf.readfile(str(dxf_path))
        scfg = config.get("sheets", {})
        sh = detect_sheets(
            doc,
            min_frame_width=float(scfg.get("min_frame_width", 250.0)),
            max_frame_width=float(scfg.get("max_frame_width", 2500.0)),
            min_frame_height=float(scfg.get("min_frame_height", 400.0)),
            max_frame_height=float(scfg.get("max_frame_height", 2500.0)),
            title_strip_margin=float(scfg.get("title_strip_margin", 150.0)),
        )
        asgn = assign_entities_to_sheets(doc, sh, snap_margin=float(scfg.get("entity_snap_margin", 25.0)))
        mk = render_marked_up_sheets(
            doc,
            asgn,
            meas_report,
            marked_dir,
            dpi=int(scfg.get("render_dpi", 150)),
            show_off_text_layers=list(scfg.get("show_off_text_layers_in_png", ["TEXT", "TXT"])),
        )
        print(f"[BOQ] Rendered {len(mk)} marked-up PNGs to: {marked_dir}")

    from export.validate import validate_boq_workbook

    val = validate_boq_workbook(saved, meas_path)
    failed = [n for n, ok, _ in val.checks if not ok]
    print(f"[Validate] Workbook audit: {'PASS' if val.passed else 'FAIL'} ({len(val.checks)} checks, failed={failed})")
    return saved


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Sheet-First Automated DWG/DXF -> BOQ pipeline")
    parser.add_argument("input_file", help="Path to input .dwg or .dxf file")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--overrides", default="overrides.yaml", help="Path to overrides.yaml")
    parser.add_argument("--output-dir", default=None, help="Override output directory")
    parser.add_argument(
        "--step",
        choices=["profile", "index", "measure", "classify", "boq"],
        default="boq",
        help="Pipeline stage to run",
    )
    parser.add_argument(
        "--reuse-dxf",
        action="store_true",
        help="Reuse existing converted DXF in output dir if already present",
    )
    parser.add_argument(
        "--skip-render",
        action="store_true",
        help="Reuse already-rendered sheet PNGs in output/sheets instead of re-rendering",
    )
    return parser


def main() -> int:
    load_dotenv()
    args = build_parser().parse_args()
    config = load_config(args.config)

    dxf_path, _ = run_step1_convert_and_profile(
        args.input_file,
        config,
        output_dir=args.output_dir,
        reuse_dxf=args.reuse_dxf,
        skip_profile_if_exists=(args.step != "profile"),
    )
    if args.step == "profile":
        return 0

    if args.step == "index":
        run_steps2_and_3_index(
            dxf_path,
            config,
            output_dir=args.output_dir,
            skip_render=args.skip_render,
        )
        return 0

    out_dir = Path(args.output_dir or dxf_path.parent)
    if not (out_dir / "sheet_index.xlsx").exists():
        run_steps2_and_3_index(
            dxf_path,
            config,
            output_dir=args.output_dir,
            skip_render=args.skip_render,
        )
    if args.step == "measure":
        run_step4_extract_and_measure(dxf_path, config, output_dir=args.output_dir)
        return 0

    if args.step == "classify":
        if not (out_dir / "measurements.json").exists():
            run_step4_extract_and_measure(dxf_path, config, output_dir=args.output_dir)
        run_step5_classify(
            dxf_path,
            config,
            config_path=args.config,
            output_dir=args.output_dir,
            overrides_path=args.overrides,
        )
        return 0

    # Full end-to-end BOQ build (always regenerate measurements.json & marked/*.png unless --skip-render)
    run_step4_extract_and_measure(dxf_path, config, output_dir=args.output_dir)
    run_step5_classify(
        dxf_path,
        config,
        config_path=args.config,
        output_dir=args.output_dir,
        overrides_path=args.overrides,
    )
    run_step6_price_and_export(
        args.input_file,
        dxf_path,
        config,
        output_dir=args.output_dir,
        skip_render=args.skip_render,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
