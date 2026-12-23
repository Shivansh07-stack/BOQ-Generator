# Automated CAD (DWG/DXF) to Priced BOQ Generator

A sheet-first CAD-to-BOQ pipeline in Python that converts AutoCAD `.dwg` / `.dxf` drawings into a traceable, formula-driven Excel Bill of Quantities (`output/boq.xlsx`) with visual verification overlays (`output/marked/*.png`) and an interactive Streamlit dashboard (`app.py`).

## Core Engineering Principle

> **Code measures. Local LLM classifies. Rate master prices.**  
> The LLM never computes, estimates, or alters any quantity, dimension, or price.

---

## Key Capabilities

- **DWG to DXF & Drawing Profiling (`cad/convert.py`, `cad/profile_dwg.py`)**: Converts AutoCAD `.dwg` via `ezdxf.addons.odafc` (ODA File Converter) and profiles `$INSUNITS`, layers, blocks, entity types, layouts, xrefs, frozen/off layers, and proxy objects (`output/profile.md`).
- **Sheet-First Indexing (`cad/sheets.py`, `cad/sheet_index.py`)**: Detects individual drawing frames in multi-sheet modelspace drawings (`80` sheets on the sample DWG), assigns every entity to its sheet, renders per-sheet PNGs (`output/sheets/*.png`), and builds `output/sheet_index.xlsx` from CAD text + `config.yaml` discipline rules.
- **Approved-Sheet Extraction & Geometric Context (`cad/extract.py`, `cad/context.py`)**:
  - Recursively expands nested blocks, arrayed `MINSERT` grids, mirroring (`xscale < 0` / inverted extrusion), rotation, and anonymous `*U...` blocks.
  - Detects legend frames (`LEGEND`, `SANITARY LEGEND:-`) and title/grid markers geometrically and excludes them cleanly.
- **Deterministic Measurement, Walls, Floor Areas & Cross-Checks (`measure/` package)**:
  - Verifies `$INSUNITS` and `DIMSTYLE` against real CAD `DIMENSION` entities (`339` checked) and physical door widths before converting inches to `m` and `m²`.
  - Runs config-driven spatial overlay checks (`S31`/`S32` ceiling `light` vs `S20`/`S21` wall `LINGHT`), pairs door blocks with tags (`D1`/`D2`/`D3`), cross-checks windows/ventilators against `W`/`V` tags, and parses switchboard callouts (`SB*` INSERTs + free `MTEXT`) into `MSB` boxes and individual switches/sockets without double counting rating headers.
  - **Masonry Walls (`measure_paired_wall_centerlines`)**: Pairs parallel opposite wall `LINE` faces within `0.09–0.30 m` (`~3.5–12 in`) into half-brick (`~115mm`) and full-brick (`~230mm`) centreline lengths (`m`), excluding sheet border lines, disjoint `ANSI32`/`ANSI37` masonry hatches, and `>= 3` equally-spaced parallel repeating stair/ramp line series (`7` BOQ rows, `179.97 m` total across `S23`/`S33`/`S44`/`S53`).
  - **Floor Carpet Areas (`measure_floor_areas`)**: Computes net closed room/slab polygon areas minus interior voids/shafts (`m²`) via `shapely`, filtering sheet border insets (`>= 78%` sheet span), tiny artifacts, and `ANSI32`/`ANSI37`/`AR-CONC` hatches. Logs `0` BOQ rows on the sample drawing because no closed room polylines exist (`5` `Needs Review` entries: `4` per-floor + `1` global excluded scope).
  - Deduplicates overlapping inserts, excludes exploded `PDF_Geometry`/`PDF6_-CG-P-*` pipe & wiring linework (`"not measured: exploded geometry"`), and reconciles **100% of entities** per visited sheet (`unaccounted = 0` across all `13` sheets).
- **Local Hugging Face GPU Classification (`llm/classify.py`)**:
  - Runs 4-bit NF4 quantized local models (`Qwen/Qwen3-4B` primary with automatic Windows virtual-commit / OOM fallback to `Qwen/Qwen2.5-1.5B-Instruct`) strictly on CUDA GPU with explicit `dtype=dtype` weight loading (prevents unquantized `float32` staging OOM on 4 GB GPUs), GTX 16xx `float16`/`float32` stability probe, `enable_thinking=False`, and `do_sample=False` (no silent CPU fallback; no Gemini, OpenAI, or Claude/Anthropic SDKs).
  - Uses `PROMPT_VERSION = "v3"`, deduplicates unique items across floors (`42` unique keys across `115` rows), enforces Pydantic JSON validation with `1` retry and on-disk caching (`cache/classify_cache.json`), always prioritizes `overrides.yaml`, and flags uncertain/mismatched items to `Needs Review`.
