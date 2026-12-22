"""CAD file profiler (Phase 1): inspects DXF units, layers, blocks, entities, layouts, xrefs, and proxies."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import ezdxf
from ezdxf.entities import DXFEntity
from ezdxf.units import InsertUnits


LUNITS_NAMES = {
    1: "Scientific",
    2: "Decimal",
    3: "Engineering",
    4: "Architectural",
    5: "Fractional",
}

MEASUREMENT_NAMES = {
    0: "Imperial (0)",
    1: "Metric (1)",
}


def _insunits_label(code: int) -> str:
    """Map numeric $INSUNITS header value to human-readable unit name."""
    try:
        return f"{InsertUnits(code).name} ({code})"
    except ValueError:
        return f"Unknown ({code})"


def _clean_text(raw: str) -> str:
    """Normalize whitespace and basic MTEXT formatting codes for readable profile previews."""
    text = raw.replace(r"\P", " ").replace("\n", " ").replace("\r", " ")
    # Strip simple MTEXT wrappers like {\fArial|...;TEXT} when present
    if text.startswith("{") and text.endswith("}") and ";" in text:
        text = text.rsplit(";", 1)[-1].rstrip("}")
    return " ".join(text.split())


def _extract_text_preview(entity: DXFEntity) -> str:
    """Extract readable text from TEXT, MTEXT, or DIMENSION entities."""
    dtype = entity.dxftype()
    if dtype == "TEXT":
        return _clean_text(getattr(entity.dxf, "text", ""))
    if dtype == "MTEXT":
        try:
            return _clean_text(entity.plain_text())
        except Exception:
            return _clean_text(entity.text)
    if dtype == "DIMENSION":
        explicit = _clean_text(getattr(entity.dxf, "text", ""))
        actual = getattr(entity.dxf, "actual_measurement", None)
        if actual is None:
            try:
                actual = entity.get_measurement()
            except Exception:
                actual = None
        if isinstance(actual, (int, float)):
            return f"measured={actual:.3f}, override='{explicit}'"
        return f"override='{explicit}'"
    return ""


class _FastBBox:
    """Lightweight streaming bounding box over entity anchor/vertex points (avoids slow virtual_entities copies)."""

    def __init__(self) -> None:
        self.xmin = float("inf")
        self.ymin = float("inf")
        self.zmin = float("inf")
        self.xmax = float("-inf")
        self.ymax = float("-inf")
        self.zmax = float("-inf")
        self.count = 0

    def add_point(self, x: float, y: float, z: float = 0.0) -> None:
        # Ignore huge dummy CAD placeholder coordinates if any
        if abs(x) > 1e12 or abs(y) > 1e12:
            return
        self.xmin = min(self.xmin, x)
        self.ymin = min(self.ymin, y)
        self.zmin = min(self.zmin, z)
        self.xmax = max(self.xmax, x)
        self.ymax = max(self.ymax, y)
        self.zmax = max(self.zmax, z)
        self.count += 1

    def to_dict(self) -> dict[str, float] | None:
        if self.count == 0:
            return None
        return {
            "xmin": self.xmin,
            "ymin": self.ymin,
            "zmin": self.zmin,
            "xmax": self.xmax,
            "ymax": self.ymax,
            "zmax": self.zmax,
            "width": self.xmax - self.xmin,
            "height": self.ymax - self.ymin,
        }


@dataclass
class DxfProfile:
    """Structured summary of a DXF drawing's metadata, structure, and quality diagnostics."""

    dxf_path: str
    source_path: str
    dxf_version: str
    acad_ver: str
    encoding: str
    insunits_code: int
    insunits_name: str
    measurement_code: int | None
    measurement_name: str
    lunits_code: int | None
    lunits_name: str
    dimscale: float | None
    ltscale: float | None
    model_bbox: dict[str, float] | None
    audit_errors: list[str] = field(default_factory=list)
    audit_fixes: list[str] = field(default_factory=list)
    layers: list[dict[str, Any]] = field(default_factory=list)
    frozen_or_off_layers: list[dict[str, Any]] = field(default_factory=list)
    model_entity_types: list[tuple[str, int]] = field(default_factory=list)
    block_def_entity_types: list[tuple[str, int]] = field(default_factory=list)
    model_block_inserts: list[dict[str, Any]] = field(default_factory=list)
    block_definitions: list[dict[str, Any]] = field(default_factory=list)
    layouts: list[dict[str, Any]] = field(default_factory=list)
    xrefs: list[dict[str, Any]] = field(default_factory=list)
    external_underlays: list[dict[str, Any]] = field(default_factory=list)
    proxy_entities: list[dict[str, Any]] = field(default_factory=list)
    proxy_objects: list[dict[str, Any]] = field(default_factory=list)
    quality_notes: list[str] = field(default_factory=list)
    dimension_samples: list[dict[str, Any]] = field(default_factory=list)
    text_samples: list[dict[str, Any]] = field(default_factory=list)
    attrib_samples: list[dict[str, Any]] = field(default_factory=list)


