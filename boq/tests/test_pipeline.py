"""Offline pytest suite with synthetic CAD DXFs, known geometry ground truth, and fake local LLM."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
import sys
import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ezdxf
from openpyxl import Workbook, load_workbook
import pytest

from llm.classify import (
    ClassificationResult,
    LoadedLocalLLM,
    _build_classification_prompts,
    classify_measured_items,
    classify_single_item,
)
from cad.context import collect_sheet_context
from export.excel import export_boq_workbook
from cad.extract import extract_approved_sheets, resolve_anonymous_block
from measure import (
    UnitVerificationError,
    check_overlay_coincidence,
    closed_polylines_area_minus_holes,
    measure_approved_sheets,
    measure_floor_areas,
    measure_paired_wall_centerlines,
    parse_switchboard_callouts,
    polyline_length,
)
from export.pricing import price_items
from cad.sheet_index import build_sheet_index
from cad.sheets import assign_entities_to_sheets, detect_sheets
from export.validate import sample_traceability_rows, validate_boq_workbook


def _make_fake_llm(responses_by_substring: dict[str, str], fail_once_on: str = "") -> LoadedLocalLLM:
    """Create a deterministic offline Fake LLM implementing generate_fn without GPU/weights."""
    calls: dict[str, int] = {}

    def _gen(prompt: str, system_prompt: str | None = None) -> str:
        if fail_once_on and fail_once_on in prompt and calls.get(fail_once_on, 0) == 0:
            calls[fail_once_on] = 1
            return "NOT_VALID_JSON_RETRY_ME"
        for key, raw_json in responses_by_substring.items():
            if key in prompt:
                return raw_json
        return json.dumps(
            {
                "material_name": "Unknown Component",
                "category": "Unknown",
                "spec": "",
                "is_material": True,
                "evidence": "fallback mock",
                "confidence": 0.45,
            }
        )

    return LoadedLocalLLM(
        model_id="fake-qwen-local",
        compute_dtype="float16",
        device="fake-cuda:0",
        vram_allocated_mb=0.0,
        vram_reserved_mb=0.0,
        vram_peak_mb=0.0,
        vram_total_mb=4096.0,
        fallback_reason=None,
        model=None,
        tokenizer=None,
        generate_fn=_gen,
    )


def _create_synthetic_dxf(dxf_path: Path) -> None:
    """Build a synthetic architectural + MEP DXF in Inches ($INSUNITS=1) with exact known geometry."""
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 1  # Inches
    msp = doc.modelspace()

    # Block definitions: LAMP (light fixture), DOOR (36" door), CHILD_BLK (nested), *U12 (anonymous), SB1, logo
    lamp_blk = doc.blocks.new("LAMP")
    lamp_blk.add_circle((0, 0), radius=4.0)

    door_blk = doc.blocks.new("DOOR_SYM")
    door_blk.add_lwpolyline([(0, 0), (36.0, 0), (36.0, 2.0), (0, 2.0)], close=True)

    tag_blk = doc.blocks.new("TAG50")
    tag_blk.add_circle((0, 0), radius=5.0)
    tag_blk.add_attdef("TAG", (0, 0))

    child_blk = doc.blocks.new("DESK_UNIT")
    child_blk.add_lwpolyline([(0, 0), (20, 0), (20, 10), (0, 10)], close=True)
    nested_host = doc.blocks.new("WORKSTATION")
    nested_host.add_blockref("LAMP", (5.0, 5.0))
    nested_host.add_blockref("DESK_UNIT", (0.0, 0.0), dxfattribs={"xscale": -1.0, "rotation": 90.0})

    anon_blk = doc.blocks.new("*U12")
    anon_blk.add_blockref("DESK_UNIT", (0.0, 0.0))

    sb1_blk = doc.blocks.new("SB1")
    sb1_blk.add_lwpolyline([(0, -30), (30, -30), (30, 0), (0, 0)], close=True)
    sb1_blk.add_mtext("SB1", dxfattribs={"insert": (5.0, -4.0)})
    sb1_blk.add_mtext("4 MSB", dxfattribs={"insert": (5.0, -10.0)})
    sb1_blk.add_mtext("5Amp/s", dxfattribs={"insert": (5.0, -16.0)})
    sb1_blk.add_mtext("Switch (CL)", dxfattribs={"insert": (5.0, -22.0)})

    logo_blk = doc.blocks.new("LOGO_MARK")
    logo_blk.add_lwpolyline([(0, 0), (20, 0), (20, 10), (0, 10)], close=True)

    # Sheet S01 frame: 400 x 600 inches (within SheetRegion thresholds)
    msp.add_lwpolyline([(0, 0), (400, 0), (400, 600), (0, 600)], close=True)
    msp.add_mtext("FIRST FLOOR ELECTRICAL & DOOR PLAN", dxfattribs={"insert": (40, -35)})
    msp.add_mtext("SCALE", dxfattribs={"insert": (300, -35)})
    msp.add_mtext("N.T.S.", dxfattribs={"insert": (340, -35)})
    msp.add_blockref("LOGO_MARK", (20, 20))

    # Legend box (LWPOLYLINE enclosing "LEGEND" heading + 2 legend LAMP inserts that MUST be excluded)
    msp.add_lwpolyline([(20, 480), (140, 480), (140, 580), (20, 580)], close=True)
    msp.add_mtext("ELECTRICAL LEGEND", dxfattribs={"insert": (30, 560)})
    msp.add_blockref("LAMP", (45, 530))
    msp.add_mtext("Ceiling Lamp Point", dxfattribs={"insert": (65, 530)})
    msp.add_blockref("LAMP", (45, 505))
    msp.add_mtext("Backup Lamp Symbol", dxfattribs={"insert": (65, 505)})

    # Plan fixtures on S01:
    # - MINSERT 2x2 array of LAMP = 4 LAMP occurrences
    msp.add_blockref(
        "LAMP",
        (80, 120),
        dxfattribs={"row_count": 2, "column_count": 2, "row_spacing": 40.0, "column_spacing": 40.0},
    )
    # - 1 nested WORKSTATION containing 1 LAMP + 1 mirrored DESK_UNIT = 1 additional LAMP!
    msp.add_blockref("WORKSTATION", (220, 220))
    # - 1 overlapping duplicate LAMP within 0.00" of (280, 120) -> 1 counted + 1 duplicate excluded & flagged
    msp.add_blockref("LAMP", (280, 120))
    msp.add_blockref("LAMP", (280, 120))
    # - 1 anonymous block *U12 (resolves to *U12 [DESK_UNIT])
    msp.add_blockref("*U12", (300, 300))

    # - 2 Doors + matching tags D1, D2 + 1 Dimension (36.0 in)
    msp.add_blockref("DOOR_SYM", (100, 300))
    msp.add_blockref("TAG50", (110, 305)).add_attrib("TAG", "D1", (110, 305))
    msp.add_blockref("DOOR_SYM", (200, 300), dxfattribs={"xscale": 0.833, "yscale": 0.833})
    msp.add_blockref("TAG50", (208, 305)).add_attrib("TAG", "D2", (208, 305))
    dim = msp.add_linear_dim(base=(100, 280), p1=(100, 300), p2=(136, 300))
    dim.render()

    # - 1 SB1 INSERT + 1 free MTEXT SB2 callout (Switch(lamp) + Philips brand clue!)
    msp.add_blockref("SB1", (320, 420))
    msp.add_mtext("SB2", dxfattribs={"insert": (340, 220)})
    msp.add_mtext("2 MSB", dxfattribs={"insert": (340, 214)})
    msp.add_mtext("5Amp/s", dxfattribs={"insert": (340, 208)})
    msp.add_mtext("Switch(lamp)", dxfattribs={"insert": (340, 202)})

    # Linear geometry for bulge test (not in plan slot, tested directly with helper):
    # LINE = 100 in + 180-deg bulge LWPOLYLINE chord 100 in -> pi*50 in = 257.07963 in total
    msp.add_line((50, 50), (150, 50), dxfattribs={"layer": "PIPE_TEST"})
    msp.add_lwpolyline([(50, 80, 0, 0, 1.0), (150, 80, 0, 0, 0.0)], dxfattribs={"layer": "PIPE_TEST"})

    # Closed polylines with hole (outer 100x100 minus hole 20x50 = 9000 in^2)
    msp.add_lwpolyline([(200, 400), (300, 400), (300, 500), (200, 500)], close=True, dxfattribs={"layer": "AREA_TEST"})
    msp.add_lwpolyline([(220, 420), (240, 420), (240, 470), (220, 470)], close=True, dxfattribs={"layer": "AREA_TEST"})

    doc.saveas(str(dxf_path))


def test_requirements_has_pytorch_cu126_index() -> None:
    req_path = Path(__file__).resolve().parent.parent / "requirements.txt"
    text = req_path.read_text(encoding="utf-8")
    assert "--extra-index-url https://download.pytorch.org/whl/cu126" in text


def test_ceiling_light_is_material_true(tmp_path: Path) -> None:
    """Regression test: 'Ceiling Light' / LINGHT prompt must classify is_material=True, not False."""
    item = {
        "id": "ELEC-LINGHT",
        "block": "LINGHT",
        "layer": "0",
        "sheet_discipline": "Electrical",
        "nearby_text": "ROOM 1 Switch (CL) Ceiling Light Point",
        "measurement_kind": "count (Nos)",
    }
    sys_prompt, user_prompt = _build_classification_prompts(item)
    assert "Set is_material=true for ALL building materials" in sys_prompt
    assert "Example 2:" in sys_prompt

    fake_llm = _make_fake_llm(
        {
            "ELEC-LINGHT": json.dumps(
                {
                    "material_name": "Ceiling Light Fixture",
                    "category": "Electrical",
                    "spec": "Ceiling Light Point",
                    "is_material": True,
                    "evidence": "block LINGHT on Electrical sheet + nearby Ceiling Light",
                    "confidence": 0.94,
                }
            )
        },
        fail_once_on="ELEC-LINGHT",  # Also exercises JSON retry path cleanly!
    )
    res, src = classify_single_item(fake_llm, item, cache_dir=tmp_path / "cache", max_retries=1)
    assert res.is_material is True
    assert res.category == "Electrical"
    assert src == "fake_llm_retry"

    # Second call hits disk cache cleanly
    res2, src2 = classify_single_item(fake_llm, item, cache_dir=tmp_path / "cache")
    assert res2.is_material is True
    assert src2 == "cache"


def test_unit_verification_fails_on_unset_units(tmp_path: Path) -> None:
    dxf_path = tmp_path / "unset_units.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 0  # Unset!
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (400, 0), (400, 600), (0, 600)], close=True)
    doc.saveas(str(dxf_path))

    sheets = detect_sheets(doc)
    assign = assign_entities_to_sheets(doc, sheets)
    cfg = {
        "sheets": {"approved_sources": {"first_floor": {"electrical": "S01"}}},
        "extraction": {"units": {"expected_insunits": 1}},
    }
    ext = extract_approved_sheets(doc, assign, sheets, cfg)
    with pytest.raises(UnitVerificationError):
        measure_approved_sheets(doc, assign, sheets, ext, cfg)


def test_sheet_index_uses_config_rules(tmp_path: Path) -> None:
    dxf_path = tmp_path / "custom_proj.dxf"
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (400, 0), (400, 600), (0, 600)], close=True)
    doc.blocks.new("CUSTOM_FX")
    msp.add_blockref("CUSTOM_FX", (100, 100))
    msp.add_mtext("GROUND FLOOR", dxfattribs={"insert": (50, -30)})
    msp.add_mtext("MYCUSTOM_CLIENT_X", dxfattribs={"insert": (200, -30)})
    doc.saveas(str(dxf_path))

    sheets = detect_sheets(doc)
    assign = assign_entities_to_sheets(doc, sheets)
    custom_cfg = {
        "extraction": {
            "sheet_index_rules": {
                "project_boilerplate_keywords": ["MYCUSTOM_CLIENT_X"],
                "electrical_blocks": ["CUSTOM_FX"],
                "noise_blocks": [],
            }
        }
    }
    rows = build_sheet_index(assign, config=custom_cfg)
    assert len(rows) == 1
    assert rows[0].discipline == "Electrical"
    assert rows[0].floor == "Ground Floor"
    assert "MYCUSTOM_CLIENT_X" not in rows[0].title


def test_end_to_end_synthetic_dxf_boq(tmp_path: Path) -> None:
    """Full end-to-end synthetic DXF verification: nested, minsert, mirrored, anon, legend, length+bulge, area-hole, fake LLM, overrides, brand priority, Excel formulas."""
    dxf_path = tmp_path / "synthetic.dxf"
    _create_synthetic_dxf(dxf_path)
    doc = ezdxf.readfile(str(dxf_path))

    # 1. Verify anonymous block resolution & direct geometry helpers (bulge length + area minus holes)
    anon_res, anon_kids = resolve_anonymous_block(doc, "*U12")
    assert "*U12" in anon_res and "DESK_UNIT" in anon_kids

    pipe_ents = [e for e in doc.modelspace() if e.dxf.layer == "PIPE_TEST"]
    total_pipe_in = sum(polyline_length(e)[0] for e in pipe_ents)
    expected_pipe_m = (100.0 + math.pi * 50.0) * 0.0254
    assert total_pipe_in * 0.0254 == pytest.approx(expected_pipe_m, abs=1e-4)

    area_ents = [e for e in doc.modelspace() if e.dxf.layer == "AREA_TEST"]
    net_area_in2, area_cnt = closed_polylines_area_minus_holes(area_ents)
    assert area_cnt == 2
    assert net_area_in2 * (0.0254 ** 2) == pytest.approx(9000.0 * (0.0254 ** 2), abs=1e-4)

    # 2. Pipeline configuration (no hardcoded names inside code)
    cfg = {
        "sheets": {
            "floor_display_names": {"first_floor": "First Floor", "basement": "Basement"},
            "approved_sources": {
                "basement": {"electrical": None},
                "first_floor": {
                    "electrical": [
                        {"sheet_id": "S01", "include_blocks": ["LAMP", "SB1"], "parse_switchboards": True}
                    ],
                    "doors": [{"sheet_id": "S01", "include_blocks": ["DOOR_SYM"], "tag_prefixes": ["D"]}],
                },
            },
        },
        "layers": {"ignore_frozen_layers": True, "ignore_off_layers": True},
        "extraction": {
            "title_blocks": ["LOGO_MARK"],
            "grid_blocks": [],
            "tag_blocks": ["TAG50"],
            "legend_headings": ["LEGEND"],
            "slot_block_allowlist": {"electrical": ["LAMP", "SB1"], "doors": ["DOOR_SYM"]},
            "switchboard_callouts": {
                "enabled": True,
                "block_prefixes": ["SB"],
                "header_regex": r"^SB\d+",
                "msb_regex": r"^(\d+)\s*MSB$",
                "rating_header_regex": r"^\d+\s*Amp\s*/\s*s$",
                "item_regex": r"^(Switch|Socket)\b.*",
            },
            "openings_cross_check": {"max_door_tag_distance_in": 25.0},
            "units": {"expected_insunits": 1, "to_meters": 0.0254},
            "duplicate_overlap_tolerance_in": 1.0,
        },
        "llm": {"review_confidence_threshold": 0.7, "max_retries": 1},
        "output": {"cache_dir": str(tmp_path / "cache")},
    }

    sheets = detect_sheets(doc)
    assert len(sheets) == 1
    assign = assign_entities_to_sheets(doc, sheets)
    ext = extract_approved_sheets(doc, assign, sheets, cfg)

    # Verify nested mirrored child extraction
    all_elec_inserts = ext.expanded_inserts_by_sheet_slot[("S01", "electrical")]
    mirrored_desks = [r for r in all_elec_inserts if r.block_name == "DESK_UNIT" and r.is_mirrored and r.is_nested]
    assert len(mirrored_desks) == 1

    # Verify legend detected & contains both legend LAMP points
    ctx = ext.contexts_by_sheet["S01"]
    assert len(ctx.legend_boxes) == 1

    # 3. Measure & verify exact counts (4 MINSERT + 1 nested + 1 real [1 overlapping dup excluded] = 6; 2 legend excluded!)
    report = measure_approved_sheets(doc, assign, sheets, ext, cfg)
    assert report.unit_check.status == "VERIFIED"
    lamp_rows = [it for it in report.items if it.block_name == "LAMP"]
    assert len(lamp_rows) == 1
    assert lamp_rows[0].quantity == 6.0  # 4 MINSERT + 1 nested + 1 deduplicated standalone
    assert len(lamp_rows[0].duplicate_handles) == 1

    door_rows = [it for it in report.items if it.slot == "doors"]
    assert sum(int(d.quantity) for d in door_rows) == 2

    # Switchboards: SB1 (4 MSB + Switch (CL)) + SB2 (2 MSB + Switch(lamp)); rating header 5Amp/s NOT double-counted!
    msb_rows = [it for it in report.items if it.measurement_kind == "modular_box"]
    sw_rows = [it for it in report.items if it.measurement_kind == "switchboard_component"]
    assert sum(int(m.quantity) for m in msb_rows) == 2
    assert sum(int(s.quantity) for s in sw_rows) == 2

    # Check Needs Review contains Basement "not found in the indexed sheets" & Duplicate LAMP
    assert any(nr.reason == "not found in the indexed sheets" for nr in report.needs_review)
    assert any("Duplicate" in nr.item for nr in report.needs_review)

    # Check 100% reconciliation
    for rec in report.reconciliations:
        assert rec.unaccounted_count == 0

    # 4. Classify with Fake LLM + overrides.yaml (override wins over fake LLM!)
    ov_path = tmp_path / "overrides.yaml"
    ov_path.write_text(
        """