- **Spec-Locked Rate Master Pricing & Excel Export (`export/pricing.py`, `export/excel.py`, `export/validate.py`)**:
  - Matches compatible unit + category + spec tokens (`16A` vs `5A`, module box sizes, door widths) before fuzzy name matching (`rapidfuzz`). Drawing/override brands take precedence over rate-master brands. Invented rates in `data/rate_master.xlsx` are explicitly labelled `SAMPLE RATE`.
  - Exports 5-sheet `output/boq.xlsx` (`BOQ`, `Needs Review`, `Traceability`, `Sheet Index`, `Run Info`) with live Excel `=IF(ISNUMBER(...))`, `=SUMIF(...)`, and `=SUM(...)` formulas, zero silently empty data cells, unpriced row highlighting, and post-export validation via `python -m export.validate`.
- **Marked-Up Sheet Overlays (`output/marked/*.png`) & Streamlit Dashboard (`app.py`)**:
  - Renders `13` color-coded marked-up PNGs (`output/marked/S*_marked.png`) highlighting counted entity handles by discipline (green=electrical, blue=plumbing, red=doors, purple=windows, cyan=ventilators, amber=walls).
  - `app.py` provides DWG/DXF upload into **isolated run directories** (`output/runs/<slug>_<hash>/`) so precomputed sample deliverables under `output/` are never overwritten, workspace switching (`Sample output` vs `Uploaded run`), 4 segmented views (`Bill of quantities`, `Needs review`, `Traceability and run info`, `Marked sheet previews`), category/floor/pricing filters, an Altair cost chart, handle/block search, side-by-side clean vs marked-up PNG previews, and Excel/profile downloads.

---

## Prerequisites

1. **Python 3.10+** (verified on Python `3.14.6`).
2. **NVIDIA CUDA GPU** (verified on NVIDIA GeForce GTX 1650, `4,095.7 MiB` VRAM, CUDA `12.6` PyTorch build) for live local LLM inference. *(Offline `pytest` unit tests use a deterministic fake LLM and run without a GPU.)*
3. **ODA File Converter** (only required when passing `.dwg` files; `.dxf` files run without it). Tested with `ODAFileConverter 27.11.0`. Set its path in `config.yaml` (`conversion.odafc_path`) if installed in a non-default location.

---

## Setup

From the `boq/` directory:

```powershell
# 1. Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install pinned dependencies (requirements.txt includes PyTorch cu126 extra index URL and pytest)
pip install -r requirements.txt

# 3. Optional: copy .env.example to .env (HF_TOKEN if downloading gated HF models)
copy .env.example .env
```

`requirements.txt` pins all direct runtime and test dependencies (`ezdxf==1.4.5`, `shapely==2.2.0`, `pandas==3.1.2`, `torch==2.14.1+cu126`, `transformers==5.27.1`, `bitsandbytes==0.51.0`, `accelerate==1.16.0`, `pydantic==2.14.4`, `rapidfuzz==4.0.1`, `openpyxl==3.1.5`, `matplotlib==3.11.2`, `streamlit==1.69.0`, `python-dotenv==1.2.4`, `PyYAML==6.0.5`, `pytest==9.2.0`; `altair==6.4.0` is installed automatically by `streamlit==1.69.0`).

---

## CLI & UI Execution Steps

Run the pipeline stage by stage or end-to-end from inside `boq/`:

```powershell
# Stage 1: Convert DWG -> DXF and profile units/layers/blocks
python main.py data/input/DD_GOSWAMI_31-01-2026_5494.dwg --step profile

# Stage 2: Detect sheets, render PNGs, and build output/sheet_index.xlsx
python main.py data/input/DD_GOSWAMI_31-01-2026_5494.dwg --step index --reuse-dxf

# Stage 3: Extract approved sheets, verify units, measure & reconcile entities
python main.py data/input/DD_GOSWAMI_31-01-2026_5494.dwg --step measure --reuse-dxf --skip-render

# Stage 4: Classify unique items via overrides.yaml + local GPU LLM
python main.py data/input/DD_GOSWAMI_31-01-2026_5494.dwg --step classify --reuse-dxf --skip-render

# Stage 5: Price against data/rate_master.xlsx, export output/boq.xlsx (keeps existing marked PNGs when --skip-render is passed; omit --skip-render to refresh all marked PNGs)
python main.py data/input/DD_GOSWAMI_31-01-2026_5494.dwg --step boq --reuse-dxf --skip-render

# Standalone GPU LLM smoke test (VRAM check + single JSON item)
python -m llm.classify --test

# Standalone post-export workbook audit & 10 traceable sample rows
python -m export.validate

# Offline automated tests (no GPU or API key required)
python -m pytest -v

# Launch interactive Streamlit UI (upload DWG/DXF, filter BOQ, inspect marked PNGs, download Excel)
streamlit run app.py
```

