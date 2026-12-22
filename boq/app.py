"""Streamlit UI for inspecting, running, and downloading CAD DWG/DXF -> BOQ outputs."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import altair as alt
import pandas as pd
import streamlit as st
import yaml

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.yaml"

st.set_page_config(
    page_title="Automated CAD to priced BOQ",
    page_icon=":material/architecture:",
    layout="wide",
)


@st.cache_data(ttl=300, max_entries=4)
def load_config_cached(path_str: str, mtime: float) -> dict[str, Any]:
    """Load pipeline config.yaml cached by file modification time."""
    _ = mtime
    path = Path(path_str)
    if not path.is_file():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


@st.cache_data(ttl=120, max_entries=8)
def load_boq_sheets(xlsx_path: str, mtime: float) -> dict[str, pd.DataFrame]:
    """Read all sheets of boq.xlsx using openpyxl values cached by file mtime."""
    _ = mtime
    return pd.read_excel(xlsx_path, sheet_name=None, engine="openpyxl")


@st.cache_data(ttl=120, max_entries=8)
def load_json_cached(path_str: str, mtime: float) -> dict[str, Any]:
    """Load JSON file cached by modification time."""
    _ = mtime
    return json.loads(Path(path_str).read_text(encoding="utf-8"))


def _discover_default_input(config: dict[str, Any]) -> Path | None:
    """Resolve default CAD input from config.yaml or data/input/ without hardcoding filenames."""
    input_cfg = config.get("input")
    if isinstance(input_cfg, dict):
        default_file = input_cfg.get("default_file")
        if isinstance(default_file, str) and default_file.strip():
            candidate = Path(default_file.strip())
            resolved = candidate if candidate.is_absolute() else (BASE_DIR / candidate)
            if resolved.is_file():
                return resolved

    input_dir = BASE_DIR / "data" / "input"
    if input_dir.is_dir():
        for pattern in ("*.dwg", "*.dxf"):
            matches = sorted(input_dir.glob(pattern))
            if matches:
                return matches[0]
    return None


def _sanitize_upload_run(
    filename: str,
    raw_bytes: bytes,
    runs_root: Path,
) -> tuple[Path, Path, str]:
    """Create an isolated run directory and input path for an uploaded CAD file."""
    safe_name = Path(filename).name
    raw_stem = Path(safe_name).stem
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_stem).strip("._-") or "drawing"
    suffix = Path(safe_name).suffix.lower()
    if suffix not in {".dwg", ".dxf"}:
        suffix = ".dwg"
    digest = hashlib.sha256(raw_bytes).hexdigest()[:10]
    run_key = f"{slug}_{digest}"
    run_dir = runs_root / run_key
    run_dir.mkdir(parents=True, exist_ok=True)
    target_input = run_dir / f"{slug}{suffix}"
    if not target_input.is_file() or target_input.stat().st_size != len(raw_bytes):
        target_input.write_bytes(raw_bytes)
    return run_dir, target_input, run_key


def _display_rel_path(path: Path) -> str:
    """Return path relative to BASE_DIR when inside the repo, else full path."""
    try:
        return str(path.relative_to(BASE_DIR))
    except ValueError:
        return str(path)


def _arrow_safe_df(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize mixed-type object columns to strings so PyArrow emits zero conversion warnings."""
    if df.empty:
        return df
    out = df.copy()
    for col in out.columns:
        if out[col].dtype == object:
            types = {type(v) for v in out[col].dropna()}
            if len(types) > 1 or (types and types != {str}):
                out[col] = out[col].map(lambda v: None if pd.isna(v) else str(v))
    return out


def _boq_line_items_only(df_boq: pd.DataFrame) -> pd.DataFrame:
    """Filter BOQ DataFrame to numbered line items and coerce numeric columns cleanly."""
    if df_boq.empty or "Sr No" not in df_boq.columns:
        return df_boq.copy()
    sr_num = pd.to_numeric(df_boq["Sr No"], errors="coerce")
    mask = sr_num.notna()
    sub = df_boq.loc[mask].copy()
    sub["Sr No"] = sr_num.loc[mask].astype("Int64")
    sub["Quantity"] = pd.to_numeric(sub["Quantity"], errors="coerce").fillna(0.0)
    sub["Price (INR)"] = pd.to_numeric(sub["Price (INR)"], errors="coerce")
    sub["Computed amount (INR)"] = sub["Quantity"] * sub["Price (INR)"]
    return _arrow_safe_df(sub)


