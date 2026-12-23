# Technical Documentation — Automated CAD to BOQ Prototype

## 1. Engineering Approach: Sheet-First Pipeline

Inspection of `data/input/DD_GOSWAMI_31-01-2026_5494.dwg` (AutoCAD 2018 / `AC1032`, 73,983 modelspace entities, `$INSUNITS = 1` Inches) revealed a common real-world CAD issue: **80 drawing sheets are laid out side-by-side inside Modelspace**, while Paper Space layouts (`Layout1`, `Layout2`) are empty. Floor plans repeat identically or across older PDF-imported revisions (for example, `S34`, `S35`, `S36` all depict First Floor plans, and `S02` is an older PDF-imported electrical layout vs `S01`). Counting entities globally across the entire DXF overcounts materials by `3x–5x`.

To solve this accurately while obeying the **Core Rule** (*code measures, local LLM interprets, price list prices*), the pipeline follows a **Sheet-First** architecture:

```
DWG ──▶ ODA File Converter ──▶ DXF + profile.md
                                      │
                                      ▼
                     Sheet Detection (80 bounds) & PNGs (output/sheets/)
                                      │
                                      ▼
                  Text/Rule Indexing ──▶ sheet_index.xlsx
                                      │
                                      ▼
           Approved Sheet Matrix (config.yaml, per floor & slot)
                                      │
          ┌───────────────────────────┴───────────────────────────┐
          ▼                                                       ▼
  cad/extract.py + cad/context.py                         measure/ (package)
  - Nested & MINSERT expansion                            - units.py: $INSUNITS & DIMENSION check
  - Negative scale mirroring                              - checks.py: overlays, tag checks & entity audit
  - *U anonymous resolution                               - switchboards.py: SB callout parser
  - Legend box exclusion                                  - geometry.py: bulges, wall centrelines, areas
          │                                               - pipeline.py: measurement orchestration
          └───────────────────────────┬───────────────────────────┘
                                      ▼
       llm/classify.py (Unique items -> overrides.yaml -> 4-bit GPU LLM + cache)
                                      │
                                      ▼
               export/pricing.py (rate_master.xlsx: Unit + Spec + RapidFuzz)
                                      │
                                      ▼
    export/excel.py + cad/sheets.py + export/validate.py ──▶ output/boq.xlsx + marked/*.png
                                      │
                                      ▼
             app.py (Streamlit dashboard, isolated upload runs, previews)
```

- **Modular Package Structure (`boq/`)**:
  - `main.py` & `app.py`: CLI orchestrator and Streamlit review dashboard at package root.
  - `cad/`: CAD conversion (`convert.py`), profiling (`profile_dwg.py`), sheet detection & PNG overlays (`sheets.py`), sheet indexing (`sheet_index.py`), legend/tag context (`context.py`), and recursive entity extraction (`extract.py`).
  - `measure/`: Shared models (`models.py`), `$INSUNITS` check (`units.py`), geometric lengths/walls/areas (`geometry.py`), overlay/tag checks & 100% reconciliation (`checks.py`), switchboard callout parser (`switchboards.py`), and orchestration (`pipeline.py`).
  - `llm/`: Isolated CUDA 4-bit NF4 classifier & review cropper (`classify.py`).
  - `export/`: Spec-locked pricing (`pricing.py`), 5-sheet live-formula Excel writer (`excel.py`), and post-export auditor (`validate.py`).

---

## 2. Sample Drawing Audit & Handling of Edge Cases

1. **Units & Scale Verification (`measure/units.py`)**:
   - `$INSUNITS = 1` (Inches, `1 in = 0.0254 m`).
   - `DimStyle STANDARD$0` confirms `DIMLUNIT = 4` (Architectural feet/inches), `DIMLFAC = 1.0`.
   - Verified directly against `339` `DIMENSION` entities on approved sheets (`min = 4.93"`, `median = 36.00"`, `max = 158.05" = 4.01 m`) and physical door leaf widths (`median = 31.27" = 0.79 m`). Unset units (`$INSUNITS = 0`) raise `UnitVerificationError` and halt cleanly.
