# EliteMindz

Automated CAD (`.dwg` / `.dxf`) to Priced Bill of Quantities (`BOQ`) prototype built in Python with deterministic geometry measurement, local CUDA LLM classification, rate-master pricing, formula-driven Excel export, marked-up visual overlays, and a Streamlit review UI.

Everything for the deliverable lives inside [`boq/`](boq/):

- **Setup, CLI & Streamlit instructions**: [`boq/README.md`](boq/README.md)
- **Technical documentation, interview Q&As & 3-minute demo script**: [`boq/TECHNICAL.md`](boq/TECHNICAL.md)
- **Main CLI pipeline**: [`boq/main.py`](boq/main.py)
- **Streamlit dashboard**: [`boq/app.py`](boq/app.py)
- **Workbook validator**: [`boq/export/validate.py`](boq/export/validate.py)
- **Offline test suite (`18` tests)**: [`boq/tests/test_pipeline.py`](boq/tests/test_pipeline.py)
- **Generated deliverables**:
  - [`boq/data/input/DD_GOSWAMI_31-01-2026_5494.dwg`](boq/data/input/DD_GOSWAMI_31-01-2026_5494.dwg)
  - [`boq/output/DD_GOSWAMI_31-01-2026_5494.dxf`](boq/output/DD_GOSWAMI_31-01-2026_5494.dxf)
  - [`boq/output/boq.xlsx`](boq/output/boq.xlsx) (`115` BOQ line rows, live Excel formulas, `168` `Needs Review` entries, `13/13` sheets with `unaccounted = 0`)
  - [`boq/output/sheet_index.xlsx`](boq/output/sheet_index.xlsx)
  - [`boq/output/profile.md`](boq/output/profile.md)
  - [`boq/output/marked/`](boq/output/marked/) & [`boq/output/sheets/`](boq/output/sheets/)

## Quick Start

```powershell
cd boq
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pytest -v
python -m export.validate
streamlit run app.py
```
