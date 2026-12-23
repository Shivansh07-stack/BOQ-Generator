"""Rate master creation, unit/spec compatibility checking, drawing-brand priority, and rapidfuzz BOQ pricing."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from rapidfuzz import fuzz


RATE_MASTER_COLUMNS = [
    "material",
    "spec",
    "category",
    "brand",
    "unit",
    "unit price (INR)",
    "availability",
    "source",
    "date checked",
]

# Representative Indian market sample rates for this prototype; every row explicitly says SAMPLE RATE.
DEFAULT_SAMPLE_RATES: list[dict[str, Any]] = [
    # Electrical
    {"material": "LED Recessed Ceiling Light Fixture", "spec": "12W-15W LED Light Fixture Ceiling Downlight", "category": "Electrical", "brand": "Philips", "unit": "Nos", "unit price (INR)": 650.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Ceiling Fan 1200mm Sweep", "spec": "1200mm BLDC Energy Efficient Ceiling Fan", "category": "Electrical", "brand": "Crompton", "unit": "Nos", "unit price (INR)": 2950.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Concealed Modular Switchboard Box 2 Module", "spec": "2 Module Plate & Box GI", "category": "Electrical", "brand": "Legrand", "unit": "Nos", "unit price (INR)": 210.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Concealed Modular Switchboard Box 4 Module", "spec": "4 Module Plate & Box GI", "category": "Electrical", "brand": "Legrand", "unit": "Nos", "unit price (INR)": 310.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Concealed Modular Switchboard Box 6 Module", "spec": "6 Module Plate & Box GI", "category": "Electrical", "brand": "Legrand", "unit": "Nos", "unit price (INR)": 410.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Concealed Modular Switchboard Box 8 Module", "spec": "8 Module Plate & Box GI", "category": "Electrical", "brand": "Legrand", "unit": "Nos", "unit price (INR)": 520.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Concealed Modular Switchboard Box 10 Module", "spec": "10 Module Plate & Box GI", "category": "Electrical", "brand": "Legrand", "unit": "Nos", "unit price (INR)": 640.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Concealed Modular Switchboard Box 12 Module", "spec": "12 Module Plate & Box GI", "category": "Electrical", "brand": "Legrand", "unit": "Nos", "unit price (INR)": 760.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "16A 3-Pin Modular Power Socket Outlet", "spec": "16A Socket AC Geyser", "category": "Electrical", "brand": "Legrand", "unit": "Nos", "unit price (INR)": 295.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "6A/5A 3-Pin Modular Socket Outlet", "spec": "5A Socket Trimmer", "category": "Electrical", "brand": "Legrand", "unit": "Nos", "unit price (INR)": 175.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "6A/5A 1-Way Modular Switch", "spec": "5A 1-Way Switch Light Lamp Fan Exhaust TV Staircase", "category": "Electrical", "brand": "Legrand", "unit": "Nos", "unit price (INR)": 95.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Modular Fan Step Speed Regulator", "spec": "2-Module 5-Step Fan Regulator", "category": "Electrical", "brand": "Legrand", "unit": "Nos", "unit price (INR)": 390.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    # Plumbing & Sanitary
    {"material": "Wall Hung / Floor Mounted Water Closet (WC / Toilet)", "spec": "Ceramic Toilet WC with Concealed Cistern & Seat Cover", "category": "Plumbing & Sanitary", "brand": "Hindware", "unit": "Nos", "unit price (INR)": 9500.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Counter / Pedestal Ceramic Wash Basin", "spec": "550x450mm Ceramic Wash Basin with Pillar Cock Provision", "category": "Plumbing & Sanitary", "brand": "Hindware", "unit": "Nos", "unit price (INR)": 4200.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Single Lever Concealed Shower Mixer & Overhead Rose", "spec": "Brass Chrome Finish Bath/Shower Mixer Point", "category": "Plumbing & Sanitary", "brand": "Jaquar", "unit": "Nos", "unit price (INR)": 5800.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Multi-Floor Trap with Stainless Jali", "spec": "110mm x 75mm UPVC Floor Trap", "category": "Plumbing & Sanitary", "brand": "Supreme", "unit": "Nos", "unit price (INR)": 420.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Nahani Trap with Stainless Steel Grating", "spec": "100mm dia UPVC Nahani Trap", "category": "Plumbing & Sanitary", "brand": "Supreme", "unit": "Nos", "unit price (INR)": 340.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Stainless Steel Kitchen Sink with Drainboard", "spec": "SS 304 Single Bowl Drainboard Sink", "category": "Plumbing & Sanitary", "brand": "Nirali", "unit": "Nos", "unit price (INR)": 6200.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    # Doors & Windows
    {"material": "Flush Wooden Door Main Room D1 Wide", "spec": "D1 ~1.07m x 2.1m Laminated Flush Door with Frame & Hardware", "category": "Doors & Windows", "brand": "CenturyPly", "unit": "Nos", "unit price (INR)": 18500.0, "availability": "Made to Order (7d)", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Flush Wooden Door Standard D1 D3", "spec": "D1 D3 ~0.92m x 2.1m Laminated Flush Door with Frame & Hardware", "category": "Doors & Windows", "brand": "CenturyPly", "unit": "Nos", "unit price (INR)": 16000.0, "availability": "Made to Order (7d)", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Flush Waterproof Toilet Door D2", "spec": "D2 ~0.76m x 2.1m WPC/Flush Toilet Door with Frame & Hardware", "category": "Doors & Windows", "brand": "Greenply", "unit": "Nos", "unit price (INR)": 11800.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Glazed Aluminium Sliding Window W1", "spec": "W1 ~0.91m Wide Powder-Coated Aluminium Window", "category": "Doors & Windows", "brand": "Jindal", "unit": "Nos", "unit price (INR)": 7500.0, "availability": "Made to Order (10d)", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Glazed Aluminium Sliding Window W", "spec": "W ~2.13m (7'-0\") Wide Powder-Coated Aluminium Front Window", "category": "Doors & Windows", "brand": "Jindal", "unit": "Nos", "unit price (INR)": 16500.0, "availability": "Made to Order (10d)", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Louvered Toilet Ventilator V", "spec": "V ~0.61m Wide Aluminium Louvered Ventilator with Exhaust Cutout", "category": "Doors & Windows", "brand": "Jindal", "unit": "Nos", "unit price (INR)": 3200.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    # Linear / Area items (used by tests & Step 8 walls/areas)
    {"material": "PVC Insulated Conduit & Copper Wiring Loop", "spec": "25mm Concealed Conduit", "category": "Electrical", "brand": "Polycab", "unit": "m", "unit price (INR)": 185.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "UPVC Plumbing Supply Pipe", "spec": "25mm CPVC/UPVC Pipe", "category": "Plumbing & Sanitary", "brand": "Astral", "unit": "m", "unit price (INR)": 240.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Brickwork Half-Brick Partition Wall (~115mm)", "spec": "115mm 125mm Half-Brick Clay Partition Wall", "category": "Masonry & Walls", "brand": "Local Kiln", "unit": "m", "unit price (INR)": 1950.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Brickwork Full-Brick Masonry Wall (~230mm)", "spec": "230mm 250mm 9-inch 10-inch Full-Brick Masonry Wall", "category": "Masonry & Walls", "brand": "Local Kiln", "unit": "m", "unit price (INR)": 3400.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
    {"material": "Vitrified Tile Flooring", "spec": "600x600mm Vitrified Floor Finish", "category": "Flooring & Finishes", "brand": "Kajaria", "unit": "m2", "unit price (INR)": 1350.0, "availability": "In Stock", "source": "SAMPLE RATE (Market Est.)", "date checked": "2026-12-22"},
]


def ensure_sample_rate_master(rate_master_path: str | Path) -> Path:
    """Create data/rate_master.xlsx cleanly formatted if missing."""
    path = Path(rate_master_path)
    if path.is_file():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Rate Master"
    ws.append(RATE_MASTER_COLUMNS)
    hdr_fill = PatternFill("solid", fgColor="1F4E78")
    hdr_font = Font(bold=True, color="FFFFFF")
    for col_idx in range(1, len(RATE_MASTER_COLUMNS) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = hdr_fill
        cell.font = hdr_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for row in DEFAULT_SAMPLE_RATES:
        ws.append([row[c] for c in RATE_MASTER_COLUMNS])
    for idx, width in enumerate((44, 52, 22, 14, 8, 16, 18, 26, 14), start=1):
        ws.column_dimensions[ws.cell(row=1, column=idx).column_letter].width = width
    for r in range(2, ws.max_row + 1):
        ws.cell(row=r, column=6).number_format = "#,##0.00"
    ws.freeze_panes = "A2"
    wb.save(str(path))
    return path


_UNIT_CANON = {
    "nos": "nos",
    "no": "nos",
    "each": "nos",
    "ea": "nos",
    "pcs": "nos",
    "m": "m",
    "rmt": "m",
    "meter": "m",
    "meters": "m",
    "m2": "m2",
    "sqm": "m2",
    "sq.m": "m2",
    "m3": "m3",
    "cum": "m3",
}


def normalize_unit(unit: str) -> str:
    return _UNIT_CANON.get(unit.strip().lower(), unit.strip().lower())


def load_rate_master(rate_master_path: str | Path) -> list[dict[str, Any]]:
    path = ensure_sample_rate_master(rate_master_path)
    df = pd.read_excel(path)
    records: list[dict[str, Any]] = []
    for rec in df.to_dict(orient="records"):
        cleaned = {str(k).strip(): ("" if pd.isna(v) else v) for k, v in rec.items()}
        records.append(cleaned)
    return records


def _extract_spec_tokens(text: str) -> dict[str, set[str]]:
    """Extract critical distinguishing spec tokens (Amps, Module box count, Door tag/width) to prevent cross-rating mispricing."""
    t = text.upper()
    amps = set(re.findall(r"\b(\d+\s*A(?:MP)?)\b", t))
    amps = {a.replace(" ", "").replace("MP", "") for a in amps}
    # Normalize 5A / 6A as compatible small-power rating bucket
    amps_norm = {"5A/6A" if a in ("5A", "6A") else a for a in amps}
    modules = set(re.findall(r"\b(\d+)\s*MODULE\b", t))
    widths = set(re.findall(r"~?(\d\.\d{2})\s*M\b", t))
    door_tags = set(re.findall(r"\b(D[123]|MD|FD|W1?|V1?)\b", t))
    wall_thks = set()
    if any(k in t for k in ("HALF-BRICK", "115MM", "125MM", "5 IN")):
        wall_thks.add("HALF_BRICK")
    if any(k in t for k in ("FULL-BRICK", "230MM", "250MM", "9-10 IN", "9 IN", "10 IN")):
        wall_thks.add("FULL_BRICK")
    return {"amps": amps_norm, "modules": modules, "widths": widths, "tags": door_tags, "walls": wall_thks}


def _specs_compatible(item_spec_text: str, rate_spec_text: str) -> tuple[bool, int]:
    """Return (is_compatible, bonus_score). Strictly prevents e.g. 16A vs 5A or 8 Module vs 2 Module mismatch."""
    it_toks = _extract_spec_tokens(item_spec_text)
    rt_toks = _extract_spec_tokens(rate_spec_text)
    bonus = 0

    for key, bonus_pts in (("modules", 25), ("amps", 20), ("widths", 22), ("tags", 15), ("walls", 25)):
        iv = it_toks[key]
        rv = rt_toks[key]
        if iv and rv:
            if not (iv & rv):
                return False, -100
            bonus += bonus_pts
        elif key == "modules" and (iv != rv):
            return False, -100
    return True, bonus


def _extract_drawing_brand(
    nearby_texts: list[str],
    legend_text: str,
    override_brand: str,
    known_brands: set[str],
) -> str:
    """Return brand explicitly written in the drawing or overrides (drawing brand always wins)."""
    if override_brand and override_brand.strip():
        return override_brand.strip()
    combined = " ".join(nearby_texts) + " " + (legend_text or "")
    for b in sorted(known_brands, key=len, reverse=True):
        if b and re.search(rf"\b{re.escape(b)}\b", combined, re.IGNORECASE):
            return b
    return ""


@dataclass
class PricedBOQRow:
    sr_no: int
    item_id: str
    floor: str
    sheet_id: str
    slot: str
    category: str
    material_name: str
    spec: str
    brand: str
    measurement: str
    quantity: float
    unit: str
    unit_price_inr: float | None
    availability_status: str
    rate_source: str
    match_score: float
    handles: list[str]
    block_name: str
    layer: str
    measurement_kind: str
    cls_source: str
    confidence: float
    evidence: str


def price_items(
    measured_items: list[Any],
    classifications: dict[str, Any],
    *,
    rate_master_path: str | Path = "data/rate_master.xlsx",
    fuzzy_threshold: float = 72.0,
) -> list[PricedBOQRow]:
    """Price non-excluded material items against rate_master.xlsx (drawing brand wins; no match -> Not found)."""
    rates = load_rate_master(rate_master_path)
    known_brands = {str(r.get("brand", "")).strip() for r in rates if str(r.get("brand", "")).strip()}

    rows: list[PricedBOQRow] = []
    sr = 1

    for it in measured_items:
        cls = classifications[it.item_id]
        if not cls.is_material:
            continue

        it_unit = normalize_unit(it.unit)
        it_cat = cls.category.strip().lower()
        it_name = cls.material_name.strip()
        it_spec = " ".join(
            x for x in (it.block_name, it.resolved_name, cls.spec, it.spec_hint, " ".join(it.nearby_texts)) if x
        )
        drawing_brand = _extract_drawing_brand(it.nearby_texts, it.legend_text, cls.brand, known_brands)

        best_row: dict[str, Any] | None = None
        best_score = -1.0

        for rm in rates:
            if normalize_unit(str(rm.get("unit", ""))) != it_unit:
                continue
            rm_cat = str(rm.get("category", "")).strip().lower()
            if it_cat and rm_cat and it_cat != "unknown" and it_cat != rm_cat:
                continue

            rm_mat = str(rm.get("material", "")).strip()
            rm_spec = str(rm.get("spec", "")).strip()
            ok_spec, spec_bonus = _specs_compatible(it_spec, f"{rm_mat} {rm_spec}")
            if not ok_spec:
                continue

            # Normalize punctuation so '(WC / Toilet)' tokenizes cleanly as 'WC Toilet'
            norm = lambda txt: re.sub(r"[^A-Za-z0-9]+", " ", txt).strip()
            target_text = norm(f"{rm_mat} {rm_spec}")
            s1 = fuzz.token_set_ratio(norm(it_name), norm(rm_mat))
            s2 = fuzz.token_set_ratio(norm(f"{it_name} {it.resolved_name}"), target_text)
            s3 = fuzz.token_set_ratio(norm(f"{it_name} {cls.spec}"), target_text)
            base_fuzzy = max(s1, s2, s3)
            # Reject ambiguous matches below threshold (except exact spec token lock + high substring overlap)
            if base_fuzzy < fuzzy_threshold and spec_bonus <= 0:
                continue
            total_score = base_fuzzy + spec_bonus
            # Small tie-breaker if drawing specifies same brand as rate_master
            if drawing_brand and str(rm.get("brand", "")).strip().lower() == drawing_brand.lower():
                total_score += 5.0

            if total_score > best_score and base_fuzzy >= (fuzzy_threshold - 10 if spec_bonus > 0 else fuzzy_threshold):
                best_score = total_score
                best_row = rm

        if best_row is not None:
            price_val = float(best_row["unit price (INR)"])
            raw_brand = str(best_row.get("brand", "")).strip()
            raw_avail = str(best_row.get("availability", "")).strip()
            source_lbl = str(best_row.get("source", "")).strip() or "SAMPLE RATE"
            is_sample_row = "SAMPLE" in source_lbl.upper()
            if drawing_brand:
                final_brand = drawing_brand
            elif raw_brand:
                final_brand = (
                    f"{raw_brand} (Assumed / Sample)"
                    if "ASSUMED" not in raw_brand.upper() and "SAMPLE" not in raw_brand.upper()
                    else raw_brand
                )
            else:
                final_brand = "Unspecified (assumed N/A)"
            if raw_avail:
                avail = (
                    f"{raw_avail} (Sample / Assumed)"
                    if is_sample_row and "ASSUMED" not in raw_avail.upper() and "SAMPLE" not in raw_avail.upper()
                    else raw_avail
                )
            else:
                avail = "Available (assumed / sample)"
        else:
            price_val = None
            final_brand = drawing_brand or "Not specified (assumed N/A)"
            avail = "Not found"
            source_lbl = "Not found in rate master"

        rows.append(
            PricedBOQRow(
                sr_no=sr,
                item_id=it.item_id,
                floor=it.floor,
                sheet_id=it.sheet_id,
                slot=it.slot,
                category=cls.category,
                material_name=cls.material_name,
                spec=cls.spec or it.spec_hint or "Standard as per drawing",
                brand=final_brand,
                measurement=it.working,
                quantity=it.quantity,
                unit=it.unit,
                unit_price_inr=price_val,
                availability_status=avail,
                rate_source=source_lbl,
                match_score=round(max(0.0, best_score), 1),
                handles=list(it.handles),
                block_name=it.block_name,
                layer=it.layer,
                measurement_kind=it.measurement_kind,
                cls_source=cls.source,
                confidence=float(cls.confidence),
                evidence=cls.evidence or "None recorded",
            )
        )
        sr += 1

    # Re-sort cleanly by Category -> Floor -> Sheet -> Material Name and renumber Sr No
    floor_order = {"Basement": 0, "Ground Floor": 1, "First Floor": 2, "Second Floor": 3, "Third Floor": 4}
    rows.sort(key=lambda r: (r.category, floor_order.get(r.floor, 9), r.sheet_id, r.material_name, r.spec))
    for i, r in enumerate(rows, start=1):
        r.sr_no = i
    return rows