2. **Duplicate Revisions & Electrical Slab Overlay**:
   - Second Floor (`S20` Electrical Plan + `S31` Slab Electrical Plan) and Third Floor (`S21` + `S32`) both contain wall lights (`LINGHT`: `76`), while `S31`/`S32` add ceiling `FAN` (`9`) and slab downlights (`light`: `97`).
   - Config-driven centroid-registered overlay (`extraction.overlay_checks` in `config.yaml` -> `check_overlay_coincidence`) confirmed `0` coincident points within `12 in` between `light` (`97`) and `LINGHT` (`76`), with minimum separation `16.21 in` (`max_anchor_residual_in = 3.097 in`). Therefore `S31`/`S32` are filtered to `FAN` and `light` only, avoiding `LINGHT` double counts.
   - No First Floor Slab Electrical Plan exists anywhere in the 80 sheets (`S01` combines wall + ceiling fan/cove; `light` is `0` on 1F). Logged explicitly in `Needs Review`.
3. **Legends, Title Blocks, Block Aliases & Duplicate Overlapping Inserts**:
   - `S34` (`SANITARY LEGEND:-`) encloses 10 legend blocks (`A$C133283c4`, `WP`, `V.P`, `R.W.P`, `B.D.P`, `DWS`, `FWS`, `HWS`, `FWR`, `HWR`) at `X ≈ 20957`, physically separated from floor fixtures (`X >= 21138`). `cad/context.py` detects legend boxes geometrically around `*LEGEND*` headings (closed `LWPOLYLINE` or connected `LINE` tables) and excludes all interior symbols.
   - **Block `"27"` -> `"S"` Shower Alias (`extraction.block_aliases.plumbing: {"27": "S"}`)**: On `S23` (`Ground Floor` Plumbing), `2` upper-right toilet shower blocks named `"27"` (`529DD`, `529E3`) are mapped via `config.yaml` into canonical `"S"` alongside `2` `"S"` blocks (`52BC0`, `52BC3`), producing `4 Nos` of `Shower Mixer Set & Overhead Rose` (`NO_OVERLAP`, minimum center distance `418.27 in`, `0` pairs within `extraction.duplicate_overlap_tolerance_in = 1.0 in`, logged in `Run Info`). `S34`, `S45`, and `S54` contain `0` `"27"` blocks.
   - Exact/near-overlapping duplicate inserts within `extraction.duplicate_overlap_tolerance_in = 1.0 in` are deduplicated to prevent double counting and flagged in `Needs Review` (`S01 LINGHT 3B6D8` over `3925E` at `0.00 in`; `S34 FLOOR TRAPE 508A8` `0.78 in`, `NAANI TRAPE 508AE/508B0` `0.30/0.84 in`).
4. **Doors, Windows & Ventilators (`doors`, `windows`, `ventilators`)**:
   - `DOOR 1` scale correlates cleanly with `door tag 50` attributes (`D1` 1F–3F `42" / 1.07 m`; `GF D1` & `D3` `36" / 0.92 m`; `D2` toilet `30" / 0.76 m`).
   - `S33` (`First Floor`) has `16` door blocks vs `17` tags (`5ABC3` orphan `D2` near `TOI.3`), flagged in `Needs Review`.
   - Ground Floor Windows/Ventilators use `INSERT` blocks from `S09` (`wind: 3`, `vent: 1`, `vent2: 2`, matching `S23` `W1: 3`, `V: 3` tags). On First (`S33`), Second (`S44`), and Third (`S53`) Floors, `0` opening blocks exist (drawn as wall lines + `door tag 50`), so `allow_tag_fallback: true` in `config.yaml` counts unique deduplicated `W`, `W1`, and `V` tags (`+49 Nos` total: `S33` `W:1, W1:6, V:8`; `S44` & `S53` `W:2, W1:6, V:9`) while omitting coincident duplicate ventilator stamps on `S44` (`5CA4C`) and `S53` (`5E905`). Every tag-counted row is marked **`"tag-based, verify"`** in `Material Name`, `Spec`, `Measurement`, and `Needs Review`, and its tag handles move to `counted` on `output/marked/S*_marked.png`.