config = load_config_cached(
    str(CONFIG_PATH),
    CONFIG_PATH.stat().st_mtime if CONFIG_PATH.is_file() else 0.0,
)
out_dir_cfg = config.get("output", {}).get("dir", "output")
SAMPLE_OUTPUT_DIR = Path(out_dir_cfg) if Path(out_dir_cfg).is_absolute() else (BASE_DIR / out_dir_cfg)
default_input_path = _discover_default_input(config)

# --- Session state initialization ---
st.session_state.setdefault("active_run_dir", str(SAMPLE_OUTPUT_DIR))
st.session_state.setdefault("last_upload_key", None)
st.session_state.setdefault("last_upload_run_dir", None)
st.session_state.setdefault("last_upload_input_path", None)
st.session_state.setdefault("last_upload_name", None)
st.session_state.setdefault("workspace_choice", "Sample output")

# --- Sidebar controls ---
with st.sidebar:
    st.subheader(":material/upload_file: CAD input and run")
    uploaded = st.file_uploader(
        "Upload DWG or DXF file",
        type=["dwg", "dxf"],
        key="cad_uploader",
        help="Upload a CAD drawing into an isolated run folder, or inspect the precomputed sample drawing.",
    )

    if uploaded is not None:
        raw_bytes = bytes(uploaded.getbuffer())
        run_dir, upload_input_path, run_key = _sanitize_upload_run(
            uploaded.name,
            raw_bytes,
            SAMPLE_OUTPUT_DIR / "runs",
        )
        if st.session_state["last_upload_key"] != run_key:
            st.session_state["last_upload_key"] = run_key
            st.session_state["last_upload_run_dir"] = str(run_dir)
            st.session_state["last_upload_input_path"] = str(upload_input_path)
            st.session_state["last_upload_name"] = Path(uploaded.name).name
            st.session_state["active_run_dir"] = str(run_dir)
            st.session_state["workspace_choice"] = "Uploaded run"
    elif st.session_state["last_upload_run_dir"]:
        prev_boq = Path(st.session_state["last_upload_run_dir"]) / "boq.xlsx"
        if not prev_boq.is_file():
            st.session_state["last_upload_key"] = None
            st.session_state["last_upload_run_dir"] = None
            st.session_state["last_upload_input_path"] = None
            st.session_state["last_upload_name"] = None
            st.session_state["active_run_dir"] = str(SAMPLE_OUTPUT_DIR)
            st.session_state["workspace_choice"] = "Sample output"

    if st.session_state["last_upload_run_dir"]:
        ws_choice = st.segmented_control(
            "Active workspace",
            options=["Sample output", "Uploaded run"],
            key="workspace_choice",
        )
        if ws_choice is None:
            ws_choice = "Sample output"
        if ws_choice == "Uploaded run":
            st.session_state["active_run_dir"] = st.session_state["last_upload_run_dir"]
        else:
            st.session_state["active_run_dir"] = str(SAMPLE_OUTPUT_DIR)
    else:
        st.session_state["active_run_dir"] = str(SAMPLE_OUTPUT_DIR)

    active_run_dir = Path(st.session_state["active_run_dir"])
    is_sample_workspace = active_run_dir.resolve() == SAMPLE_OUTPUT_DIR.resolve()

    if is_sample_workspace:
        active_input = default_input_path
        if active_input is not None:
            st.caption(f"Sample CAD file: `{active_input.name}`")
        else:
            st.warning("No input DWG or DXF found in `data/input/`.", title="Input missing")
    else:
        upload_inp = st.session_state["last_upload_input_path"]
        active_input = Path(upload_inp) if upload_inp else None
        st.caption(f"Uploaded file: `{st.session_state['last_upload_name']}`")
        st.caption(f"Isolated run folder: `{_display_rel_path(active_run_dir)}`")

    has_run_dxf = active_input is not None and (active_run_dir / f"{active_input.stem}.dxf").is_file()
    run_sheets_dir = active_run_dir / "sheets"
    has_run_sheets = run_sheets_dir.is_dir() and any(run_sheets_dir.glob("*.png"))

    if is_sample_workspace:
        reuse_dxf = st.toggle(
            "Reuse converted DXF",
            value=has_run_dxf,
            disabled=not has_run_dxf,
            key="reuse_dxf_sample",
        )
        skip_render = st.toggle(
            "Reuse rendered sheet PNGs",
            value=has_run_sheets,
            disabled=not has_run_sheets,
            key="skip_render_sample",
        )
    else:
        reuse_dxf = st.toggle(
            "Reuse converted DXF in run folder",
            value=False,
            disabled=not has_run_dxf,
            key="reuse_dxf_upload",
        )
        skip_render = False

    run_clicked = st.button(
        "Run BOQ pipeline",
        type="primary",
        width="stretch",
        icon=":material/play_arrow:",
        disabled=(active_input is None),
        key="run_boq_btn",
    )

    if run_clicked and active_input is not None:
        cmd = [
            sys.executable,
            "-u",
            str(BASE_DIR / "main.py"),
            str(active_input),
            "--step",
            "boq",
            "--output-dir",
            str(active_run_dir),
        ]
        if reuse_dxf and has_run_dxf:
            cmd.append("--reuse-dxf")
        if is_sample_workspace and skip_render and has_run_sheets:
            cmd.append("--skip-render")
        with st.spinner("Running CAD extraction, local GPU classification, pricing, and validation..."):
            proc = subprocess.run(cmd, cwd=str(BASE_DIR), capture_output=True, text=True)
        if proc.returncode == 0:
            st.cache_data.clear()
            st.success(f"Pipeline completed and validated `{active_run_dir / 'boq.xlsx'}`.", title="Run succeeded")
            with st.expander("View CLI execution log"):
                st.code(proc.stdout[-4000:] if len(proc.stdout) > 4000 else proc.stdout)
        else:
            st.error("Pipeline execution failed. Inspect error trace below.", title="Pipeline error")
            st.code((proc.stderr or proc.stdout)[-4000:])

    st.divider()
    boq_xlsx_path = active_run_dir / "boq.xlsx"
    profile_md_path = active_run_dir / "profile.md"

    if boq_xlsx_path.is_file():
        st.download_button(
            "Download BOQ Excel (.xlsx)",
            data=boq_xlsx_path.read_bytes(),
            file_name="boq.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
            icon=":material/download:",
            key="download_boq_xlsx",
        )
    if profile_md_path.is_file():
        st.download_button(
            "Download profile report (.md)",
            data=profile_md_path.read_text(encoding="utf-8"),
            file_name="profile.md",
            mime="text/markdown",
            width="stretch",
            icon=":material/description:",
            key="download_profile_md",
        )