def profile_dxf(dxf_path: str | Path, source_path: str | Path | None = None) -> DxfProfile:
    """Inspect a DXF file thoroughly without modifying it."""
    path = Path(dxf_path).resolve()
    doc = ezdxf.readfile(str(path))
    auditor = doc.audit()

    header = doc.header
    insunits_code = int(header.get("$INSUNITS", 0))
    measurement_code = header.get("$MEASUREMENT", None)
    lunits_code = header.get("$LUNITS", None)
    dimscale = header.get("$DIMSCALE", None)
    ltscale = header.get("$LTSCALE", None)

    msp = doc.modelspace()

    # Track modelspace bounding box in one pass (fast, no virtual_entities expansion).
    # Also record header $EXTMIN / $EXTMAX if valid.
    fast_bbox = _FastBBox()
    header_extmin = header.get("$EXTMIN", None)
    header_extmax = header.get("$EXTMAX", None)

    # Count modelspace entities by type, layer, block insert name, proxy entities, Z!=0, etc.
    model_type_counts: Counter[str] = Counter()
    model_layer_counts: Counter[str] = Counter()
    insert_stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "count": 0,
            "layers": Counter(),
            "arrayed_inserts": 0,
            "array_expanded_count": 0,
            "non_uniform_scale": 0,
            "negative_scale": 0,
            "has_attribs": 0,
        }
    )
    proxy_entities: list[dict[str, Any]] = []
    dimension_samples: list[dict[str, Any]] = []
    text_samples: list[dict[str, Any]] = []
    attrib_samples: list[dict[str, Any]] = []
    nonzero_z_entities = 0
    layer0_entities = 0

    for entity in msp:
        etype = entity.dxftype()
        layer = getattr(entity.dxf, "layer", "0")
        model_type_counts[etype] += 1
        model_layer_counts[layer] += 1
        if layer == "0":
            layer0_entities += 1

        # Spot 3D coordinates sneaking into 2D plans and update streaming bbox
        has_nonzero_z = False
        for attr in ("insert", "start", "end", "center", "location"):
            if entity.dxf.hasattr(attr):
                pt = getattr(entity.dxf, attr)
                if hasattr(pt, "x") and hasattr(pt, "y"):
                    pz = float(getattr(pt, "z", 0.0))
                    fast_bbox.add_point(float(pt.x), float(pt.y), pz)
                    if abs(pz) > 1e-6:
                        has_nonzero_z = True
        if etype == "LWPOLYLINE":
            try:
                elev = float(getattr(entity.dxf, "elevation", 0.0))
                if abs(elev) > 1e-6:
                    has_nonzero_z = True
                for x, y, *_ in entity.get_points("xy"):
                    fast_bbox.add_point(float(x), float(y), elev)
            except Exception:
                pass
        if has_nonzero_z:
            nonzero_z_entities += 1

        if etype == "INSERT":
            bname = getattr(entity.dxf, "name", "")
            st = insert_stats[bname]
            st["count"] += 1
            st["layers"][layer] += 1
            rows = int(getattr(entity.dxf, "row_count", 1) or 1)
            cols = int(getattr(entity.dxf, "column_count", 1) or 1)
            if rows > 1 or cols > 1:
                st["arrayed_inserts"] += 1
            st["array_expanded_count"] += rows * cols
            sx = float(getattr(entity.dxf, "xscale", 1.0))
            sy = float(getattr(entity.dxf, "yscale", 1.0))
            sz = float(getattr(entity.dxf, "zscale", 1.0))
            if abs(abs(sx) - abs(sy)) > 1e-4 or abs(abs(sx) - abs(sz)) > 1e-4:
                st["non_uniform_scale"] += 1
            if sx < 0 or sy < 0 or sz < 0:
                st["negative_scale"] += 1
            if len(entity.attribs) > 0:
                st["has_attribs"] += 1
                if len(attrib_samples) < 40:
                    attrs = {a.dxf.tag: _clean_text(a.dxf.text) for a in entity.attribs}
                    attrib_samples.append(
                        {"block": bname, "layer": layer, "handle": entity.dxf.handle, "attribs": attrs}
                    )

        if etype == "ACAD_PROXY_ENTITY":
            proxy_entities.append(
                {
                    "space": "Model",
                    "layer": layer,
                    "handle": entity.dxf.handle,
                    "dxf_class": getattr(entity.dxf, "proxy_entity_class_id", "unknown"),
                }
            )

        if etype == "DIMENSION" and len(dimension_samples) < 30:
            dimension_samples.append(
                {
                    "layer": layer,
                    "handle": entity.dxf.handle,
                    "info": _extract_text_preview(entity),
                }
            )

        if etype in ("TEXT", "MTEXT") and len(text_samples) < 120:
            preview = _extract_text_preview(entity)
            if preview:
                text_samples.append(
                    {"space": "Model", "layer": layer, "type": etype, "text": preview[:160]}
                )

    model_bbox = fast_bbox.to_dict()
    if model_bbox is None and header_extmin and header_extmax:
        try:
            if header_extmin.x <= header_extmax.x and header_extmin.y <= header_extmax.y:
                model_bbox = {
                    "xmin": float(header_extmin.x),
                    "ymin": float(header_extmin.y),
                    "zmin": float(header_extmin.z),
                    "xmax": float(header_extmax.x),
                    "ymax": float(header_extmax.y),
                    "zmax": float(header_extmax.z),
                    "width": float(header_extmax.x - header_extmin.x),
                    "height": float(header_extmax.y - header_extmin.y),
                }
        except Exception:
            pass

    # Inspect block definitions (nested blocks, xrefs, anonymous blocks, proxy entities inside blocks)
    block_def_type_counts: Counter[str] = Counter()
    block_layer_counts: Counter[str] = Counter()
    block_definitions: list[dict[str, Any]] = []
    xrefs: list[dict[str, Any]] = []

    for blk in doc.blocks:
        bname = blk.name
        if bname.startswith("*Model_Space") or bname.startswith("*Paper_Space"):
            continue
        ent_count = 0
        nested_inserts: list[str] = []
        attdef_tags: list[str] = []
        for e in blk:
            ent_count += 1
            et = e.dxftype()
            block_def_type_counts[et] += 1
            blayer = getattr(e.dxf, "layer", "0")
            block_layer_counts[blayer] += 1
            if et == "INSERT":
                nested_inserts.append(getattr(e.dxf, "name", ""))
            elif et == "ATTDEF":
                attdef_tags.append(getattr(e.dxf, "tag", ""))
            elif et == "ACAD_PROXY_ENTITY":
                proxy_entities.append(
                    {
                        "space": f"Block:{bname}",
                        "layer": blayer,
                        "handle": e.dxf.handle,
                        "dxf_class": getattr(e.dxf, "proxy_entity_class_id", "unknown"),
                    }
                )

        block_record = getattr(blk, "block", None)
        is_xref = bool(getattr(block_record, "is_xref", False))
        if is_xref and block_record is not None:
            xrefs.append(
                {
                    "name": bname,
                    "path": getattr(block_record.dxf, "xref_path", ""),
                    "overlay": bool(getattr(block_record, "is_xref_overlay", False)),
                    "insert_count": insert_stats.get(bname, {}).get("count", 0),
                }
            )

        block_definitions.append(
            {
                "name": bname,
                "entity_count": ent_count,
                "is_anonymous": bname.startswith("*"),
                "is_xref": is_xref,
                "nested_blocks": sorted(set(nested_inserts)),
                "attdef_tags": attdef_tags,
                "model_inserts": insert_stats.get(bname, {}).get("count", 0),
            }
        )

    # Inspect layouts (Model + Paperspace tabs)
    layouts: list[dict[str, Any]] = []
    for layout in doc.layouts:
        lname = layout.name
        lcounts: Counter[str] = Counter()
        viewports: list[dict[str, Any]] = []
        for e in layout:
            et = e.dxftype()
            lcounts[et] += 1
            if et == "VIEWPORT":
                try:
                    viewports.append(
                        {
                            "id": getattr(e.dxf, "id", None),
                            "view_height": round(float(getattr(e.dxf, "view_height", 0.0)), 3),
                            "paper_height": round(float(getattr(e.dxf, "height", 0.0)), 3),
                        }
                    )
                except Exception:
                    pass
            elif not layout.is_modelspace and et in ("TEXT", "MTEXT") and len(text_samples) < 160:
                preview = _extract_text_preview(e)
                if preview:
                    text_samples.append(
                        {
                            "space": f"Layout:{lname}",
                            "layer": getattr(e.dxf, "layer", "0"),
                            "type": et,
                            "text": preview[:160],
                        }
                    )
            elif not layout.is_modelspace and et == "ACAD_PROXY_ENTITY":
                proxy_entities.append(
                    {
                        "space": f"Layout:{lname}",
                        "layer": getattr(e.dxf, "layer", "0"),
                        "handle": e.dxf.handle,
                        "dxf_class": getattr(e.dxf, "proxy_entity_class_id", "unknown"),
                    }
                )

        layouts.append(
            {
                "name": lname,
                "is_modelspace": layout.is_modelspace,
                "entity_count": sum(lcounts.values()),
                "top_entity_types": lcounts.most_common(8),
                "viewports": viewports,
            }
        )

    # Inspect layers (status + entity counts)
    layers_info: list[dict[str, Any]] = []
    frozen_or_off: list[dict[str, Any]] = []
    for layer in doc.layers:
        name = layer.dxf.name
        is_on = layer.is_on()
        is_frozen = layer.is_frozen()
        is_locked = layer.is_locked()
        plot_flag = int(getattr(layer.dxf, "plot", 1))
        m_cnt = model_layer_counts.get(name, 0)
        b_cnt = block_layer_counts.get(name, 0)
        entry = {
            "name": name,
            "on": is_on,
            "frozen": is_frozen,
            "locked": is_locked,
            "plot": bool(plot_flag),
            "color": int(getattr(layer.dxf, "color", 7)),
            "linetype": str(getattr(layer.dxf, "linetype", "Continuous")),
            "lineweight": int(getattr(layer.dxf, "lineweight", -3)),
            "model_entities": m_cnt,
            "block_def_entities": b_cnt,
        }
        layers_info.append(entry)
        if not is_on or is_frozen or is_locked or not plot_flag:
            frozen_or_off.append(entry)

    # Inspect external image/PDF/DWF/DGN underlay definitions and proxy objects in OBJECTS section
    external_underlays: list[dict[str, Any]] = []
    proxy_objects: list[dict[str, Any]] = []
    for obj in doc.objects:
        otype = obj.dxftype()
        if otype == "ACAD_PROXY_OBJECT":
            proxy_objects.append(
                {
                    "handle": obj.dxf.handle,
                    "class_id": getattr(obj.dxf, "proxy_object_class_id", "unknown"),
                }
            )
        elif otype in ("IMAGEDEF", "PDFDEFINITION", "DWFDEFINITION", "DGNDEFINITION"):
            external_underlays.append(
                {
                    "type": otype,
                    "handle": obj.dxf.handle,
                    "filename": getattr(obj.dxf, "filename", ""),
                }
            )

    # Format modelspace block insert summary sorted descending by count
    model_block_inserts: list[dict[str, Any]] = []
    for bname, st in sorted(insert_stats.items(), key=lambda kv: (-kv[1]["count"], kv[0])):
        top_layers = ", ".join(f"{ly} ({cnt})" for ly, cnt in st["layers"].most_common(4))
        model_block_inserts.append(
            {
                "name": bname,
                "insert_count": st["count"],
                "expanded_count": st["array_expanded_count"],
                "arrayed_inserts": st["arrayed_inserts"],
                "non_uniform_scale": st["non_uniform_scale"],
                "negative_scale": st["negative_scale"],
                "has_attribs": st["has_attribs"],
                "layers": top_layers,
                "is_anonymous": bname.startswith("*"),
            }
        )

    # Build quality diagnostic notes
    quality_notes: list[str] = []
    if insunits_code == 0:
        quality_notes.append("$INSUNITS is 0 (Unitless) — unit must be verified against known dimensions.")
    if nonzero_z_entities > 0:
        quality_notes.append(f"{nonzero_z_entities} modelspace entities have non-zero Z coordinates.")
    if layer0_entities > 0:
        quality_notes.append(f"{layer0_entities} modelspace entities are drawn directly on layer '0'.")
    anon_inserts = sum(st["count"] for name, st in insert_stats.items() if name.startswith("*"))
    if anon_inserts > 0:
        quality_notes.append(f"{anon_inserts} modelspace INSERTs reference anonymous blocks (*U/*D/*X).")
    non_uniform_total = sum(st["non_uniform_scale"] for st in insert_stats.values())
    if non_uniform_total > 0:
        quality_notes.append(f"{non_uniform_total} block INSERTs have non-uniform X/Y/Z scales.")
    mirrored_total = sum(st["negative_scale"] for st in insert_stats.values())
    if mirrored_total > 0:
        quality_notes.append(f"{mirrored_total} block INSERTs have negative scales (mirrored).")
    arrayed_total = sum(st["arrayed_inserts"] for st in insert_stats.values())
    if arrayed_total > 0:
        quality_notes.append(f"{arrayed_total} block INSERTs are MINSERT / arrayed inserts (row_count*column_count > 1).")
    if proxy_entities or proxy_objects:
        quality_notes.append(
            f"Found {len(proxy_entities)} proxy entities and {len(proxy_objects)} proxy objects (may need exploded/AEC export)."
        )
    if frozen_or_off:
        frozen_cnt = sum(1 for l in frozen_or_off if l["frozen"])
        off_cnt = sum(1 for l in frozen_or_off if not l["on"])
        locked_cnt = sum(1 for l in frozen_or_off if l["locked"])
        quality_notes.append(
            f"Layer state flags: {off_cnt} OFF, {frozen_cnt} FROZEN, {locked_cnt} LOCKED."
        )
    if auditor.has_errors or auditor.has_fixes:
        quality_notes.append(
            f"ezdxf audit reported {len(auditor.errors)} error(s) and {len(auditor.fixes)} fix(es)."
        )

    return DxfProfile(
        dxf_path=str(path),
        source_path=str(source_path or path),
        dxf_version=doc.dxfversion,
        acad_ver=str(header.get("$ACADVER", doc.dxfversion)),
        encoding=doc.encoding,
        insunits_code=insunits_code,
        insunits_name=_insunits_label(insunits_code),
        measurement_code=int(measurement_code) if measurement_code is not None else None,
        measurement_name=MEASUREMENT_NAMES.get(measurement_code, f"Unset ({measurement_code})"),
        lunits_code=int(lunits_code) if lunits_code is not None else None,
        lunits_name=LUNITS_NAMES.get(lunits_code, f"Unset ({lunits_code})"),
        dimscale=float(dimscale) if dimscale is not None else None,
        ltscale=float(ltscale) if ltscale is not None else None,
        model_bbox=model_bbox,
        audit_errors=[getattr(e, "message", str(e)) for e in auditor.errors[:20]],
        audit_fixes=[getattr(f, "message", str(f)) for f in auditor.fixes[:20]],
        layers=sorted(layers_info, key=lambda x: x["name"].lower()),
        frozen_or_off_layers=sorted(frozen_or_off, key=lambda x: x["name"].lower()),
        model_entity_types=model_type_counts.most_common(),
        block_def_entity_types=block_def_type_counts.most_common(),
        model_block_inserts=model_block_inserts,
        block_definitions=sorted(block_definitions, key=lambda x: (-x["model_inserts"], x["name"].lower())),
        layouts=layouts,
        xrefs=xrefs,
        external_underlays=external_underlays,
        proxy_entities=proxy_entities,
        proxy_objects=proxy_objects,
        quality_notes=quality_notes,
        dimension_samples=dimension_samples,
        text_samples=text_samples,
        attrib_samples=attrib_samples,
    )