5. **Switchboard Callout Parsing (`T.V` vs `SB*`)**:
   - Block `T.V` is a `54.38" x 7.01"` architectural TV display unit (not an electrical outlet symbol); TV electrical control points are called out on `SB5` (`Switch(TV)`, `Switch (Speaker)`).
   - Electrical sheets (`S01`: `67` boards; `S20`/`S21`: `76` boards) split switchboards cleanly between `SB*` block `INSERT`s (`SB1`, `SB1-1`, `SB2`, `SB3`, `SB5`) and unblocked `MTEXT` callout tables (`SB1..SB6`) without spatial overlap (`min sep = 18.7 in`). Rating lines (`5Amp/s`, `16 Amp/s`) sit identically above every switch/socket group and are parsed strictly as rating metadata—never counted as duplicate sockets/switches. Spelling typos/aliases (such as `agjes` -> Exhaust Fan) and legend table headers (`DESCRIBTION`) live in `config.yaml` (`extraction.switchboard_callouts`).
6. **Exploded PDF Linework & Unbuilt Scopes**:
   - Layers `PDF_Geometry` and `PDF6_-CG-P-*` contain fragmented PDF-imported polylines/solids rather than connected conduit/pipe networks. Per design policy, linear pipe/wiring lengths are not measured from exploded primitives and are listed in `Needs Review` as `"not measured: exploded geometry"`. Missing Basement / Ground Electrical sheets are worded `"not found in the indexed sheets"`.
7. **Masonry Wall Centreline Measurement (`measure/geometry.py` — `measure_paired_wall_centerlines`)**:
   - Approved wall slots (`S23`, `S33`, `S44`, `S53`) pair parallel opposite `LINE` faces on layer `0` within `0.09–0.30 m` (`~3.5–12 in`, `angle_tol_deg = 2.0`, `min_len_in = 18.0`, `min_overlap_in = 12.0`), excluding lines within `18 in` of sheet borders.
   - **Repeating Stair/Ramp Parallel-Series Guard**: Sequences of `>= 3` aligned, equal-length, equally-spaced parallel lines (gap within `[0.8 * min_thick, 1.3 * max_thick]`, step variation `<= 2.5 in`) are detected and excluded before pairing. This eliminates false-positive wall matches on stair treads and diagonal entrance ramps (such as bottom-left Reception on `S23`) while preserving true 2-face adjacent room walls.
   - **Measured Totals (`7` BOQ rows, `179.97 m`, `INR 371,430.00`)**:
     - `S23` (Ground Floor): `7` pairs (`14` handles), Half-Brick `24.89 m` (`avg 127mm / ~5.0 in`), `12` `ANSI32`/`ANSI37` hatches excluded.
     - `S33` (First Floor): `21` pairs (`42` handles) = `3` Full-Brick (`3.81 m`, `avg 169mm / ~6.7 in`) + `18` Half-Brick (`45.76 m`, `avg 123mm / ~4.8 in`) = `49.57 m`, `15` hatches excluded.
     - `S44` (Second Floor): `24` pairs (`48` handles) = `5` Full-Brick (`5.16 m`) + `19` Half-Brick (`49.60 m`) = `54.76 m`, `10` hatches excluded.
     - `S53` (Third Floor): `23` pairs (`46` handles) = `5` Full-Brick (`5.16 m`) + `18` Half-Brick (`45.59 m`) = `50.75 m`, `10` hatches excluded.
   - All `7` wall rows are marked **`partial`**, and the `3` `~230mm` / Full-Brick rows (`S33`: `3.81 m`, `S44`: `5.16 m`, `S53`: `5.16 m`) are relabelled **`"thickness uncertain (avg 169mm)"`**: along the `10-in` (`254 mm`) bottom front exterior wall, the `W` (`84.00"`) and `V` (`24.00"`) window/ventilator openings contain 2 intermediate parallel glazing/mullion lines spaced at thirds (`10 / 3 = 3.3333 in` < `3.54 in` `min_thick_in`), causing adjacent faces/glazing lines to skip one step and pair at `2 x 3.3333 = 6.6667 in` (`169.33 mm > 6.5 in` bucket cutoff), while differing segment lengths (`259.97"`, `172.10"`, `84.00"`, `24.00"`) bypassed the equal-length `>= 3` repeating-series guard.
   - Each floor emits a `Brickwork Wall Coverage Caveat` row in `Needs Review` noting that disjoint `ANSI32`/`ANSI37` masonry hatches are excluded to prevent double counting (and noting the `169mm` finding on `S33`, `S44`, `S53`).