# --- Header ---
st.title(":material/analytics: Automated CAD-to-BOQ workspace")
st.caption("Code measures geometry · Local Hugging Face GPU LLM classifies · Rate master prices")

if not boq_xlsx_path.is_file():
    if is_sample_workspace:
        wait_msg = "Click **Run BOQ pipeline** in the sidebar to convert the drawing and generate `output/boq.xlsx`."
    else:
        wait_msg = (
            f"Uploaded file saved in isolated workspace `{_display_rel_path(active_run_dir)}`. "
            "Click **Run BOQ pipeline** in the sidebar to generate its BOQ workbook, or switch back to **Sample output**."
        )
    st.info(wait_msg, title="Waiting for BOQ workbook")
    st.stop()

sheets_data = load_boq_sheets(str(boq_xlsx_path), boq_xlsx_path.stat().st_mtime)
df_boq_raw = sheets_data.get("BOQ", pd.DataFrame())
df_rev = _arrow_safe_df(sheets_data.get("Needs Review", pd.DataFrame()))
df_trace = _arrow_safe_df(sheets_data.get("Traceability", pd.DataFrame()))
df_idx = _arrow_safe_df(sheets_data.get("Sheet Index", pd.DataFrame()))
df_info = _arrow_safe_df(sheets_data.get("Run Info", pd.DataFrame()))

df_lines = _boq_line_items_only(df_boq_raw)
meas_json_path = active_run_dir / "measurements.json"
meas_data = load_json_cached(str(meas_json_path), meas_json_path.stat().st_mtime) if meas_json_path.is_file() else {}