def render_profile_markdown(profile: DxfProfile, conversion_meta: dict[str, str] | None = None) -> str:
    """Format a DxfProfile into a clean Markdown report for review and saving as output/profile.md."""
    lines: list[str] = []
    lines.append("# CAD Drawing Profile")
    lines.append("")
    lines.append("## 1. File & Conversion Summary")
    lines.append(f"- **Source file:** `{profile.source_path}`")
    lines.append(f"- **DXF file:** `{profile.dxf_path}`")
    lines.append(f"- **DXF version (`$ACADVER`):** `{profile.dxf_version}` (`{profile.acad_ver}`), encoding `{profile.encoding}`")
    if conversion_meta:
        lines.append(f"- **Detected source DWG version:** `{conversion_meta.get('detected_dwg_version') or 'N/A'}`")
        lines.append(f"- **Converter:** `{conversion_meta.get('converter')}`")
    lines.append("")

    lines.append("## 2. Units & Extents")
    lines.append(f"- **`$INSUNITS`:** {profile.insunits_name}")
    lines.append(f"- **`$MEASUREMENT`:** {profile.measurement_name}")
    lines.append(f"- **`$LUNITS`:** {profile.lunits_name}")
    lines.append(f"- **`$DIMSCALE`:** `{profile.dimscale}` | **`$LTSCALE`:** `{profile.ltscale}`")
    if profile.model_bbox:
        bb = profile.model_bbox
        lines.append(
            f"- **Modelspace Bounding Box:** X=[{bb['xmin']:.2f}, {bb['xmax']:.2f}] (width {bb['width']:.2f}), "
            f"Y=[{bb['ymin']:.2f}, {bb['ymax']:.2f}] (height {bb['height']:.2f}), "
            f"Z=[{bb['zmin']:.2f}, {bb['zmax']:.2f}]"
        )
    else:
        lines.append("- **Modelspace Bounding Box:** Unavailable / empty")
    lines.append("")

    lines.append("## 3. Quality Diagnostics")
    if profile.quality_notes:
        for note in profile.quality_notes:
            lines.append(f"- {note}")
    else:
        lines.append("- No obvious structural or unit flags detected.")
    lines.append(
        f"- **Audit:** {len(profile.audit_errors)} error(s), {len(profile.audit_fixes)} fix(es)"
    )
    for err in profile.audit_errors[:10]:
        lines.append(f"  - Audit error: {err}")
    lines.append("")

    lines.append("## 4. Layouts")
    lines.append("| Layout | Type | Entities | Viewports | Top Entity Types |")
    lines.append("|---|---|---:|---:|---|")
    for lay in profile.layouts:
        kind = "Modelspace" if lay["is_modelspace"] else "Paperspace"
        top_str = ", ".join(f"{t}:{c}" for t, c in lay["top_entity_types"])
        lines.append(
            f"| `{lay['name']}` | {kind} | {lay['entity_count']} | {len(lay['viewports'])} | {top_str} |"
        )
    lines.append("")

    lines.append("## 5. Entity Types")
    lines.append("### Modelspace")
    lines.append("| Entity Type | Count |")
    lines.append("|---|---:|")
    for etype, cnt in profile.model_entity_types:
        lines.append(f"| `{etype}` | {cnt} |")
    lines.append("")
    if profile.block_def_entity_types:
        lines.append("### Inside Block Definitions")
        lines.append("| Entity Type | Count |")
        lines.append("|---|---:|")
        for etype, cnt in profile.block_def_entity_types:
            lines.append(f"| `{etype}` | {cnt} |")
        lines.append("")

    lines.append(f"## 6. Layers ({len(profile.layers)} total)")
    lines.append("| Layer | On | Frozen | Locked | Plot | Color | Linetype | Model Entities | Block Def Entities |")
    lines.append("|---|---|---|---|---|---:|---|---:|---:|")
    for ly in profile.layers:
        lines.append(
            f"| `{ly['name']}` | {ly['on']} | {ly['frozen']} | {ly['locked']} | {ly['plot']} | "
            f"{ly['color']} | `{ly['linetype']}` | {ly['model_entities']} | {ly['block_def_entities']} |"
        )
    lines.append("")

    lines.append(f"## 7. Frozen / Off / Locked / Non-Plot Layers ({len(profile.frozen_or_off_layers)})")
    if profile.frozen_or_off_layers:
        lines.append("| Layer | On | Frozen | Locked | Plot | Model Entities | Block Def Entities |")
        lines.append("|---|---|---|---|---|---:|---:|")
        for ly in profile.frozen_or_off_layers:
            lines.append(
                f"| `{ly['name']}` | {ly['on']} | {ly['frozen']} | {ly['locked']} | {ly['plot']} | "
                f"{ly['model_entities']} | {ly['block_def_entities']} |"
            )
    else:
        lines.append("- None.")
    lines.append("")

    lines.append(f"## 8. Block Inserts in Modelspace ({len(profile.model_block_inserts)} distinct names)")
    if profile.model_block_inserts:
        lines.append(
            "| Block Name | Inserts | Array-Expanded | Anon | Arrayed | Non-Uniform Scale | Mirrored | Has Attribs | Layers |"
        )
        lines.append("|---|---:|---:|---|---:|---:|---:|---:|---|")
        for blk in profile.model_block_inserts:
            lines.append(
                f"| `{blk['name']}` | {blk['insert_count']} | {blk['expanded_count']} | "
                f"{blk['is_anonymous']} | {blk['arrayed_inserts']} | {blk['non_uniform_scale']} | "
                f"{blk['negative_scale']} | {blk['has_attribs']} | {blk['layers']} |"
            )
    else:
        lines.append("- No INSERT entities in modelspace.")
    lines.append("")

    lines.append(f"## 9. Block Definitions ({len(profile.block_definitions)} non-space blocks)")
    if profile.block_definitions:
        lines.append("| Block Name | Model Inserts | Entities in Block | Anonymous | Xref | Nested Blocks | ATTDEF Tags |")
        lines.append("|---|---:|---:|---|---|---|-----|")
        for bd in profile.block_definitions:
            nested = ", ".join(bd["nested_blocks"][:6]) + ("..." if len(bd["nested_blocks"]) > 6 else "")
            tags = ", ".join(bd["attdef_tags"][:6])
            lines.append(
                f"| `{bd['name']}` | {bd['model_inserts']} | {bd['entity_count']} | "
                f"{bd['is_anonymous']} | {bd['is_xref']} | {nested or '-'} | {tags or '-'} |"
            )
    else:
        lines.append("- None.")
    lines.append("")

    lines.append(f"## 10. Xrefs & External References ({len(profile.xrefs)} block xrefs, {len(profile.external_underlays)} image/underlay defs)")
    if profile.xrefs:
        for xr in profile.xrefs:
            lines.append(
                f"- **Xref:** `{xr['name']}` | path: `{xr['path']}` | overlay: {xr['overlay']} | inserts: {xr['insert_count']}"
            )
    if profile.external_underlays:
        for ul in profile.external_underlays:
            lines.append(f"- **{ul['type']}** (`{ul['handle']}`): `{ul['filename']}`")
    if not profile.xrefs and not profile.external_underlays:
        lines.append("- None.")
    lines.append("")

    lines.append(f"## 11. Proxy Objects ({len(profile.proxy_entities)} entities, {len(profile.proxy_objects)} objects)")
    if profile.proxy_entities:
        for pe in profile.proxy_entities[:25]:
            lines.append(
                f"- Proxy entity `{pe['handle']}` in `{pe['space']}` on layer `{pe['layer']}` (class `{pe['dxf_class']}`)"
            )
        if len(profile.proxy_entities) > 25:
            lines.append(f"- ... and {len(profile.proxy_entities) - 25} more proxy entities.")
    if profile.proxy_objects:
        for po in profile.proxy_objects[:25]:
            lines.append(f"- Proxy object `{po['handle']}` (class `{po['class_id']}`)")
    if not profile.proxy_entities and not profile.proxy_objects:
        lines.append("- None.")
    lines.append("")

    lines.append("## 12. Sample Dimensions, Attributes & Text (for Discipline & Context Inspection)")
    if profile.dimension_samples:
        lines.append("### Sample DIMENSION Entities")
        for ds in profile.dimension_samples[:25]:
            lines.append(f"- `{ds['handle']}` on `{ds['layer']}`: {ds['info']}")
    if profile.attrib_samples:
        lines.append("### Sample Block Attributes (ATTRIB)")
        for ab in profile.attrib_samples[:25]:
            lines.append(f"- `{ab['block']}` (`{ab['handle']}`, layer `{ab['layer']}`): {ab['attribs']}")
    if profile.text_samples:
        lines.append("### Sample TEXT / MTEXT")
        for ts in profile.text_samples[:120]:
            lines.append(f"- [{ts['space']} | `{ts['layer']}` | {ts['type']}] {ts['text']}")
    lines.append("")

    return "\n".join(lines)


def write_profile_report(
    dxf_path: str | Path,
    output_md_path: str | Path,
    *,
    source_path: str | Path | None = None,
    conversion_meta: dict[str, str] | None = None,
) -> tuple[DxfProfile, Path]:
    """Profile a DXF file and save the Markdown report to output_md_path."""
    profile = profile_dxf(dxf_path, source_path=source_path)
    md = render_profile_markdown(profile, conversion_meta=conversion_meta)
    out = Path(output_md_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    return profile, out