8. **Floor Carpet Area Measurement (`measure/geometry.py` — `measure_floor_areas`)**:
   - Uses `closed_polylines_area_minus_holes` (Shapely containment parity) to compute net room/slab areas minus enclosed shafts/voids (`m²`).
   - Excludes sheet border insets (`w >= 0.78 * sheet_w` or `h >= 0.78 * sheet_h`), small non-room standalone boxes (`< 2.0 m²` or `< 25.0 m²` on generic layer `0`), and `ANSI32`/`ANSI37`/`AR-CONC` masonry/concrete hatches.
   - On `S23`, `S33`, `S44`, and `S53`, no closed room/floor-finish polylines exist (`0` BOQ rows), so all `4` floors plus `1` global excluded-scope entry (`5` `Needs Review` rows total) explicitly report `"not measured: no closed room/floor-finish polylines (sheet border insets & masonry ANSI32/ANSI37 hatches excluded)"`.
9. **Pricing Labels, Subtotal Units, Uncounted-Block Audit & Streamlit Dashboard (`export/pricing.py`, `export/excel.py`, `measure/checks.py`, `app.py`)**:
   - **Assumed / Sample Labels**: Every rate-master matched row explicitly appends `(Assumed / Sample)` to `Brand` and `(Sample / Assumed)` to `Availability Status` (unless a brand was found in drawing text/`overrides.yaml`); unpriced `Speaker Switch` rows keep `Not specified (assumed N/A)` and `Not found`.
   - **Uniform Subtotal Units & Non-Mixed Grand Total**: Category `SUBTOTAL` rows show each category's uniform unit (`115 Nos`, `1,037 Nos`, `179.97 m`, `182 Nos`) whenever all lines in that category share a unit (showing `N/A (Mixed units)` only if mixed), and the Grand `TOTAL` row displays `Quantity = N/A (Mixed units)` (`Unit = Mixed`) instead of summing `Nos + m`.
   - **Uncounted-Block Audit in `Needs Review`**: After per-sheet entity reconciliation, every uncounted top-level `INSERT` across the `13` approved sheets (`logo`, `A$C6670421E`, `AAA`/`GRID`, furniture/background context, `S34` legend blocks, companion-sheet exclusions, and `door tag 50` markers) is grouped cleanly into `121` `uncounted_block` rows in `Needs Review` (bringing `Needs Review` to `168` rows total with handles and reasons).
   - **Marked-Up Overlays & UI**: `render_marked_up_sheets` generates `13` high-resolution overlays (`S01`, `S09`, `S20`, `S21`, `S23`, `S31`, `S32`, `S33`, `S34`, `S44`, `S45`, `S53`, `S54`) circling counted inserts (including `27` showers on `S23` and `W`/`V` tags on `S33`/`S44`/`S53`) and highlighting counted wall `LINE` handles in amber. `app.py` follows Streamlit design conventions (`.streamlit/config.toml` light theme, sentence case, `width="stretch"`, `st.cache_data` keyed by `(path, mtime)`, PyArrow-safe numeric coercion), isolates uploaded DWG/DXF runs under `output/runs/<slug>_<hash>/`, and exposes `4` segmented views (`Bill of quantities`, `Needs review`, `Traceability and run info`, `Marked sheet previews`).

---

## 3. Libraries Used & Design Rationale

Pinned in `requirements.txt` (verified with `pip check` -> `No broken requirements found`):