items:
  - match:
      block: "DOOR_SYM (D2)"
    override:
      material_name: "Flush Waterproof Toilet Door D2"
      category: "Doors & Windows"
      spec: "D2 (~0.76 m wide)"
      brand: "CustomBrandOverride"
      is_material: true
""",
        encoding="utf-8",
    )
    fake_llm = _make_fake_llm(
        {
            '"LAMP"': json.dumps(
                {
                    "material_name": "LED Recessed Ceiling Light Fixture",
                    "category": "Electrical",
                    "spec": "LED Ceiling Point",
                    "is_material": True,
                    "evidence": "LAMP block on S01",
                    "confidence": 0.95,
                }
            ),
            "DOOR_SYM (D1)": json.dumps(
                {
                    "material_name": "Flush Wooden Door Standard D1 D3",
                    "category": "Doors & Windows",
                    "spec": "D1 ~0.92m",
                    "is_material": True,
                    "evidence": "DOOR_SYM D1 tag",
                    "confidence": 0.93,
                }
            ),
            "Switch (CL)": json.dumps(
                {
                    "material_name": "6A/5A 1-Way Modular Switch",
                    "category": "Electrical",
                    "spec": "5A 1-Way Switch",
                    "is_material": True,
                    "evidence": "SB1 Switch (CL)",
                    "confidence": 0.92,
                }
            ),
            "Switch(lamp)": json.dumps(
                {
                    "material_name": "Mystery ExoticDimmer",
                    "category": "Electrical",
                    "spec": "Specialty",
                    "is_material": True,
                    "evidence": "SB2 Switch(lamp)",
                    "confidence": 0.60,  # Triggers Needs Review < 0.7 & unpriced Not found!
                }
            ),
        }
    )

    cls_map = classify_measured_items(
        report.items,
        cfg,
        llm=fake_llm,
        overrides_path=ov_path,
        doc=doc,
        output_dir=tmp_path / "out",
    )
    # Override won cleanly for D2 + carried override brand!
    d2_item = next(it for it in door_rows if "D2" in it.resolved_name)
    assert cls_map[d2_item.item_id].source == "override"
    assert cls_map[d2_item.item_id].brand == "CustomBrandOverride"

    # 5. Price & Export to Excel + inspect formulas
    rm_path = tmp_path / "rate_master.xlsx"
    priced = price_items(report.items, cls_map, rate_master_path=rm_path, fuzzy_threshold=72.0)
    d2_priced = next(r for r in priced if r.item_id == d2_item.item_id)
    assert d2_priced.brand == "CustomBrandOverride"  # Drawing/override brand beats rate_master brand (Greenply)
    lamp_priced = next(r for r in priced if r.block_name == "LAMP")
    assert lamp_priced.unit_price_inr == 650.0
    assert "Assumed / Sample" in lamp_priced.brand
    assert "Sample / Assumed" in lamp_priced.availability_status
    assert any(r.availability_status == "Not found" and r.unit_price_inr is None for r in priced)

    # Every uncounted INSERT on approved sheet (e.g. LOGO_MARK, *U12) must appear in Needs Review with reason
    assert any(nr.slot == "uncounted_block" and "LOGO_MARK" in nr.item for nr in report.needs_review)

    out_xlsx = tmp_path / "boq.xlsx"
    export_boq_workbook(
        out_xlsx,
        priced_rows=priced,
        measurement_report=report,
        classifications=cls_map,
        run_metadata={"input_file": str(dxf_path), "dxf_file": str(dxf_path), "llm_model": "fake-qwen", "rate_master_path": str(rm_path)},
    )
    wb = load_workbook(out_xlsx, data_only=False)
    assert set(["BOQ", "Needs Review", "Traceability", "Sheet Index", "Run Info"]).issubset(wb.sheetnames)
    ws_boq = wb["BOQ"]
    assert ws_boq.freeze_panes == "A2"
    # Verify live formulas in Amount column (L) and Summary subtotal/total rows
    formulas = [ws_boq.cell(row=r, column=12).value for r in range(2, ws_boq.max_row + 1)]
    assert any(isinstance(f, str) and f.startswith("=IF(ISNUMBER(K") for f in formulas)
    assert any(isinstance(f, str) and f.startswith("=SUMIF(") for f in formulas)
    assert any(isinstance(f, str) and f.startswith("=SUM(") for f in formulas)


def test_paired_walls_and_floor_areas_minus_holes() -> None:
    """Verify paired parallel wall centreline length & closed floor area subtraction (ignoring sheet border insets)."""
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 1
    msp = doc.modelspace()
    # Sheet frame 400x600 + inner margin inset 380x580 (MUST be ignored as floor area)
    msp.add_lwpolyline([(0, 0), (400, 0), (400, 600), (0, 600)], close=True)
    msp.add_lwpolyline([(10, 10), (390, 10), (390, 590), (10, 590)], close=True, dxfattribs={"layer": "FLOOR"})

    # Two parallel 100" wall pairs spaced 5.0" apart (100 in = 2.54 m) and 9.0" apart (200 in = 5.08 m)
    msp.add_line((50, 100), (150, 100), dxfattribs={"layer": "0"})
    msp.add_line((50, 105), (150, 105), dxfattribs={"layer": "0"})
    msp.add_line((50, 200), (250, 200), dxfattribs={"layer": "0"})
    msp.add_line((50, 209), (250, 209), dxfattribs={"layer": "0"})

    # Floor slab polygon 100"x100" (10,000 in^2) minus 20"x50" shaft hole (1,000 in^2) -> 9,000 in^2 = 5.80644 m^2
    msp.add_lwpolyline([(100, 300), (200, 300), (200, 400), (100, 400)], close=True, dxfattribs={"layer": "FLOOR"})
    msp.add_lwpolyline([(120, 320), (140, 320), (140, 370), (120, 370)], close=True, dxfattribs={"layer": "FLOOR"})

    sheets = detect_sheets(doc)
    assign = assign_entities_to_sheets(doc, sheets)
    s01 = sheets[0]
    ents = assign.sheet_entities[s01.sheet_id]

    wall_res = measure_paired_wall_centerlines(ents, s01, wall_layers={"0"})
    lengths = {b["pairs"]: b["length_m"] for b in wall_res["buckets"]}
    assert len(wall_res["buckets"]) == 2
    assert wall_res["buckets"][0]["length_m"] + wall_res["buckets"][1]["length_m"] == pytest.approx(300.0 * 0.0254, abs=1e-2)

    area_res = measure_floor_areas(ents, s01, area_layers={"FLOOR"})
    assert area_res["entity_count"] == 2
    assert area_res["net_area_m2"] == pytest.approx(9000.0 * (0.0254 ** 2), abs=1e-2)


def test_streamlit_app_smoke() -> None:
    """Headless AppTest verifying app.py renders cleanly without runtime errors across views."""
    from streamlit.testing.v1 import AppTest

    app_file = Path(__file__).resolve().parent.parent / "app.py"
    at = AppTest.from_file(str(app_file), default_timeout=15)
    at.run()
    assert not at.exception
    assert len(at.metric) >= 4


def _build_synthetic_boq_artifacts(
    tmp_path: Path,
    *,
    unaccounted_count: int = 0,
) -> tuple[Path, Path]:
    """Create a synthetic 5-sheet BOQ workbook (>=12 rows) and matching measurements.json."""
    wb = Workbook()
    ws_boq = wb.active
    ws_boq.title = "BOQ"
    ws_boq.append(
        [
            "Sr No",
            "Floor",
            "Sheet",
            "Category",
            "Material Name",
            "Spec",
            "Brand",
            "Measurement",
            "Quantity",
            "Unit",
            "Price (INR)",
            "Amount (INR)",
            "Availability Status",
            "Rate Source",
        ]
    )
    ws_boq.freeze_panes = "A2"

    rows_spec = [
        ("Ground Floor", "S23", "Doors & Windows", "Flush Door D1", "D1 0.90m", "Century", "10 Nos", 10.0, "Nos", 8500.0, "Available", "SAMPLE RATE (Market Est.)"),
        ("Ground Floor", "S23", "Masonry & Walls", "Half-Brick Partition Wall", "115mm Brick", "Standard", "27.14 m centerline", 27.14, "m", 1200.0, "Available", "SAMPLE RATE (Market Est.)"),
        ("Ground Floor", "S23", "Plumbing & Sanitary", "Wash Basin", "Ceramic Basin", "Kohler", "4 Nos", 4.0, "Nos", 4200.0, "Available", "SAMPLE RATE (Market Est.)"),
        ("First Floor", "S33", "Doors & Windows", "Flush Door D2", "D2 0.75m", "Greenply", "6 Nos", 6.0, "Nos", 7800.0, "Available", "SAMPLE RATE (Market Est.)"),
        ("First Floor", "S31", "Electrical", "Ceiling Light Point", "LED 12W", "Philips", "24 Nos", 24.0, "Nos", 650.0, "Available", "SAMPLE RATE (Market Est.)"),
        ("First Floor", "S31", "Electrical", "Ceiling Fan", "1200mm Sweep", "Havells", "8 Nos", 8.0, "Nos", 2400.0, "Available", "SAMPLE RATE (Market Est.)"),
        ("First Floor", "S34", "Plumbing & Sanitary", "Floor Trap", "SS Grating", "Jaquar", "5 Nos", 5.0, "Nos", 950.0, "Available", "SAMPLE RATE (Market Est.)"),
        ("Second Floor", "S44", "Masonry & Walls", "Full-Brick Masonry Wall", "230mm Brick", "Standard", "18.50 m centerline", 18.5, "m", 2100.0, "Available", "SAMPLE RATE (Market Est.)"),
        ("Second Floor", "S20", "Electrical", "Speaker Switch Point", "Audio Module", "Not specified", "3 Nos", 3.0, "Nos", "Not priced (rate not found)", "Not found", "N/A"),
        ("Second Floor", "S45", "Plumbing & Sanitary", "Wall Hung WC", "Dual Flush", "Kohler", "3 Nos", 3.0, "Nos", 11500.0, "Available", "SAMPLE RATE (Market Est.)"),
        ("Third Floor", "S53", "Doors & Windows", "Sliding Window W1", "Aluminium UPVC", "Fenesta", "4 Nos", 4.0, "Nos", 14500.0, "Available", "SAMPLE RATE (Market Est.)"),
        ("Third Floor", "S21", "Electrical", "Modular Switch Box", "4 MSB", "Anchor", "9 Nos", 9.0, "Nos", 450.0, "Available", "SAMPLE RATE (Market Est.)"),
    ]
    for sr, (flr, sh, cat, mat, spec, br, meas, qty, unit, price, status, rsrc) in enumerate(rows_spec, start=1):
        r = sr + 1
        ws_boq.append(
            [
                sr,
                flr,
                sh,
                cat,
                mat,
                spec,
                br,
                meas,
                qty,
                unit,
                price,
                f'=IF(ISNUMBER(K{r}),I{r}*K{r},"Unpriced (no rate)")',
                status,
                rsrc,
            ]
        )

    last_item_row = len(rows_spec) + 1
    cats = [
        ("Doors & Windows", "Nos"),
        ("Masonry & Walls", "m"),
        ("Plumbing & Sanitary", "Nos"),
        ("Electrical", "Nos"),
    ]
    sub_start = last_item_row + 2
    for idx, (cat, cunit) in enumerate(cats):
        cr = sub_start + idx
        ws_boq.append(
            [
                "SUBTOTAL",
                "All Floors",
                "All Sheets",
                cat,
                f"{cat} Subtotal",
                "Summary",
                "Various (Assumed / Sample)",
                "Live SUMIF",
                f'=SUMIF($D$2:$D${last_item_row},D{cr},$I$2:$I${last_item_row})',
                cunit,
                "N/A (Subtotal)",
                f'=SUMIF($D$2:$D${last_item_row},D{cr},$L$2:$L${last_item_row})',
                f'=COUNTIFS($D$2:$D${last_item_row},D{cr},$M$2:$M${last_item_row},"Not found")',
                "SAMPLE RATE (Mix)",
            ]
        )
    sub_end = sub_start + len(cats) - 1
    ws_boq.append(
        [
            "TOTAL",
            "All Floors",
            "All Sheets",
            "ALL CATEGORIES",
            "GRAND TOTAL (INR)",
            "Workbook Total",
            "Various (Assumed / Sample)",
            "Live SUM",
            "N/A (Mixed units)",
            "Mixed",
            "N/A (Total)",
            f"=SUM(L{sub_start}:L{sub_end})",
            f"=SUM(M{sub_start}:M{sub_end})",
            "SAMPLE RATE (Est.)",
        ]
    )

    ws_rev = wb.create_sheet("Needs Review")
    ws_rev.append(["Sr No", "Floor", "Sheet", "Slot / Scope", "Item", "Reason", "CAD Handles", "Source", "Sheet Img", "Crop Img"])
    ws_rev.append([1, "Basement", "N/A", "electrical", "Basement Electrical", "not found in the indexed sheets", "None", "Rule Audit", "N/A", "N/A"])

    ws_tr = wb.create_sheet("Traceability")
    ws_tr.append(
        [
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
    )
    for sr, (flr, sh, cat, mat, _spec, _br, meas, _qty, _unit, _price, _status, _rsrc) in enumerate(rows_spec, start=1):
        ws_tr.append(
            [
                sr,
                f"ITEM-{sr:02d}",
                flr,
                sh,
                cat.lower().split()[0],
                cat,
                mat,
                f"BLK_{sr:02d}",
                "0",
                "length" if sr in (2, 8) else "count",
                meas,
                2,
                f"H{sr:02d}A, H{sr:02d}B",
                "local_llm",
                0.95,
                f"Synthetic evidence {sr}",
            ]
        )

    ws_idx = wb.create_sheet("Sheet Index")
    ws_idx.append(["Sheet ID", "Discipline", "Floor"])
    ws_idx.append(["S23", "Architectural", "Ground Floor"])

    ws_info = wb.create_sheet("Run Info")
    ws_info.append(["Parameter", "Value", "Notes"])
    ws_info.append(
        [
            "S23 (Ground Floor / doors) — Total=20",
            f"counted=10, annotation=4, excluded={6 - unaccounted_count}, unaccounted={unaccounted_count}",
            "Synthetic reconciliation",
        ]
    )

    xlsx_path = tmp_path / "synthetic_boq.xlsx"
    wb.save(xlsx_path)

    meas_path = tmp_path / "measurements.json"
    meas_path.write_text(
        json.dumps(
            {
                "reconciliations": [
                    {
                        "sheet_id": "S23",
                        "slot": "doors",
                        "floor": "Ground Floor",
                        "total_entities": 20,
                        "counted_count": 10,
                        "annotation_count": 4,
                        "excluded_count": 6 - unaccounted_count,
                        "unaccounted_count": unaccounted_count,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return xlsx_path, meas_path


def test_validate_boq_workbook_passes_and_samples_traceability(tmp_path: Path) -> None:
    """Verify validate_boq_workbook passes a valid synthetic workbook and sample_traceability_rows preserves decimals."""
    xlsx_path, meas_path = _build_synthetic_boq_artifacts(tmp_path, unaccounted_count=0)
    rep = validate_boq_workbook(xlsx_path, meas_path)
    assert rep.passed is True, f"Expected pass, got checks={rep.checks}"
    assert all(ok for _, ok, _ in rep.checks)

    rows = sample_traceability_rows(xlsx_path, limit=10)
    assert len(rows) >= 10
    assert all(str(r["handles"]).strip() not in ("", "None") for r in rows)
    linear_row = next(r for r in rows if r["unit"] == "m")
    assert linear_row["quantity"] == pytest.approx(27.14)


@pytest.mark.parametrize(
    ("mutation", "expected_failed_check"),
    [
        ("missing_sheet", "Required sheets present"),
        ("empty_boq_cell", "Zero silently empty BOQ data cells"),
        ("broken_formula", "Live Excel formulas on Amount/Subtotals/Total"),
        ("mixed_unit_total_qty", "No mixed-unit total quantity"),
        ("nonzero_unaccounted", "100% Entity Reconciliation (unaccounted=0)"),
    ],
)
def test_validate_boq_workbook_failure_cases(
    tmp_path: Path,
    mutation: str,
    expected_failed_check: str,
) -> None:
    """Verify validate_boq_workbook flags missing sheets, empty cells, broken formulas, mixed-unit total qty, and unaccounted entities."""
    xlsx_path, meas_path = _build_synthetic_boq_artifacts(
        tmp_path,
        unaccounted_count=3 if mutation == "nonzero_unaccounted" else 0,
    )
    if mutation != "nonzero_unaccounted":
        wb = load_workbook(xlsx_path)
        if mutation == "missing_sheet":
            wb.remove(wb["Traceability"])
        elif mutation == "empty_boq_cell":
            wb["BOQ"].cell(row=2, column=7).value = ""
        elif mutation == "broken_formula":
            wb["BOQ"].cell(row=2, column=12).value = 85000.0
        elif mutation == "mixed_unit_total_qty":
            tot_row = next(r for r in range(2, wb["BOQ"].max_row + 1) if wb["BOQ"].cell(row=r, column=1).value == "TOTAL")
            wb["BOQ"].cell(row=tot_row, column=9).value = "=SUM(I15:I18)"
        wb.save(xlsx_path)
        wb.close()

    rep = validate_boq_workbook(xlsx_path, meas_path)
    assert rep.passed is False
    failed_names = {name for name, ok, _ in rep.checks if not ok}
    assert expected_failed_check in failed_names


def test_measure_paired_wall_centerlines_edge_cases() -> None:
    """Verify orthogonal + diagonal 2-face walls, thickness bounds, and >=3 repeating stair/ramp exclusion."""
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 1
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (600, 0), (600, 800), (0, 800)], close=True)

    # 1. Orthogonal half-brick wall pair (5.0" apart, 100" long -> 2.54 m)
    msp.add_line((60, 100), (160, 100), dxfattribs={"layer": "0"})
    msp.add_line((60, 105), (160, 105), dxfattribs={"layer": "0"})

    # 2. Diagonal 45-deg full-brick wall pair (9.0" perpendicular apart, 100*sqrt(2)" long -> 3.59 m)
    inv_sqrt2 = 1.0 / math.sqrt(2.0)
    dx9, dy9 = -9.0 * inv_sqrt2, 9.0 * inv_sqrt2
    msp.add_line((100, 200), (200, 300), dxfattribs={"layer": "0"})
    msp.add_line((100 + dx9, 200 + dy9), (200 + dx9, 300 + dy9), dxfattribs={"layer": "0"})

    # 3. Thickness out-of-range pairs: 2.0" (< 3.5") and 16.0" (> 12.0") MUST be excluded
    msp.add_line((60, 400), (160, 400), dxfattribs={"layer": "0"})
    msp.add_line((60, 402), (160, 402), dxfattribs={"layer": "0"})
    msp.add_line((60, 450), (160, 450), dxfattribs={"layer": "0"})
    msp.add_line((60, 466), (160, 466), dxfattribs={"layer": "0"})

    # 4. >=3 equally-spaced parallel repeating stair/ramp lines (5 diagonal lines spaced 7.0" apart) -> excluded
    for step in range(5):
        off = step * 7.0
        ox, oy = -off * inv_sqrt2, off * inv_sqrt2
        msp.add_line((320 + ox, 120 + oy), (400 + ox, 200 + oy), dxfattribs={"layer": "0"})

    # 5. Nearby true 2-face room wall (80" long, 5.0" apart) MUST still be measured
    msp.add_line((320, 420), (400, 420), dxfattribs={"layer": "0"})
    msp.add_line((320, 425), (400, 425), dxfattribs={"layer": "0"})

    # Masonry hatch is counted separately without breaking wall pairing
    hatch = msp.add_hatch(dxfattribs={"layer": "0"})
    hatch.set_pattern_fill("ANSI32", scale=1.0)
    hatch.paths.add_polyline_path([(60, 100), (160, 100), (160, 105), (60, 105)], is_closed=True)

    sheets = detect_sheets(doc)
    assign = assign_entities_to_sheets(doc, sheets)
    s01 = sheets[0]
    res = measure_paired_wall_centerlines(assign.sheet_entities[s01.sheet_id], s01, wall_layers={"0"})

    by_name = {b["name"]: b for b in res["buckets"]}
    assert res["masonry_hatch_count"] == 1
    assert set(by_name) == {
        "Half-Brick Partition Wall (~115mm / 5 in)",
        "Full-Brick Masonry Wall (~230mm / 9-10 in)",
    }
    half_b = by_name["Half-Brick Partition Wall (~115mm / 5 in)"]
    full_b = by_name["Full-Brick Masonry Wall (~230mm / 9-10 in)"]
    assert half_b["pairs"] == 2
    assert half_b["length_m"] == pytest.approx(round(180.0 * 0.0254, 2), abs=0.01)
    assert full_b["pairs"] == 1
    assert full_b["length_m"] == pytest.approx(round(100.0 * math.sqrt(2.0) * 0.0254, 2), abs=0.01)


def test_measure_floor_areas_edge_cases() -> None:
    """Verify room polygon area, sheet border-inset exclusion, ANSI32/ANSI37 hatch exclusion, and hole subtraction."""
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 1
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (500, 0), (500, 700), (0, 700)], close=True)

    # Border inset spanning >= 78% of sheet width/height -> excluded
    msp.add_lwpolyline([(15, 15), (485, 15), (485, 685), (15, 685)], close=True, dxfattribs={"layer": "FLOOR"})

    # Standalone tiny artifact outside any room (< 2.0 m2) -> excluded
    msp.add_lwpolyline([(40, 40), (60, 40), (60, 60), (40, 60)], close=True, dxfattribs={"layer": "FLOOR"})

    # ANSI32 & ANSI37 masonry hatches on FLOOR layer -> excluded
    for idx, pat in enumerate(("ANSI32", "ANSI37")):
        h = msp.add_hatch(dxfattribs={"layer": "FLOOR"})
        h.set_pattern_fill(pat, scale=1.0)
        y0 = 80 + idx * 90
        h.paths.add_polyline_path([(40, y0), (120, y0), (120, y0 + 70), (40, y0 + 70)], is_closed=True)

    # Closed room 120"x100" (12,000 in^2) minus interior 30"x40" staircase/shaft hole (1,200 in^2) -> 10,800 in^2
    msp.add_lwpolyline([(200, 200), (320, 200), (320, 300), (200, 300)], close=True, dxfattribs={"layer": "FLOOR"})
    msp.add_lwpolyline([(220, 220), (250, 220), (250, 260), (220, 260)], close=True, dxfattribs={"layer": "FLOOR"})

    sheets = detect_sheets(doc)
    assign = assign_entities_to_sheets(doc, sheets)
    s01 = sheets[0]
    area_res = measure_floor_areas(assign.sheet_entities[s01.sheet_id], s01, area_layers={"FLOOR"})

    assert area_res["entity_count"] == 2
    assert area_res["net_area_m2"] == pytest.approx(round(10800.0 * (0.0254 ** 2), 2), abs=0.01)


def test_streamlit_app_views_filters_search_and_downloads(caplog: pytest.LogCaptureFixture) -> None:
    """Exercise all 4 workspace views, None deselection guard, filters, search, downloads, and PyArrow safety."""
    from streamlit.testing.v1 import AppTest

    app_dir = Path(__file__).resolve().parent.parent
    app_file = app_dir / "app.py"

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        at = AppTest.from_file(str(app_file), default_timeout=20)
        at.run()
        assert not at.exception
        assert len(at.metric) >= 4

        # Download buttons exist for boq.xlsx and profile.md when outputs are present
        dl_labels = {d.label for d in at.download_button}
        if (app_dir / "output" / "boq.xlsx").is_file():
            assert "Download BOQ Excel (.xlsx)" in dl_labels
        if (app_dir / "output" / "profile.md").is_file():
            assert "Download profile report (.md)" in dl_labels

        # Exercise pricing filter and category/floor multiselects on Bill of quantities view
        for p_opt in ("Unpriced only", "Priced only", "All"):
            at.segmented_control(key="pricing_filter").set_value(p_opt).run()
            assert not at.exception

        cat_opts = at.multiselect(key="filter_category").options
        floor_opts = at.multiselect(key="filter_floor").options
        if cat_opts:
            at.multiselect(key="filter_category").set_value([cat_opts[0]]).run()
            assert not at.exception
        if floor_opts:
            at.multiselect(key="filter_floor").set_value([floor_opts[0]]).run()
            assert not at.exception

        # Exercise all 4 segmented_control workspace views + None deselection guard
        at.segmented_control(key="workspace_view").set_value("Needs review").run()
        assert not at.exception
        assert len(at.dataframe) >= 1

        at.segmented_control(key="workspace_view").set_value("Traceability and run info").run()
        assert not at.exception
        assert len(at.dataframe) == 3
        total_trace_rows = len(at.dataframe[0].value)
        at.text_input(key="trace_search").set_value("S23").run()
        assert not at.exception
        assert len(at.dataframe[0].value) <= total_trace_rows

        at.segmented_control(key="workspace_view").set_value("Marked sheet previews").run()
        assert not at.exception

        at.segmented_control(key="workspace_view").set_value(None).run()
        assert not at.exception
        assert len(at.dataframe) >= 1
        assert len(at.multiselect) >= 2

        at.segmented_control(key="workspace_view").set_value("Bill of quantities").run()
        assert not at.exception

    pyarrow_warns = [str(w.message) for w in caught if "Conversion failed" in str(w.message)]
    assert not pyarrow_warns
    assert "Conversion failed" not in caplog.text


def _load_app_helpers(app_dir: Path) -> SimpleNamespace:
    """Compile pure helper functions from app.py via AST without triggering Streamlit bare-mode execution."""
    app_path = app_dir / "app.py"
    source = app_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(app_path))
    target_names = {"_discover_default_input", "_sanitize_upload_run"}
    fn_nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in target_names]
    module = ast.Module(
        body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *fn_nodes],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)
    ns: dict[str, Any] = {
        "BASE_DIR": app_dir,
        "Path": Path,
        "Any": Any,
        "hashlib": hashlib,
        "re": re,
    }
    exec(compile(module, str(app_path), "exec"), ns)
    return SimpleNamespace(**{name: ns[name] for name in target_names})


def test_app_helpers_discover_and_sanitize(tmp_path: Path) -> None:
    """Verify _discover_default_input and _sanitize_upload_run path resolution & isolated upload sanitization."""
    real_app_dir = Path(__file__).resolve().parent.parent
    fake_base = tmp_path / "app_root"
    (fake_base / "data" / "input").mkdir(parents=True)

    real_helpers = _load_app_helpers(real_app_dir)
    real_helpers._discover_default_input.__globals__["BASE_DIR"] = fake_base

    # 1. Empty data/input and no config -> None
    assert real_helpers._discover_default_input({}) is None

    # 2. Fallback to data/input/*.dxf then *.dwg (sorted)
    dxf_in = fake_base / "data" / "input" / "b_plan.dxf"
    dxf_in.write_bytes(b"DXF")
    assert real_helpers._discover_default_input({}) == dxf_in
    dwg_in = fake_base / "data" / "input" / "a_plan.dwg"
    dwg_in.write_bytes(b"DWG")
    assert real_helpers._discover_default_input({}) == dwg_in

    # 3. Config relative and absolute overrides take priority
    custom_rel = fake_base / "data" / "custom.dwg"
    custom_rel.write_bytes(b"CUSTOM")
    assert real_helpers._discover_default_input({"input": {"default_file": "data/custom.dwg"}}) == custom_rel
    assert real_helpers._discover_default_input({"input": {"default_file": str(dxf_in)}}) == dxf_in

    # 4. _sanitize_upload_run isolates into runs_root/<slug>_<hash>/ and strips path traversal
    runs_root = tmp_path / "runs"
    run_dir, target_input, run_key = real_helpers._sanitize_upload_run(
        "../../My Project (Rev 2)#1.DXF",
        b"sample-dxf-bytes",
        runs_root,
    )
    assert run_dir.parent == runs_root
    assert target_input.parent == run_dir
    assert target_input.name == "My_Project_Rev_2_1.dxf"
    assert target_input.read_bytes() == b"sample-dxf-bytes"
    assert run_key.startswith("My_Project_Rev_2_1_")

    # Different content produces a distinct isolated run folder
    run_dir2, target_input2, _ = real_helpers._sanitize_upload_run(
        "odd.exe",
        b"different-bytes",
        runs_root,
    )
    assert run_dir2 != run_dir
    assert target_input2.suffix == ".dwg"


def test_tag_fallback_aliases_walls_partial_mixed_units_and_uncounted(tmp_path: Path) -> None:
    """Verify fixes 1-6: tag-based W/V fallback, block_aliases non-overlap, partial walls, no mixed-unit total, assumed/sample labels, uncounted blocks."""
    dxf_path = tmp_path / "fixes_check.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 1
    msp = doc.modelspace()

    s_blk = doc.blocks.new("S")
    s_blk.add_circle((0, 0), radius=4.0)
    b27_blk = doc.blocks.new("27")
    b27_blk.add_circle((0, 0), radius=4.0)
    extra_blk = doc.blocks.new("SOFA_BG")
    extra_blk.add_lwpolyline([(0, 0), (20, 0), (20, 10), (0, 10)], close=True)
    tag_blk = doc.blocks.new("TAG_OPEN")
    tag_blk.add_circle((0, 0), radius=3.0)
    tag_blk.add_attdef("TAG", (0, 0))

    # Sheet S01: 400 x 600 in
    msp.add_lwpolyline([(0, 0), (400, 0), (400, 600), (0, 600)], close=True)
    msp.add_blockref("S", (80, 120))
    msp.add_blockref("27", (220, 120))  # 140 in away -> non-overlapping alias -> 2 showers total
    msp.add_blockref("SOFA_BG", (120, 220))  # uncounted context block -> Needs Review
    msp.add_blockref("TAG_OPEN", (100, 350)).add_attrib("TAG", "W1", (100, 350))
    msp.add_blockref("TAG_OPEN", (160, 350)).add_attrib("TAG", "W1", (160, 350))
    msp.add_blockref("TAG_OPEN", (220, 350)).add_attrib("TAG", "V", (220, 350))
    # Paired parallel 5" wall (100 in = 2.54 m) so workbook has mixed units (Nos + m) + DIMENSION for unit check
    msp.add_line((60, 420), (160, 420), dxfattribs={"layer": "0"})
    msp.add_line((60, 425), (160, 425), dxfattribs={"layer": "0"})
    dim = msp.add_linear_dim(base=(60, 400), p1=(60, 420), p2=(160, 420))
    dim.render()
    doc.saveas(str(dxf_path))

    cfg = {
        "sheets": {
            "floor_display_names": {"first_floor": "First Floor"},
            "approved_sources": {
                "first_floor": {
                    "plumbing": [{"sheet_id": "S01"}],
                    "windows": [{"sheet_id": "S01", "include_blocks": ["wind"], "tag_prefixes": ["W"], "allow_tag_fallback": True}],
                    "ventilators": [{"sheet_id": "S01", "include_blocks": ["vent"], "tag_prefixes": ["V"], "allow_tag_fallback": True}],
                    "walls": [{"sheet_id": "S01", "wall_layers": ["0"]}],
                }
            },
        },
        "extraction": {
            "tag_blocks": ["TAG_OPEN"],
            "furniture_context_blocks": ["SOFA_BG"],
            "block_aliases": {"plumbing": {"27": "S"}},
            "slot_block_allowlist": {"plumbing": ["S"], "windows": ["wind"], "ventilators": ["vent"]},
            "duplicate_overlap_tolerance_in": 1.0,
            "units": {"expected_insunits": 1, "to_meters": 0.0254},
        },
        "output": {"cache_dir": str(tmp_path / "cache")},
    }

    sheets = detect_sheets(doc)
    assign = assign_entities_to_sheets(doc, sheets)
    ext = extract_approved_sheets(doc, assign, sheets, cfg)
    rep = measure_approved_sheets(doc, assign, sheets, ext, cfg)

    # Alias 27->S merged without overlap
    shower = next(it for it in rep.items if it.slot == "plumbing")
    assert shower.quantity == 2.0
    assert shower.block_name == "S + 27"
    assert any(ov.get("status") == "NO_OVERLAP" and ov.get("min_distance_in") == 140.0 for ov in rep.overlay_checks)

    # Tag-based windows & ventilators marked 'tag-based, verify'
    w_row = next(it for it in rep.items if it.slot == "windows")
    v_row = next(it for it in rep.items if it.slot == "ventilators")
    assert w_row.quantity == 2.0
    assert "tag-based, verify" in w_row.resolved_name and "tag-based, verify" in w_row.working
    assert v_row.quantity == 1.0
    assert "tag-based, verify" in v_row.resolved_name

    # Wall marked 'partial'
    wall_row = next(it for it in rep.items if it.slot == "walls")
    assert wall_row.working.startswith("partial:")
    assert "partial" in wall_row.spec_hint

    # Uncounted SOFA_BG block listed in Needs Review with reason
    assert any(nr.slot == "uncounted_block" and "SOFA_BG" in nr.item for nr in rep.needs_review)
    assert rep.reconciliations[0].unaccounted_count == 0

    # Export & verify no mixed-unit TOTAL quantity + Assumed/Sample labels
    ov_path = Path(__file__).resolve().parent.parent / "overrides.yaml"
    cls_map = classify_measured_items(rep.items, cfg, llm=_make_fake_llm({}), overrides_path=ov_path, output_dir=tmp_path / "out")
    rm_path = tmp_path / "rm.xlsx"
    priced = price_items(rep.items, cls_map, rate_master_path=rm_path, fuzzy_threshold=72.0)
    assert all("Assumed / Sample" in r.brand for r in priced if r.unit_price_inr is not None)
    assert all("Sample / Assumed" in r.availability_status for r in priced if r.unit_price_inr is not None)

    out_xlsx = tmp_path / "fixes_boq.xlsx"
    export_boq_workbook(
        out_xlsx,
        priced_rows=priced,
        measurement_report=rep,
        classifications=cls_map,
        run_metadata={"input_file": str(dxf_path), "dxf_file": str(dxf_path), "llm_model": "fake-qwen", "rate_master_path": str(rm_path)},
    )
    wb = load_workbook(out_xlsx, data_only=False)
    ws_boq = wb["BOQ"]
    tot_r = next(r for r in range(2, ws_boq.max_row + 1) if ws_boq.cell(row=r, column=1).value == "TOTAL")
    assert ws_boq.cell(row=tot_r, column=9).value == "N/A (Mixed units)"
    assert ws_boq.cell(row=tot_r, column=10).value == "Mixed"
    wb.close()

    meas_json = tmp_path / "meas.json"
    meas_json.write_text(json.dumps({"reconciliations": [{"sheet_id": "S01", "unaccounted_count": 0}]}), encoding="utf-8")
    vrep = validate_boq_workbook(out_xlsx, meas_json)
    assert vrep.passed is True, vrep.checks