*(Note: `--step boq` automatically regenerates `output/measurements.json` and `output/boq.xlsx`; passing `--skip-render` keeps existing `output/sheets/*.png` and existing `output/marked/*.png` files as-is and only renders missing marked PNGs, whereas omitting `--skip-render` refreshes all `output/marked/*.png` overlays.)*

---

## Verified Final Outputs & Row Counts

All checks below were executed on `data/input/DD_GOSWAMI_31-01-2026_5494.dwg` after the final edits:

### 1. Automated Test Suite (`.\.venv\Scripts\python.exe -m pytest -v`)
- **Result**: `18 passed` (`tests/test_pipeline.py`), covering `requirements.txt` CUDA index, Ceiling Light classification regression + retry/cache, unset `$INSUNITS` failure, config-driven `cad/sheet_index.py`, end-to-end synthetic DXF (`MINSERT`, nested/mirrored, `*U` anonymous, legend exclusion, bulge length, area minus holes, overrides, brand priority, live Excel formulas), `measure_paired_wall_centerlines` (orthogonal/diagonal pairs, thickness bounds, `>= 3` stair/ramp exclusion), `measure_floor_areas` (border inset & `ANSI32`/`ANSI37` hatch exclusion, hole subtraction), `export/validate.py` pass + 5 failure mutations (including `mixed_unit_total_qty`), headless Streamlit `AppTest` across all 4 segmented views with zero PyArrow warnings, and end-to-end checks for tag-based `W`/`V` fallback, `block_aliases`, `partial` walls, `N/A (Mixed units)` total guard, `Assumed / Sample` labels, and `uncounted_block` reporting.

### 2. Local GPU LLM Smoke Test (`.\.venv\Scripts\python.exe -m llm.classify --test`)
- **Commit Guard & Model**: `Qwen/Qwen3-4B` skipped cleanly on Windows (`5834 MiB free commit < 7200 MiB required`) -> loaded `Qwen/Qwen2.5-1.5B-Instruct` (`compute_dtype=float16`, `device=cuda:0 (NVIDIA GeForce GTX 1650)`). *(Baseline GPU probe prior to package split; `python -m llm.classify --help` verified post-refactor.)*
- **VRAM Usage**: `allocated=1118.6 MiB | reserved=1160.0 MiB | peak=1125.1 MiB / 4095.7 MiB total` (post-inference `allocated=1108.1 MiB`).
- **Output**: Valid JSON `{"material_name": "Ceiling Light Fixture", "category": "Electrical", "spec": "LED Ceiling Light Point", "is_material": true, "confidence": 0.95}`.

### 3. Workbook Audit & Live Excel Formula Recalculation (`.\.venv\Scripts\python.exe -m export.validate` + Excel COM `CalculateFullRebuild()`)
- **`python -m export.validate` Result**: `PASS` (`10/10` checks passed, `0` empty data cells, no mixed-unit total quantity, `freeze_panes=A2`, `13/13` sheets with `unaccounted=0`).
- **Workbook Row Counts (`output/boq.xlsx`)**:
  - `BOQ`: **`115` line rows** (`112` `SAMPLE RATE (Market Est.)`, `3` unpriced `Speaker Switch` rows with `Availability Status = "Not found"`), `4` `SUBTOTAL` rows, `1` `TOTAL` row (`N/A (Mixed units)`).
  - `Needs Review`: **`168` rows** (`121` `uncounted_block` summary entries across the 13 approved sheets + `47` audit/exclusion/unpriced entries: missing Basement/Ground Electrical sheets, missing 1F Slab Downlights, exploded pipe/wiring exclusions, `4` Brickwork Wall Coverage Caveat rows, `4` per-floor + `1` global Floor Carpet Area rows, Rebar exclusion, `S33` `D2` mismatch, duplicate overlaps, stray outside-sheet inserts, unpriced items).
  - `Traceability`: **`115` rows** (`54` `override`, `61` `cache` across `42` unique keys, each with CAD entity handles).
  - `Sheet Index`: **`80` sheets**.
  - `Run Info`: **`46` rows below header** (`42` non-empty metadata/audit rows; `13` visited approved/cross-check sheets with `unaccounted_count = 0`).