| Library | Installed Version | Role & Why Chosen |
|---|---|---|
| `ezdxf` | `1.4.5` | DXF parsing, `odafc` DWG conversion, `Matrix44` transforms, bulge arcs, PNG drawing without AutoCAD GUI |
| `shapely` | `2.2.0` | Polygon containment & boolean hole subtraction (`outer - islands`) for net floor/room areas |
| `pandas` | `3.1.2` | Tabular `rate_master.xlsx` & `boq.xlsx` ingestion with NaN normalization |
| `torch` | `2.14.1+cu126` | CUDA 12.6 PyTorch backend for local 4-bit LLM execution on GTX 1650 |
| `transformers` | `5.27.1` | Local Hugging Face model/tokenizer loading (`Qwen/Qwen3-4B` / `Qwen/Qwen2.5-1.5B-Instruct`) |
| `bitsandbytes` | `0.51.0` | 4-bit NF4 double-quantized weights fitting inside 4 GB VRAM |
| `accelerate` | `1.16.0` | Device placement (`device_map={"": 0}`, `low_cpu_mem_usage=True`) |
| `pydantic` | `2.14.4` | Strict JSON schema validation (`0.0 <= confidence <= 1.0`, string coercion, retry trigger) |
| `rapidfuzz` | `4.0.1` | Fast token-set fuzzy material matching against `rate_master.xlsx` paired with unit/spec locks |
| `openpyxl` | `3.1.5` | Multi-sheet Excel BOQ & Index writer with native `=IF`, `=SUMIF`, `=SUM` formulas & styling |
| `matplotlib` | `3.11.2` | Clean sheet PNG, symbol crop, and marked-up overlay PNG rendering |
| `PyYAML` | `6.0.5` | Externalized `config.yaml` and `overrides.yaml` rules (zero hardcoded sample names in Python) |
| `python-dotenv` | `1.2.4` | Optional `.env` loading (`HF_TOKEN`, `ODAFC_PATH`) |
| `streamlit` | `1.69.0` | Interactive upload, filterable BOQ, chart (`altair==6.4.0` transitive), marked PNG viewer & Excel download |
| `pytest` | `9.2.0` | Deterministic synthetic-DXF, validator, geometry, and headless `AppTest` verification suite |

---

## 4. Local LLM Setup, Prompt Design & GTX 1650 Guardrails

- **Hardware Constraints**: NVIDIA GeForce GTX 1650 (`4,095.7 MiB` dedicated VRAM) on a Windows host with 8 GB physical RAM.
- **Loading, `dtype` Fix & Stability Guardrails (`llm/classify.py`)**:
  1. **Explicit `dtype=dtype`**: `AutoModelForCausalLM.from_pretrained(..., dtype=dtype, quantization_config=bnb_config, device_map={"": 0}, low_cpu_mem_usage=True, use_kernels=False)` prevents `transformers==5.27.1` from staging unquantized `float32` buffers (~1.05+ GiB extra) during 4-bit NF4 initialization.
  2. **Windows Commit Guard**: Checks `GlobalMemoryStatusEx` before mapping `>3B` primary shards (`Qwen/Qwen3-4B` requires `>= 7200 MiB` free virtual commit); when free commit is below threshold (e.g., `5834 MiB` observed on `python -m llm.classify --test`), switches directly to `Qwen/Qwen2.5-1.5B-Instruct` at **`1,118.6 MiB` allocated / `1,125.1 MiB` peak VRAM** (`1,108.1 MiB` post-inference).
  3. **Strict CUDA Placement**: Refuses silent CPU fallback by asserting every parameter satisfies `p.device.type == "cuda"`.
  4. **GTX 16xx `float16`/`float32` Probe**: Runs a short deterministic probe (`do_sample=False`, `enable_thinking=False`, `output_scores=True`), checks logits for `NaN`/`Inf` and output for valid JSON without `\ufffd`, and automatically falls back to `float32` if `float16` overflows.
  5. **Process Isolation**: `main.py --step classify` invokes `python -u -m llm.classify` as a clean subprocess so `ezdxf` CAD AST memory does not compete with CUDA commit.
- **Prompt Design (`PROMPT_VERSION = "v3"`)**:
  - Small 1.5B quantized models over-indexed on earlier negative phrasing (`"set is_material=false only for..."`) and misclassified `Ceiling Light` as `is_material: false`.
  - `_build_classification_prompts` (`PROMPT_VERSION = "v3"`) uses an explicit positive Rule 1 (`"Set is_material=true for ALL building materials, lights, fans, switches, sockets, switch boxes, plumbing fixtures, traps, pipes, doors, windows, ventilators, walls, and finishes."`) paired with two generic, balanced few-shot examples:
    - Example 1 (Doors & Windows): `block: "DOOR_PANEL"`, `nearby_text: "D1 3'-0\" Flush Door"` -> `"Flush Wooden Door"`
    - Example 2 (Electrical): `block: "CLG_LAMP"`, `nearby_text: "Bedroom Switch (CL) Ceiling Light"` -> `"Ceiling Light Fixture"`
  - Standalone smoke test (`python -m llm.classify --test`) uses a generic probe item (`"id": "ELEC-CLG-01"`, `"block": "CLG_LAMP"`) and returns valid JSON (`is_material: true`, `confidence: 0.95`).