grand_total = float(df_lines["Computed amount (INR)"].sum()) if "Computed amount (INR)" in df_lines else 0.0
unpriced_cnt = (
    int((df_lines["Availability Status"].astype(str) == "Not found").sum())
    if "Availability Status" in df_lines
    else 0
)
recs = meas_data.get("reconciliations", [])
total_unacc = sum(int(r.get("unaccounted_count", 0)) for r in recs)

# --- Top KPI strip ---
col1, col2, col3, col4 = st.columns(4)
with col1:
    st.metric("Priced grand total (INR)", f"{grand_total:,.2f}", border=True, height="stretch")
with col2:
    st.metric("Measured BOQ rows", f"{len(df_lines)} ({unpriced_cnt} unpriced)", border=True, height="stretch")
with col3:
    st.metric("Needs review items", f"{len(df_rev)}", border=True, height="stretch")
with col4:
    st.metric("Unaccounted CAD entities", f"{total_unacc} / {len(recs)} sheets", border=True, height="stretch")

# --- Segmented view selector (computes only the selected view) ---
view = st.segmented_control(
    "Workspace view",
    options=["Bill of quantities", "Needs review", "Traceability and run info", "Marked sheet previews"],
    default="Bill of quantities",
    key="workspace_view",
    label_visibility="collapsed",
)
if view is None:
    view = "Bill of quantities"

if view == "Bill of quantities":
    if unpriced_cnt > 0:
        st.warning(
            f"{unpriced_cnt} BOQ row(s) had no compatible match in `data/rate_master.xlsx` ('Not found') and are excluded from the grand total. Reference prices marked `SAMPLE RATE` are indicative market estimates.",
            title="Pricing and sample rate notice",
        )

    fcol1, fcol2, fcol3 = st.columns(3)
    cats = sorted(df_lines["Category"].dropna().astype(str).unique().tolist()) if "Category" in df_lines else []
    floors = sorted(df_lines["Floor"].dropna().astype(str).unique().tolist()) if "Floor" in df_lines else []
    with fcol1:
        sel_cats = st.multiselect("Filter category", cats, default=cats, key="filter_category")
    with fcol2:
        sel_floors = st.multiselect("Filter floor", floors, default=floors, key="filter_floor")
    with fcol3:
        status_opt = st.segmented_control(
            "Pricing filter",
            ["All", "Priced only", "Unpriced only"],
            default="All",
            key="pricing_filter",
        )
        if status_opt is None:
            status_opt = "All"

    filtered = df_lines.copy()
    if sel_cats and "Category" in filtered.columns:
        filtered = filtered[filtered["Category"].astype(str).isin(sel_cats)]
    if sel_floors and "Floor" in filtered.columns:
        filtered = filtered[filtered["Floor"].astype(str).isin(sel_floors)]
    if status_opt == "Priced only" and "Availability Status" in filtered.columns:
        filtered = filtered[filtered["Availability Status"].astype(str) != "Not found"]
    elif status_opt == "Unpriced only" and "Availability Status" in filtered.columns:
        filtered = filtered[filtered["Availability Status"].astype(str) == "Not found"]

    c_left, c_right = st.columns([2, 1])
    with c_left:
        st.subheader("Line-item BOQ table")
        display_cols = [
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
            "Computed amount (INR)",
            "Availability Status",
        ]
        avail_cols = [c for c in display_cols if c in filtered.columns]
        st.dataframe(
            filtered[avail_cols],
            hide_index=True,
            width="stretch",
            column_config={
                "Sr No": st.column_config.NumberColumn("Sr no", format="%d"),
                "Material Name": st.column_config.TextColumn("Material name"),
                "Quantity": st.column_config.NumberColumn("Quantity", format="%,.2f"),
                "Price (INR)": st.column_config.NumberColumn("Price (INR)", format="₹%,.2f"),
                "Computed amount (INR)": st.column_config.NumberColumn("Computed amount (INR)", format="₹%,.2f"),
                "Availability Status": st.column_config.TextColumn("Availability status"),
            },
            alt="Filtered bill of quantities rows with floor, sheet, measurement working, unit price, and computed amount",
        )
    with c_right:
        st.subheader("Cost by category and floor")
        if not filtered.empty and {"Category", "Floor", "Computed amount (INR)"}.issubset(filtered.columns):
            agg = (
                filtered.dropna(subset=["Computed amount (INR)"])
                .groupby(["Category", "Floor"], as_index=False)["Computed amount (INR)"]
                .sum()
            )
            if not agg.empty:
                chart = (
                    alt.Chart(agg)
                    .mark_bar()
                    .encode(
                        x=alt.X("Computed amount (INR):Q", title="Amount (INR)"),
                        y=alt.Y("Category:N", sort="-x", title=None),
                        color=alt.Color("Floor:N", title="Floor"),
                        tooltip=["Category", "Floor", "Computed amount (INR)"],
                    )
                )
                st.altair_chart(chart, alt="Priced BOQ amounts across categories and floors")
            else:
                st.info("No priced items match the current filters.", title="No priced amounts")

