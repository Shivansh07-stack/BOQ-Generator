"""CAD conversion, profiling, sheet indexing, context analysis, and extraction."""

from .context import SheetContext, TagRecord, collect_sheet_context, entity_plain_text, find_nearby_texts
from .convert import configure_odafc, convert_dwg_to_dxf, find_odafc_executable
from .extract import (
    ExtractedEntity,
    ExtractionResult,
    extract_approved_sheets,
    iter_approved_sheet_slots,
    resolve_anonymous_block,
)
from .profile_dwg import DxfProfile, profile_dxf, write_profile_report
from .sheet_index import SheetIndexRow, build_sheet_index, export_sheet_index_excel
from .sheets import (
    SheetAssignmentResult,
    SheetRegion,
    assign_entities_to_sheets,
    detect_sheets,
    render_marked_up_sheets,
    render_sheets_to_png,
    save_sheet_assignment_cache,
)

__all__ = [
    "DxfProfile",
    "ExtractedEntity",
    "ExtractionResult",
    "SheetAssignmentResult",
    "SheetContext",
    "SheetIndexRow",
    "SheetRegion",
    "TagRecord",
    "assign_entities_to_sheets",
    "build_sheet_index",
    "collect_sheet_context",
    "configure_odafc",
    "convert_dwg_to_dxf",
    "detect_sheets",
    "entity_plain_text",
    "export_sheet_index_excel",
    "extract_approved_sheets",
    "find_nearby_texts",
    "find_odafc_executable",
    "iter_approved_sheet_slots",
    "profile_dxf",
    "render_marked_up_sheets",
    "render_sheets_to_png",
    "resolve_anonymous_block",
    "save_sheet_assignment_cache",
    "write_profile_report",
]