- **Deterministic Post-Controls**:
  - Unique items are deduplicated across floors (`42` unique keys across `115` BOQ rows); `overrides.yaml` always takes precedence (`54` override rows, `61` cached LLM rows).
  - Confidence `< 0.7`, empty evidence, discipline/category mismatches, or non-material flags route automatically to `Needs Review` with sheet PNG paths.

---

## 5. Known Limitations & Explicit Exclusions

- **Reinforcement Steel (`bar` / Beam & Slab Detail sheets)**: Excluded from prototype scope (bar-bending schedule text callouts require a dedicated structural BBS parser).
- **Piping & Conduit Linear Lengths on Sample DWG**: Excluded and logged as `"not measured: exploded geometry"` due to PDF-imported unlabelled geometry (line/arc/bulge measurement logic is implemented and unit-tested in `measure/geometry.py` for clean CAD layers).
- **Masonry Walls Partial Coverage**: Parallel `LINE` wall pairs on `S23`, `S33`, `S44`, `S53` (`179.97 m` total) exclude `47` disjoint `ANSI32`/`ANSI37` masonry hatches (to avoid double counting) and `>= 3` equally-spaced repeating stair/ramp lines.
- **Floor Carpet Areas**: Closed room/slab finish polygon detection (`measure_floor_areas`) is implemented and unit-tested, but the sample plans lack closed room polylines (`0` BOQ rows, `5` `Needs Review` rows).
- **Unpriced Items**: `3` `Modular Switch / Socket (Speaker Point)` rows (`S01`, `S20`, `S21`) have no compatible match in `data/rate_master.xlsx` and are clearly marked `"Not priced (rate not found)"` / `"Not found"` and excluded from subtotals/grand total.
- **No Vision LLM Used**: Per project constraint, LLM classification stays text-only with rendered PNGs (`output/sheets/`, `output/marked/`) for human visual review and Streamlit inspection.

---

## 6. 15 Interview Questions & Concise Answers

1. **Why did you adopt a Sheet-First pipeline instead of counting blocks across the whole DXF?**  
   Because Modelspace holds 80 sheets with repeated floor revisions (e.g., `S34/S35/S36` for 1F and `S01` vs `S02`), global counts double- or triple-count items. Assigning entities to sheet bounding boxes and picking one approved source per `(floor, slot)` eliminates cross-sheet duplication.
2. **How do you prevent the LLM from hallucinating quantities or prices?**  
   The LLM never sees or outputs quantities, lengths, areas, or prices. Python code measures geometry via `ezdxf`/`shapely` and looks up rates in `rate_master.xlsx` using `rapidfuzz` + spec locks; Pydantic validates only `material_name`, `category`, `spec`, `is_material`, `evidence`, `confidence`.
3. **Why did `"Ceiling Light"` fail `is_material=false` initially and how did you fix it?**  
   Small 1.5B models over-index on negative phrasing (`set is_material=false only for...`) without an electrical example. Rewriting Rule 1 positively, adding generic Electrical + Door examples (`PROMPT_VERSION = "v3"`), refreshing `cache/classify_cache.json`, and adding a `pytest` regression test resolved it.
4. **Why does `Qwen3-4B` fall back to `Qwen2.5-1.5B-Instruct` on this machine, and how did you guard it?**  
   On Windows with 8 GB physical RAM, `Qwen3-4B`'s ~8 GB shards exceed free virtual commit (`os error 1455`). `load_local_llm` checks Windows commit headroom (`GlobalMemoryStatusEx`), passes `dtype=dtype` directly to `from_pretrained` so `float32` staging doesn't OOM 4 GB VRAM, isolates the GPU worker from CAD heap allocations, refuses silent CPU fallback, and runs `Qwen2.5-1.5B-Instruct` in 4-bit NF4 using `~1.13 GiB` peak VRAM.