- **Live Excel Category Subtotals & Grand Total (`0` formula errors)**:
  - `Doors & Windows`: `23` rows | Qty `115` Nos | Subtotal **`INR 1,202,600.00`** (`0` unpriced)
  - `Electrical`: `62` rows | Qty `1,037` Nos | Subtotal **`INR 483,505.00`** (`3` unpriced)
  - `Masonry & Walls`: `7` rows | Qty `179.97` m | Subtotal **`INR 371,430.00`** (`0` unpriced)
  - `Plumbing & Sanitary`: `23` rows | Qty `182` Nos | Subtotal **`INR 634,580.00`** (`0` unpriced)
  - **Grand Total**: Qty `N/A (Mixed units)` (`Unit: Mixed`) | **`INR 2,692,115.00`** (`3` unpriced)
- **Marked-Up PNGs (`output/marked/*.png`)**: `13` files (`S01`: 143, `S09`: 6, `S20`: 152, `S21`: 152, `S23`: 48, `S31`: 106, `S32`: 106, `S33`: 73, `S34`: 48, `S44`: 83, `S45`: 54, `S53`: 81, `S54`: 54 marked handles).

---

## Repository Structure & Key Outputs

| File / Folder | Purpose |
|---|---|
| `main.py` | End-to-end CLI orchestrator (`profile`, `index`, `measure`, `classify`, `boq`) |
| `app.py` | Streamlit dashboard (isolated upload runs under `output/runs/`, 4 segmented views, filters, marked PNG viewer, Excel/profile downloads) |
| `.streamlit/config.toml` | Light theme and widget border configuration for `app.py` |
| `cad/` (`convert.py`, `profile_dwg.py`, `sheets.py`, `sheet_index.py`, `context.py`, `extract.py`) | DWG-to-DXF via ODA File Converter, DXF audit profile, multi-sheet segmentation & PNG overlays, config-driven sheet index, legend/tag context, and recursive nested/`MINSERT`/`*U` extractor |
| `measure/` (`models.py`, `units.py`, `checks.py`, `switchboards.py`, `geometry.py`, `pipeline.py`) | Measurement dataclasses, `$INSUNITS`/`DIMENSION` unit verification, overlay & tag cross-checks, switchboard parser, paired wall centrelines & floor areas, and 100% entity reconciliation |
| `llm/` (`classify.py`) | Local 4-bit NF4 GPU classifier (`Qwen3-4B` -> `Qwen2.5-1.5B-Instruct`), `PROMPT_VERSION="v3"`, `dtype` + Windows commit guard, overrides, symbol crops & disk cache |
| `export/` (`pricing.py`, `excel.py`, `validate.py`) | Unit/spec-locked `rapidfuzz` pricing, 5-sheet live-formula Excel exporter, and workbook formula/reconciliation auditor |
| `config.yaml` / `overrides.yaml` | Approved source sheet matrix, layer/discipline rules, manual material overrides |
| `data/rate_master.xlsx` | Reference unit prices (INR) explicitly labelled `SAMPLE RATE` |
| `cache/classify_cache.json` | Disk cache of Pydantic-validated local LLM classifications |
| `output/boq.xlsx` | Final 5-sheet Bill of Quantities workbook (`115` BOQ rows, `INR 2,692,115.00`) |
| `output/profile.md` / `output/sheet_index.xlsx` | DXF audit profile and 80-sheet index workbook |
| `output/measurements.json` / `output/classified.json` | Intermediate measured quantities and classification outputs |
| `output/sheets/*.png` | `80` clean per-sheet rendered PNGs |
| `output/marked/*.png` | `13` marked-up approved sheet overlays with counted items circled and walls highlighted |
| `output/runs/` | Isolated run folders (`<slug>_<hash>/`) created by Streamlit file uploads |
| `tests/test_pipeline.py` | Offline synthetic DXF, `export/validate.py`, wall/area, and Streamlit `AppTest` suite (`18` tests) |
