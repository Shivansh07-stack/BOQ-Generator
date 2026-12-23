"""DWG to DXF conversion helpers backed by ezdxf.addons.odafc and ODA File Converter."""

from __future__ import annotations

import os
import platform
import shutil
from pathlib import Path
from typing import Optional

import ezdxf
from ezdxf.addons import odafc
from ezdxf.lldxf.validator import dwg_version, is_dxf_file


def _windows_odafc_candidates() -> list[Path]:
    """Return common installation paths for ODAFileConverter.exe on Windows."""
    candidates: list[Path] = []
    program_dirs = [
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("LOCALAPPDATA", ""),
    ]
    for base in program_dirs:
        if not base:
            continue
        oda_root = Path(base) / "ODA"
        if not oda_root.is_dir():
            continue
        # ODA installs into versioned folders such as "ODAFileConverter 27.11.0".
        for exe in sorted(oda_root.glob("ODAFileConverter*/ODAFileConverter.exe"), reverse=True):
            candidates.append(exe)
        direct = oda_root / "ODAFileConverter" / "ODAFileConverter.exe"
        if direct.is_file():
            candidates.append(direct)
    return candidates


def find_odafc_executable(configured_path: Optional[str] = None) -> Optional[Path]:
    """Locate the ODA File Converter executable across config, env, PATH, and standard folders."""
    # Priority: explicit config > env var > PATH > ezdxf default option > standard install dirs
    checks: list[Path] = []
    if configured_path:
        checks.append(Path(configured_path))
    env_path = os.environ.get("ODAFC_PATH")
    if env_path:
        checks.append(Path(env_path))

    which_exe = shutil.which("ODAFileConverter")
    if which_exe:
        checks.append(Path(which_exe))

    system = platform.system()
    if system == "Windows":
        default_opt = odafc.get_win_exec_path()
        if default_opt:
            checks.append(Path(default_opt))
        checks.extend(_windows_odafc_candidates())
    else:
        default_unix = odafc.get_unix_exec_path()
        if default_unix:
            checks.append(Path(default_unix))

    for candidate in checks:
        if candidate and candidate.is_file():
            return candidate
    return None


def configure_odafc(configured_path: Optional[str] = None) -> Path:
    """Point ezdxf.addons.odafc at the installed ODA File Converter binary."""
    exe = find_odafc_executable(configured_path)
    if exe is None:
        raise FileNotFoundError(
            "ODA File Converter was not found. Install it from "
            "https://www.opendesign.com/guestfiles/oda_file_converter "
            "(or via `winget install -e --id ODA.ODAFileConverter`) "
            "and optionally set ODAFC_PATH in .env or conversion.odafc_path in config.yaml."
        )

    if platform.system() == "Windows":
        # ezdxf checks win_exec_path literally against "C:\\Program Files\\ODA\\ODAFileConverter\\..."
        # which misses versioned folders like "ODAFileConverter 27.11.0".
        ezdxf.options.set("odafc-addon", "win_exec_path", str(exe))
    else:
        ezdxf.options.set("odafc-addon", "unix_exec_path", str(exe))
    return exe


def convert_dwg_to_dxf(
    input_path: str | Path,
    output_path: str | Path | None = None,
    *,
    dxf_version: str = "R2018",
    audit: bool = True,
    replace: bool = True,
    odafc_path: Optional[str] = None,
) -> tuple[Path, dict[str, str]]:
    """Convert a DWG file to DXF (or validate/copy an existing DXF) and return (dxf_path, metadata).

    Returns metadata including source format, detected DWG version, converter path, and target version.
    """
    src = Path(input_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Input CAD file not found: {src}")

    ext = src.suffix.lower()
    if output_path is None:
        dest = src.with_suffix(".dxf")
    else:
        dest = Path(output_path).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)

    meta: dict[str, str] = {
        "source_path": str(src),
        "source_ext": ext,
        "output_dxf_path": str(dest),
        "target_dxf_version": dxf_version,
        "converter": "none (input already DXF)",
        "detected_dwg_version": "",
    }

    if ext == ".dxf":
        if not is_dxf_file(str(src)):
            raise ValueError(f"File has .dxf extension but is not a valid ASCII DXF: {src}")
        if src != dest:
            shutil.copy2(src, dest)
        return dest, meta

    if ext != ".dwg":
        raise ValueError(f"Unsupported CAD format '{ext}'. Expected .dwg or .dxf.")

    detected = dwg_version(str(src))
    meta["detected_dwg_version"] = detected or "unknown"

    exe = configure_odafc(odafc_path)
    meta["converter"] = str(exe)

    # ezdxf.addons.odafc.convert writes cleanly via a temp directory and moves to dest.
    odafc.convert(
        source=str(src),
        dest=str(dest),
        version=dxf_version,
        audit=audit,
        replace=replace,
    )

    # Verify the destination file explicitly because some ezdxf versions construct
    # UnknownODAFCError without raising it when the temp output folder is empty.
    if not dest.is_file() or dest.stat().st_size == 0:
        raise RuntimeError(
            f"ODA File Converter finished without producing a non-empty DXF at {dest}"
        )

    return dest, meta