5. **What is the GTX 16xx `float16` risk with `bitsandbytes`, and how is it handled?**  
   Turing GTX 16xx cards can produce `NaN`/`Inf` logits or garbled UTF-8 replacement tokens in `float16`. `load_local_llm` runs a short JSON probe (`output_scores=True`), checks tensors for `isnan`/`isinf` and valid JSON, and automatically retries in `float32` compute dtype if broken.
6. **How do you accurately place `INSERT` blocks with non-zero local coordinates or mirroring (`xscale=-1`)?**  
   Using `e.dxf.insert` alone fails when block geometry isn't centered at `(0,0)` (like `logo`, `DOOR 1`, `LINGHT`). We transform local bounding points using `Matrix44` (`child_mat @ parent_mat`), check 2x2 determinant signs to detect mirrored geometry, and step `MINSERT` row/column grids along the rotated OCS.
7. **How does legend exclusion work without hardcoding coordinates?**  
   `cad/context.py` finds `*LEGEND*` text headings, searches for enclosing `LWPOLYLINE` frames or connected `LINE` table grids (falling back to aligned heading bands), and flags every entity inside those boxes as `inside_legend` before counting.
8. **How did you prevent double counting on `S31`/`S32` vs `S20`/`S21`?**  
   Config-driven overlay registration (`extraction.overlay_checks`) aligns sheets via `LINGHT` centroids (`max residual = 3.097"`), verifies `0` `light` points coincide within `12"` of `LINGHT` (min `16.21"`), and restricts `S31`/`S32` to `FAN` & `light` only while `S20`/`S21` handle `LINGHT` & switchboards.
9. **How did you parse switchboard callouts (`SB1..SB6`) without double counting?**  
   Switchboards exist as either `SB*` block `INSERT`s or free `MTEXT` callouts (min separation `18.7"`). We deduplicate overlapping clusters, parse `X MSB` boxes and `Switch`/`Socket` lines separately, and treat rating rows (`5Amp/s`, `16 Amp/s`) strictly as metadata—confirmed because `16 Amp/s` count equals `AC + Geyser` counts.
10. **Why were `T.V` blocks excluded from electrical switchboard counts?**  
    Inspection of `T.V` geometry shows a `54.38" x 7.01"` furniture TV display unit copied across furniture & electrical sheets, while TV power control sits in `SB5` (`Switch(TV)` + `Switch (Speaker)`). Excluding `T.V` avoids double counting.
11. **How did you handle doors vs windows/ventilators?**  
    `DOOR 1` blocks pair spatially with `door tag 50` attributes (`D1/D2/D3`) aligning with scaled door leaf sizes (`42"`, `36"`, `30"`), catching `S33`'s unmatched `D2` (`5ABC3`). Windows (`wind`) and ventilators (`vent/vent2`) are separate slots, cross-checked against `W`/`V` tags, exposing `0 block vs tag` exploded wall mismatches on `S23/S33/S44/S53`.
12. **How do you measure paired brick walls without falsely pairing stair treads or entrance ramps?**  
    `measure_paired_wall_centerlines` pairs opposite parallel `LINE` faces within `3.5–12 in` (`0.09–0.30 m`), but first excludes any sequence of `>= 3` aligned, equal-length, equally-spaced parallel lines (stair treads / entrance ramp hatching like on `S23` Reception) while preserving adjacent 2-face room walls.
13. **How do you measure polyline bulges and closed floor areas with holes accurately?**  
    `polyline_length` converts DXF circular bulges via `ezdxf.math.bulge_to_arc` (`radius * sweep_angle`); `measure_floor_areas` (`closed_polylines_area_minus_holes`) filters sheet border insets (`>= 78%` span) and masonry hatches, detects nested outer/inner rings via Shapely `contains` parity, and subtracts inner voids before converting to `m²`.
14. **How does `export/pricing.py` avoid matching a `16A Socket` to a `5A Socket` or `8 Module` box to a `2 Module` box?**  
    `_specs_compatible` extracts electrical amp ratings (`16A`, `5A/6A`), module counts (`2..12 Module`), and door widths/tags, rejecting incompatible pairs before scoring punctuation-normalized fuzzy similarity (`rapidfuzz`).