elif view == "Needs review":
    st.subheader(":material/warning: Flagged items, missing sheets, and exclusions")
    st.dataframe(
        df_rev,
        hide_index=True,
        width="stretch",
        alt="Needs review items listing missing sheets, exploded geometry exclusions, tag mismatches, duplicate overlaps, and unpriced items",
    )

    crops_dir = active_run_dir / "crops"
    if crops_dir.is_dir():
        crop_files = sorted(crops_dir.glob("*.png"))
        if crop_files:
            st.subheader("Extracted symbol crops for override verification")
            cols = st.columns(4)
            for idx, cp in enumerate(crop_files):
                with cols[idx % 4]:
                    st.image(str(cp), caption=cp.name, alt=f"CAD symbol crop {cp.name}")

elif view == "Traceability and run info":
    st.subheader(":material/verified: Handle-level BOQ traceability")
    search_q = st.text_input(
        "Search by handle, block name, sheet, or material",
        value="",
        type="search",
        key="trace_search",
    )
    tr_view = df_trace
    if search_q and search_q.strip() and not df_trace.empty:
        q = search_q.strip().lower()
        mask = df_trace.astype(str).apply(lambda col: col.str.lower().str.contains(q, regex=False)).any(axis=1)
        tr_view = df_trace.loc[mask]
    st.dataframe(
        tr_view,
        hide_index=True,
        width="stretch",
        alt="Handle-level traceability linking each BOQ row back to CAD entity handles and evidence",
    )

    col_a, col_b = st.columns(2)
    with col_a:
        st.subheader("Run metadata and verification audits")
        st.dataframe(
            df_info,
            hide_index=True,
            width="stretch",
            alt="Run info, unit check, overlay, and reconciliation audits",
        )
    with col_b:
        st.subheader(f"Indexed sheets ({len(df_idx)})")
        st.dataframe(
            df_idx,
            hide_index=True,
            width="stretch",
            alt="Detected sheets with inferred discipline, floor, scale, and review status",
        )

elif view == "Marked sheet previews":
    st.subheader(":material/image: Source sheet and counted entity overlays")
    marked_dir = active_run_dir / "marked"
    sheets_dir = active_run_dir / "sheets"
    marked_files = sorted(marked_dir.glob("*_marked.png")) if marked_dir.is_dir() else []

    if marked_files:
        sids = [p.stem.replace("_marked", "") for p in marked_files]
        selected_sid = st.selectbox("Select approved source sheet", sids, key="marked_sheet_select")
        raw_png = sheets_dir / f"{selected_sid}.png"
        mk_png = marked_dir / f"{selected_sid}_marked.png"

        pcol1, pcol2 = st.columns(2)
        with pcol1:
            if raw_png.is_file():
                st.image(
                    str(raw_png),
                    caption=f"{selected_sid} — Clean rendered sheet",
                    width="stretch",
                    alt=f"Rendered CAD sheet {selected_sid}",
                )
        with pcol2:
            if mk_png.is_file():
                st.image(
                    str(mk_png),
                    caption=f"{selected_sid} — Counted items circled and walls highlighted",
                    width="stretch",
                    alt=f"Marked-up CAD sheet {selected_sid} with counted entities circled",
                )
    else:
        st.info(
            f"No marked-up PNGs found yet under `{_display_rel_path(marked_dir)}`. Run the BOQ pipeline to generate them.",
            title="No previews found",
        )