15. **How do Excel formulas avoid `#VALUE!` on unpriced items, and how do you prove nothing was silently dropped?**  
    Unpriced `Price (INR)` cells explicitly say `"Not priced (rate not found)"` while `Amount (INR)` uses `=IF(ISNUMBER(K2),I2*K2,"Unpriced (no rate)")` and category subtotals use `=SUMIF(...)`. Every top-level modelspace entity on all `13` active sheets is tracked in mutually exclusive sets (`counted` > `annotation` > `excluded`), achieving `unaccounted_count = 0` across all `13` sheets (`python -m export.validate`: `10/10 PASS`).

---

## 7. 3-Minute Demo Script

- **0:00–0:35 (Problem & Profile)**: Show `data/input/DD_GOSWAMI_31-01-2026_5494.dwg` and `output/profile.md`. Explain the Core Rule (*code measures, local LLM classifies, rate master prices*) and why global DXF counts fail (80 sheets in Modelspace, `$INSUNITS = 1` Inches).
- **0:35–1:10 (Sheet Index, Config & Visual Overlays)**: Open `output/sheet_index.xlsx`, `config.yaml`, and one marked PNG (`output/marked/S23_marked.png` or `S33_marked.png`). Highlight `approved_sources`, `S31/S32` `FAN+light`-only rule, `S34` legend exclusion, and how `S23_marked.png` highlights true walls in amber while ignoring the diagonal Reception ramp lines.
- **1:10–2:05 (Live CLI, Local GPU & Audit Run)**: Run `.\.venv\Scripts\python.exe -m pytest -v` (`18 passed in ~7–10s`), `.\.venv\Scripts\python.exe -m llm.classify --test` (GTX 1650 `~1.13 GiB` peak VRAM, `Qwen/Qwen2.5-1.5B-Instruct`, `"Ceiling Light Fixture"`, `is_material: true`), and `.\.venv\Scripts\python.exe -m export.validate` (`10/10 PASS`, `115` BOQ rows, `13/13` sheets `unaccounted=0`).
- **2:05–3:00 (Excel Output & Streamlit Walkthrough)**: Open `output/boq.xlsx` showing `BOQ` (`115` rows, live `=IF`/`=SUMIF`/`=SUM` formulas, `Total Qty = N/A (Mixed units)`, `Grand Total = INR 2,692,115.00` excluding `3` unpriced `Speaker Switch` rows), `Needs Review` (`168` rows: missing sheets, exploded geometry, wall caveats including `169mm` note, floor-area caveats, `S33` `D2` mismatch, `121` uncounted-block summaries), and `Traceability` (`115` handle-linked rows). Finish by launching `streamlit run app.py` and clicking through `Bill of quantities`, `Needs review`, `Traceability and run info`, and `Marked sheet previews`.

---

## 8. Verified Final Command Outputs Summary

| Check / Command | Verified Result |
|---|---|
| `.\.venv\Scripts\python.exe -m pytest -v` | `18 passed` (`tests/test_pipeline.py`) |
| `.\.venv\Scripts\python.exe -m llm.classify --test` | `Qwen/Qwen2.5-1.5B-Instruct` (`float16`, GTX 1650), `1118.6 MiB` alloc / `1125.1 MiB` peak, valid JSON `is_material=true` *(pre-refactor baseline GPU probe; `--help` verified post-refactor)* |
| `.\.venv\Scripts\python.exe -m export.validate` | `PASS` (`10/10` checks): `115` BOQ rows (`112` `SAMPLE RATE`, `3` unpriced), `168` Needs Review, `115` Traceability, `13/13` `unaccounted=0`, no mixed-unit total qty |
| Excel COM `CalculateFullRebuild()` | `0` formula errors; Doors `INR 1,202,600.00`, Electrical `INR 483,505.00`, Masonry `INR 371,430.00`, Plumbing `INR 634,580.00`, Grand Total **`INR 2,692,115.00`** (`Qty: N/A (Mixed units)`) |
| `.\.venv\Scripts\python.exe -m pip check` | `No broken requirements found.` |
