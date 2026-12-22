"""Local Hugging Face LLM classification: 4-bit NF4 on CUDA GPU, GTX 16xx float16/float32 guard, overrides & batch pipeline."""

from __future__ import annotations

import argparse
import ctypes
import gc
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field, field_validator
import yaml


PROMPT_VERSION = "v3"

SLOT_TO_DISCIPLINE = {
    "electrical": "Electrical",
    "plumbing": "Plumbing & Sanitary",
    "doors": "Doors & Windows",
    "windows": "Doors & Windows",
    "ventilators": "Doors & Windows",
    "walls": "Masonry & Walls",
    "areas": "Flooring & Finishes",
}

SLOT_EXPECTED_CATEGORIES = {
    "electrical": {"Electrical"},
    "plumbing": {"Plumbing & Sanitary"},
    "doors": {"Doors & Windows"},
    "windows": {"Doors & Windows"},
    "ventilators": {"Doors & Windows"},
    "walls": {"Masonry & Walls"},
    "areas": {"Flooring & Finishes", "Structural"},
}


class ClassificationResult(BaseModel):
    """Strict JSON schema for classifying one unique CAD item (LLM never sets quantity or price)."""

    material_name: str = Field(description="Standard BOQ material / fixture / equipment name")
    category: str = Field(
        description=(
            "One of: Electrical, Plumbing & Sanitary, Doors & Windows, "
            "Masonry & Walls, Flooring & Finishes, Furniture & Fixtures, "
            "Structural, Non-Material / Annotation, Unknown"
        )
    )
    spec: str = Field(default="", description="Key rating/size/material specification from drawing text")
    is_material: bool = Field(description="False if pure annotation, grid marker, or title-block symbol")
    evidence: str = Field(default="", description="Short quote/reference to block, layer, legend, or nearby text")
    confidence: float = Field(ge=0.0, le=1.0)

    @field_validator("evidence", "spec", mode="before")
    @classmethod
    def _coerce_list_to_str(cls, val: Any) -> str:
        if isinstance(val, list):
            return ", ".join(str(x) for x in val)
        return "" if val is None else str(val)


@dataclass
class LoadedLocalLLM:
    """Holds an initialized local quantized Hugging Face model OR fake test generator."""

    model_id: str
    compute_dtype: str
    device: str
    vram_allocated_mb: float
    vram_reserved_mb: float
    vram_peak_mb: float
    vram_total_mb: float
    fallback_reason: str | None
    model: Any
    tokenizer: Any
    generate_fn: Callable[[str, str | None], str] | None = None


@dataclass
class ClassifiedItemRecord:
    """Enriched classification attached to one measured row."""

    unique_key: str
    material_name: str
    category: str
    spec: str
    is_material: bool
    evidence: str
    confidence: float
    source: str  # "llm", "llm_retry", "cache", "override", "fake_llm"
    brand: str = ""
    needs_review: bool = False
    review_reason: str = ""
    sheet_image_path: str = ""
    symbol_crop_path: str = ""


def _strip_thinking_and_fences(raw_text: str) -> str:
    """Remove any stray <think>...</think> blocks or markdown fences before JSON parsing."""
    text = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text


def _is_broken_generation(text: str, scores: tuple[Any, ...] | None) -> tuple[bool, str]:
    """Detect GTX 16xx float16 NaN/Inf logits or garbled output."""
    import torch

    if scores:
        for step_logits in scores:
            if torch.isnan(step_logits).any() or torch.isinf(step_logits).any():
                return True, "NaN or Inf detected in generation logits"

    cleaned = _strip_thinking_and_fences(text)
    if not cleaned:
        return True, "Empty generation output"
    if "\ufffd" in text:
        return True, "Replacement character (garbled decoding) detected"
    if re.search(r"(.)\1{12,}", cleaned):
        return True, "Repeated character garbage detected"
    try:
        parsed = json.loads(cleaned)
        if not isinstance(parsed, dict):
            return True, f"Probe JSON was {type(parsed).__name__}, expected object"
    except Exception as exc:
        return True, f"Probe output is not valid JSON ({exc}): {cleaned[:120]}"
    return False, "ok"


def _apply_chat_template(
    tokenizer: Any,
    messages: list[dict[str, str]],
    *,
    enable_thinking: bool = False,
) -> str:
    """Format chat prompt with thinking disabled for Qwen3, compatible with Qwen2.5."""
    try:
        return tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=enable_thinking,
        )
    except TypeError:
        return tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True,
        )


def _generate_deterministic(
    model: Any,
    tokenizer: Any,
    prompt: str,
    *,
    max_new_tokens: int,
    enable_thinking: bool = False,
    system_prompt: str | None = None,
) -> tuple[str, tuple[Any, ...] | None]:
    """Run deterministic greedy generation (do_sample=False) on CUDA."""
    import torch

    messages: list[dict[str, str]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    formatted = _apply_chat_template(
        tokenizer,
        messages,
        enable_thinking=enable_thinking,
    )
    inputs = tokenizer([formatted], return_tensors="pt").to("cuda:0")

    if hasattr(model, "generation_config"):
        model.generation_config.do_sample = False
        model.generation_config.temperature = None
        model.generation_config.top_p = None
        model.generation_config.top_k = None

    with torch.no_grad():
        outputs = model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            do_sample=False,
            pad_token_id=tokenizer.eos_token_id,
            return_dict_in_generate=True,
            output_scores=True,
        )

    prompt_len = inputs["input_ids"].shape[1]
    new_tokens = outputs.sequences[0][prompt_len:]
    decoded = tokenizer.decode(new_tokens, skip_special_tokens=True)
    return decoded, getattr(outputs, "scores", None)


def _free_cuda(model: Any = None, tokenizer: Any = None) -> None:
    import torch

    del model, tokenizer
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        torch.cuda.ipc_collect()


def _available_commit_mb() -> float | None:
    """Return free Windows virtual commit charge in MiB, or None on non-Windows."""
    if os.name != "nt":
        return None
    try:
        class _MEMSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]
        st = _MEMSTATUSEX()
        st.dwLength = ctypes.sizeof(_MEMSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return float(st.ullAvailPageFile) / (1024.0 ** 2)
    except Exception:
        return None
    return None


def _is_oom_error(exc: Exception) -> bool:
    if isinstance(exc, MemoryError):
        return True
    msg = str(exc).lower()
    return (
        "out of memory" in msg
        or "cuda error: out of memory" in msg
        or "dispatched on the cpu" in msg
        or "not enough gpu" in msg
        or "ram or disk" in msg
        or "os error 1455" in msg
        or "paging file" in msg
    )


def load_local_llm(
    model_id: str = "Qwen/Qwen3-4B",
    fallback_model_id: str = "Qwen/Qwen2.5-1.5B-Instruct",
    *,
    compute_dtype: str = "auto",
    enable_thinking: bool = False,
    require_cuda: bool = True,
) -> LoadedLocalLLM:
    """Load 4-bit NF4 Hugging Face model strictly on CUDA GPU with GTX 16xx dtype probe & OOM fallback."""
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    if not torch.cuda.is_available():
        if require_cuda:
            raise RuntimeError(
                "CUDA GPU is required (no silent CPU fallback allowed). torch.cuda.is_available() is False."
            )
        raise RuntimeError("No CUDA device available.")

    gpu_name = torch.cuda.get_device_name(0)
    total_mb = torch.cuda.get_device_properties(0).total_memory / (1024**2)

    dtypes_to_try: list[tuple[torch.dtype, str]]
    if compute_dtype == "float16":
        dtypes_to_try = [(torch.float16, "float16")]
    elif compute_dtype == "float32":
        dtypes_to_try = [(torch.float32, "float32")]
    else:
        dtypes_to_try = [(torch.float16, "float16"), (torch.float32, "float32")]

    candidate_models = [model_id]
    if fallback_model_id and fallback_model_id != model_id:
        candidate_models.append(fallback_model_id)

    fallback_reasons: list[str] = []

    for mdl_idx, candidate in enumerate(candidate_models):
        # Guard Windows commit limit before mapping large (>3B) primary shards so OS error 1455
        # doesn't poison virtual commit before fallback loads.
        avail_mb = _available_commit_mb()
        if (
            mdl_idx == 0
            and len(candidate_models) > 1
            and avail_mb is not None
            and avail_mb < 7200.0
            and any(tag in candidate.upper() for tag in ("4B", "7B", "8B"))
        ):
            msg = (
                f"OOM / commit guard for {candidate} on Windows ({avail_mb:.0f} MiB free commit < 7200 MiB required); "
                f"switching directly to fallback {fallback_model_id}"
            )
            print(f"[LLM] {msg}", flush=True)
            fallback_reasons.append(msg)
            continue

        for dtype, dtype_label in dtypes_to_try:
            model = None
            tokenizer = None
            try:
                torch.cuda.reset_peak_memory_stats(0)
                bnb_config = BitsAndBytesConfig(
                    load_in_4bit=True,
                    bnb_4bit_quant_type="nf4",
                    bnb_4bit_compute_dtype=dtype,
                    bnb_4bit_use_double_quant=True,
                )
                tokenizer = AutoTokenizer.from_pretrained(candidate)
                if tokenizer.pad_token is None and tokenizer.eos_token is not None:
                    tokenizer.pad_token = tokenizer.eos_token

                # Force all weights onto GPU 0 (`{"": 0}`) with explicit dtype & use_kernels=False for Windows stability
                model = AutoModelForCausalLM.from_pretrained(
                    candidate,
                    dtype=dtype,
                    quantization_config=bnb_config,
                    device_map={"": 0},
                    low_cpu_mem_usage=True,
                    use_kernels=False,
                )
                model.eval()

                cpu_params = [n for n, p in model.named_parameters() if p.device.type != "cuda"]
                if cpu_params:
                    raise RuntimeError(
                        f"Refusing silent CPU placement: {len(cpu_params)} parameters landed on CPU ({cpu_params[:3]})."
                    )

                probe_prompt = (
                    'Output ONLY this exact JSON object, nothing else: {"ok": true, "item": "ceiling light"}'
                )
                probe_text, probe_scores = _generate_deterministic(
                    model,
                    tokenizer,
                    probe_prompt,
                    max_new_tokens=96,
                    enable_thinking=enable_thinking,
                )
                broken, reason = _is_broken_generation(probe_text, probe_scores)
                if broken:
                    msg = f"{candidate} in {dtype_label} failed GTX 16xx stability probe: {reason}"
                    print(f"[LLM] {msg}", flush=True)
                    fallback_reasons.append(msg)
                    _free_cuda(model, tokenizer)
                    continue

                alloc_mb = torch.cuda.memory_allocated(0) / (1024**2)
                reserved_mb = torch.cuda.memory_reserved(0) / (1024**2)
                peak_mb = torch.cuda.max_memory_allocated(0) / (1024**2)

                return LoadedLocalLLM(
                    model_id=candidate,
                    compute_dtype=dtype_label,
                    device=f"cuda:0 ({gpu_name})",
                    vram_allocated_mb=round(alloc_mb, 1),
                    vram_reserved_mb=round(reserved_mb, 1),
                    vram_peak_mb=round(peak_mb, 1),
                    vram_total_mb=round(total_mb, 1),
                    fallback_reason="; ".join(fallback_reasons) if fallback_reasons else None,
                    model=model,
                    tokenizer=tokenizer,
                )

            except Exception as exc:
                _free_cuda(model, tokenizer)
                gc.collect()
                time.sleep(0.5)
                if _is_oom_error(exc):
                    msg = f"OOM with {candidate} ({dtype_label}) on {total_mb:.0f} MiB GPU: {str(exc).splitlines()[0][:140]}"
                    print(f"[LLM] {msg}", flush=True)
                    fallback_reasons.append(msg)
                    break
                msg = f"Error loading/probing {candidate} ({dtype_label}): {exc}"
                print(f"[LLM] {msg}", flush=True)
                fallback_reasons.append(msg)
                if mdl_idx == len(candidate_models) - 1 and dtype == dtypes_to_try[-1]:
                    raise

    raise RuntimeError("Failed to load any local Hugging Face LLM on CUDA: " + " | ".join(fallback_reasons))


def _load_cache(cache_path: Path) -> dict[str, Any]:
    if cache_path.is_file():
        try:
            return json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_cache(cache_path: Path, data: dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _build_classification_prompts(item: dict[str, Any]) -> tuple[str, str]:
    """Build deterministic short prompt for classifying one CAD item.

    Important: Small quantized LLMs (1.5B-4B) can falsely set `is_material=false` when
    prompted with negative phrasing like 'set is_material=false only for...'. Using a
    clear positive rule (fixtures/lights/switches/doors/plumbing -> is_material=true) plus
    two balanced domain examples resolves that failure reliably.
    """
    payload_str = json.dumps(item, sort_keys=True, ensure_ascii=True)
    system_prompt = (
        "You classify one construction CAD item into a strict BOQ JSON object.\n"
        "Output ONLY raw JSON with keys: material_name, category, spec, is_material, evidence, confidence.\n"
        "Allowed categories: Electrical, Plumbing & Sanitary, Doors & Windows, "
        "Masonry & Walls, Flooring & Finishes, Furniture & Fixtures, "
        "Structural, Non-Material / Annotation, Unknown.\n"
        "Rules:\n"
        "1. Set is_material=true for ALL building materials, lights, fans, switches, sockets, switch boxes, plumbing fixtures, traps, pipes, doors, windows, ventilators, walls, and finishes.\n"
        "2. Set is_material=false ONLY if the item is purely a drawing annotation, grid marker, logo, dimension, or title-block graphic (category='Non-Material / Annotation').\n"
        "3. Match category cleanly to sheet_discipline, block name, and nearby_text (interpret minor CAD spelling typos carefully).\n"
        "4. Always cite specific clues from block, layer, legend, or nearby_text in evidence.\n"
        'Example 1: {"block":"DOOR_PANEL","layer":"0","sheet_discipline":"Doors & Windows","nearby_text":"D1 3\'-0\\" Flush Door","measurement_kind":"count (Nos)"}\n'
        'Output 1: {"material_name":"Flush Wooden Door","category":"Doors & Windows","spec":"D1 (~3\'-0\\")","is_material":true,"evidence":"block DOOR_PANEL + nearby text D1 Flush Door","confidence":0.92}\n'
        'Example 2: {"block":"CLG_LAMP","layer":"E-LITE","sheet_discipline":"Electrical","nearby_text":"Bedroom Switch (CL) Ceiling Light","measurement_kind":"count (Nos)"}\n'
        'Output 2: {"material_name":"Ceiling Light Fixture","category":"Electrical","spec":"LED Ceiling Light Point","is_material":true,"evidence":"block CLG_LAMP on Electrical sheet + nearby text Ceiling Light","confidence":0.90}'
    )
    return system_prompt, f"Item: {payload_str}"


def classify_single_item(
    llm: LoadedLocalLLM,
    item: dict[str, Any],
    *,
    cache_dir: str | Path = "cache",
    max_new_tokens: int = 180,
    max_retries: int = 1,
    enable_thinking: bool = False,
) -> tuple[ClassificationResult, str]:
    """Classify ONE CAD item deterministically to validated JSON, with 1 retry and disk cache."""
    cache_path = Path(cache_dir) / "classify_cache.json"
    cache = _load_cache(cache_path)

    payload_str = json.dumps(item, sort_keys=True, ensure_ascii=True)
    cache_key = hashlib.sha256(
        f"{PROMPT_VERSION}:{llm.model_id}:{llm.compute_dtype}:{payload_str}".encode("utf-8")
    ).hexdigest()[:24]
    if cache_key in cache:
        return ClassificationResult.model_validate(cache[cache_key]), "cache"

    system_prompt, base_prompt = _build_classification_prompts(item)
    prompt = base_prompt
    last_error = ""
    raw = ""

    for attempt in range(max_retries + 1):
        if llm.generate_fn is not None:
            raw = llm.generate_fn(prompt, system_prompt)
        else:
            raw, _scores = _generate_deterministic(
                llm.model,
                llm.tokenizer,
                prompt,
                max_new_tokens=max_new_tokens,
                enable_thinking=enable_thinking,
                system_prompt=system_prompt,
            )
        cleaned = _strip_thinking_and_fences(raw)
        try:
            result = ClassificationResult.model_validate_json(cleaned)
            cache[cache_key] = result.model_dump()
            _save_cache(cache_path, cache)
            src = "llm" if attempt == 0 else "llm_retry"
            if llm.generate_fn is not None:
                src = "fake_llm" if attempt == 0 else "fake_llm_retry"
            return result, src
        except Exception as exc:
            last_error = str(exc)
            prompt = (
                f"{base_prompt}\n"
                f"Previous output was invalid JSON ({last_error[:100]}). "
                "Reply ONLY with the raw JSON object, no prose or markdown."
            )

    raise ValueError(f"Failed Pydantic JSON validation after {max_retries + 1} attempts: {last_error} | raw={raw[:200]}")


def load_overrides(overrides_path: str | Path = "overrides.yaml") -> list[dict[str, Any]]:
    """Load manual project overrides from overrides.yaml."""
    p = Path(overrides_path)
    if not p.is_file():
        return []
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return list(data.get("items", []) or [])


def _match_field(pattern: str | None, value: str, *, regex_ok: bool = True) -> bool:
    if pattern is None or pattern == "":
        return True
    pat = str(pattern).strip()
    if regex_ok and pat.startswith("regex:"):
        return re.search(pat[6:], value, re.IGNORECASE) is not None
    return pat.lower() == value.strip().lower()


def match_override(
    item_payload: dict[str, Any],
    override_rules: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return matching override dict if any rule in overrides.yaml matches this item."""
    blk = str(item_payload.get("block", ""))
    lyr = str(item_payload.get("layer", ""))
    leg = str(item_payload.get("legend_text", ""))
    spec = str(item_payload.get("spec_hint", ""))
    for rule in override_rules:
        m = rule.get("match", {}) or {}
        if not _match_field(m.get("block"), blk):
            continue
        if not _match_field(m.get("layer"), lyr):
            continue
        if m.get("legend_text") and str(m["legend_text"]).lower() not in leg.lower():
            continue
        if m.get("spec") and str(m["spec"]).lower() not in spec.lower():
            continue
        return dict(rule.get("override", {}) or {})
    return None


def _render_symbol_crop(
    doc: Any,
    handles: list[str],
    out_path: Path,
) -> str:
    """Render a close-up PNG crop around the first entity handle so cryptic blocks are inspectable."""
    if doc is None or not handles:
        return ""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from ezdxf.addons.drawing import Frontend, RenderContext
        from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
    except Exception:
        return ""

    h0 = handles[0].split("[")[0]
    ent = None
    for e in doc.modelspace():
        if e.dxf.handle == h0:
            ent = e
            break
    if ent is None or not hasattr(ent.dxf, "insert"):
        return ""

    # Compute world bbox of insert vertices
    xs: list[float] = []
    ys: list[float] = []
    try:
        for ve in ent.virtual_entities():
            dt = ve.dxftype()
            if dt == "LINE":
                xs.extend([ve.dxf.start.x, ve.dxf.end.x])
                ys.extend([ve.dxf.start.y, ve.dxf.end.y])
            elif dt == "LWPOLYLINE":
                for p in ve.get_points():
                    xs.append(p[0])
                    ys.append(p[1])
            elif dt in ("CIRCLE", "ARC"):
                c, r = ve.dxf.center, ve.dxf.radius
                xs.extend([c.x - r, c.x + r])
                ys.extend([c.y - r, c.y + r])
    except Exception:
        pass

    if not xs or not ys:
        ins = ent.dxf.insert
        xs = [ins.x - 15.0, ins.x + 15.0]
        ys = [ins.y - 15.0, ins.y + 15.0]

    pad = max(12.0, 0.45 * max(max(xs) - min(xs), max(ys) - min(ys)))
    xmin, xmax = min(xs) - pad, max(xs) + pad
    ymin, ymax = min(ys) - pad, max(ys) + pad

    # Subset nearby modelspace entities for crisp fast crop rendering
    sub_doc = doc
    fig = plt.figure(figsize=(3.5, 3.5), dpi=140)
    ax = fig.add_axes([0.05, 0.05, 0.9, 0.9])
    try:
        ctx = RenderContext(sub_doc)
        backend = MatplotlibBackend(ax)
        Frontend(ctx, backend).draw_layout(sub_doc.modelspace(), finalize=False)
        ax.set_xlim(xmin, xmax)
        ax.set_ylim(ymin, ymax)
        ax.set_aspect("equal", adjustable="box")
        ax.axis("off")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(str(out_path), bbox_inches="tight", pad_inches=0.05)
    except Exception:
        return ""
    finally:
        plt.close(fig)
    return str(out_path)


def _evaluate_review_reasons(
    *,
    result: ClassificationResult,
    source: str,
    slot: str,
    block_name: str,
    threshold: float,
) -> list[str]:
    """Return human-readable Needs Review triggers for a classified item."""
    if source == "override":
        return []
    reasons: list[str] = []
    if result.confidence < threshold:
        reasons.append(f"Low LLM confidence ({result.confidence:.2f} < {threshold:.2f})")
    ev = result.evidence.strip().lower()
    if not ev or ev in ("none", "n/a", "unknown", "null"):
        reasons.append("No text/block evidence cited")
    if not result.is_material:
        reasons.append("Classified as non-material / annotation (confirm exclusion)")

    expected_cats = SLOT_EXPECTED_CATEGORIES.get(slot, set())
    if expected_cats and result.category not in expected_cats and result.category != "Non-Material / Annotation":
        reasons.append(
            f"Category/discipline mismatch: sheet slot '{slot}' vs LLM category '{result.category}'"
        )

    # Flag very cryptic CAD block names if confidence wasn't high
    clean_blk = re.sub(r"[^A-Za-z0-9]", "", block_name)
    if (len(clean_blk) <= 2 or re.match(r"^\d+$", clean_blk)) and result.confidence < 0.85:
        reasons.append(f"Cryptic CAD block name '{block_name}' needs visual/human confirmation in overrides.yaml")

    return reasons


def classify_measured_items(
    items: list[Any],
    config: dict[str, Any],
    *,
    llm: LoadedLocalLLM | None = None,
    overrides_path: str | Path = "overrides.yaml",
    doc: Any = None,
    output_dir: str | Path = "output",
) -> dict[str, ClassifiedItemRecord]:
    """Deduplicate unique measured items, apply overrides first, classify with local LLM, and check review rules."""
    llm_cfg = config.get("llm", {})
    out_cfg = config.get("output", {})
    cache_dir = out_cfg.get("cache_dir", "cache")
    threshold = float(llm_cfg.get("review_confidence_threshold", 0.7))
    max_new_tokens = int(llm_cfg.get("max_new_tokens", 180))
    max_retries = int(llm_cfg.get("max_retries", 1))
    enable_thinking = bool(llm_cfg.get("enable_thinking", False))

    override_rules = load_overrides(overrides_path)

    # Build unique item table across floors/sheets so LLM is only invoked once per unique type
    unique_payloads: dict[str, tuple[dict[str, Any], list[Any]]] = {}
    item_to_ukey: dict[str, str] = {}

    for it in items:
        discipline = SLOT_TO_DISCIPLINE.get(it.slot, "Unknown")
        norm_spec = it.spec_hint if it.slot == "doors" else ""
        ukey = f"{discipline}|{it.slot}|{it.resolved_name}|{it.layer}|{it.measurement_kind}|{norm_spec}"
        item_to_ukey[it.item_id] = ukey
        if ukey not in unique_payloads:
            payload = {
                "id": hashlib.sha1(ukey.encode("utf-8")).hexdigest()[:10],
                "block": it.resolved_name or it.block_name,
                "layer": it.layer,
                "sheet_discipline": discipline,
                "legend_text": it.legend_text,
                "nearby_text": "; ".join(it.nearby_texts[:4]) + (f"; spec {it.spec_hint}" if it.spec_hint else ""),
                "measurement_kind": f"{it.measurement_kind} ({it.unit})",
                "spec_hint": it.spec_hint,
            }
            unique_payloads[ukey] = (payload, [it])
        else:
            unique_payloads[ukey][1].append(it)

    out_path = Path(output_dir)
    sheets_png_dir = out_path / "sheets"
    crops_dir = out_path / "crops"

    classifications_by_ukey: dict[str, ClassifiedItemRecord] = {}
    lazy_llm = llm

    # Check disk cache upfront against configured model IDs so warm re-runs avoid reloading 3GB weights
    cache_path = Path(cache_dir) / "classify_cache.json"
    disk_cache = _load_cache(cache_path)
    configured_models: list[tuple[str, str]] = []
    if lazy_llm is not None:
        configured_models = [(lazy_llm.model_id, lazy_llm.compute_dtype)]
    else:
        for mdl in (str(llm_cfg.get("model", "Qwen/Qwen3-4B")), str(llm_cfg.get("fallback_model", "Qwen/Qwen2.5-1.5B-Instruct"))):
            if mdl:
                for dt_lbl in ("float16", "float32"):
                    configured_models.append((mdl, dt_lbl))

    for ukey, (payload, group_items) in unique_payloads.items():
        rep_item = group_items[0]
        ov = match_override(payload, override_rules)
        brand = ""
        if ov is not None and "material_name" in ov and "category" in ov:
            spec_val = str(ov.get("spec") or rep_item.spec_hint or "")
            res = ClassificationResult(
                material_name=str(ov["material_name"]),
                category=str(ov["category"]),
                spec=spec_val,
                is_material=bool(ov.get("is_material", True)),
                evidence="Manual override rule in overrides.yaml",
                confidence=1.0,
            )
            brand = str(ov.get("brand") or "")
            src = "override"
        else:
            llm_payload = {k: v for k, v in payload.items() if k != "spec_hint"}
            payload_str = json.dumps(llm_payload, sort_keys=True, ensure_ascii=True)
            cached_res: ClassificationResult | None = None
            for m_id, dt_lbl in configured_models:
                ck = hashlib.sha256(f"{PROMPT_VERSION}:{m_id}:{dt_lbl}:{payload_str}".encode("utf-8")).hexdigest()[:24]
                if ck in disk_cache:
                    cached_res = ClassificationResult.model_validate(disk_cache[ck])
                    break

            if cached_res is not None:
                res = cached_res
                src = "cache"
            else:
                if lazy_llm is None:
                    lazy_llm = load_local_llm(
                        model_id=str(llm_cfg.get("model", "Qwen/Qwen3-4B")),
                        fallback_model_id=str(llm_cfg.get("fallback_model", "Qwen/Qwen2.5-1.5B-Instruct")),
                        compute_dtype=str(llm_cfg.get("compute_dtype", "auto")),
                        enable_thinking=enable_thinking,
                        require_cuda=bool(llm_cfg.get("require_cuda", True)),
                    )
                res, src = classify_single_item(
                    lazy_llm,
                    llm_payload,
                    cache_dir=cache_dir,
                    max_new_tokens=max_new_tokens,
                    max_retries=max_retries,
                    enable_thinking=enable_thinking,
                )
            if ov is not None:
                # Partial override wins over LLM fields
                if ov.get("material_name"):
                    res.material_name = str(ov["material_name"])
                if ov.get("category"):
                    res.category = str(ov["category"])
                if ov.get("spec") is not None:
                    res.spec = str(ov["spec"])
                if "is_material" in ov:
                    res.is_material = bool(ov["is_material"])
                if ov.get("brand"):
                    brand = str(ov["brand"])
                src = "override"

        review_reasons = _evaluate_review_reasons(
            result=res,
            source=src,
            slot=rep_item.slot,
            block_name=rep_item.resolved_name or rep_item.block_name,
            threshold=threshold,
        )
        sheet_img = sheets_png_dir / f"{rep_item.sheet_id}.png"
        sheet_img_str = str(sheet_img) if sheet_img.exists() else ""
        crop_str = ""
        if review_reasons and doc is not None and rep_item.handles and rep_item.measurement_kind == "count":
            safe_blk = re.sub(r"[^A-Za-z0-9_]+", "_", rep_item.block_name)[:32]
            crop_file = crops_dir / f"{rep_item.sheet_id}_{safe_blk}.png"
            crop_str = _render_symbol_crop(doc, rep_item.handles, crop_file)

        classifications_by_ukey[ukey] = ClassifiedItemRecord(
            unique_key=ukey,
            material_name=res.material_name,
            category=res.category,
            spec=res.spec or rep_item.spec_hint,
            is_material=res.is_material,
            evidence=res.evidence,
            confidence=res.confidence,
            source=src,
            brand=brand,
            needs_review=bool(review_reasons),
            review_reason="; ".join(review_reasons),
            sheet_image_path=sheet_img_str,
            symbol_crop_path=crop_str,
        )

    return {it.item_id: classifications_by_ukey[item_to_ukey[it.item_id]] for it in items}


def run_probe_smoke_test(config_path: str | Path = "config.yaml") -> None:
    """Load the configured local LLM, report VRAM usage, and run one Ceiling Light JSON classification."""
    cfg: dict[str, Any] = {}
    p = Path(config_path)
    if p.is_file():
        cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    llm_cfg = cfg.get("llm", {})

    llm = load_local_llm(
        model_id=str(llm_cfg.get("model", "Qwen/Qwen3-4B")),
        fallback_model_id=str(llm_cfg.get("fallback_model", "Qwen/Qwen2.5-1.5B-Instruct")),
        compute_dtype=str(llm_cfg.get("compute_dtype", "auto")),
        enable_thinking=bool(llm_cfg.get("enable_thinking", False)),
        require_cuda=bool(llm_cfg.get("require_cuda", True)),
    )
    print(
        f"Loaded model: {llm.model_id} | compute_dtype={llm.compute_dtype} | device={llm.device}\n"
        f"VRAM allocated={llm.vram_allocated_mb:.1f} MiB | reserved={llm.vram_reserved_mb:.1f} MiB | "
        f"peak={llm.vram_peak_mb:.1f} MiB / {llm.vram_total_mb:.1f} MiB total"
    )
    if llm.fallback_reason:
        print(f"Fallback notes: {llm.fallback_reason}")

    sample_item = {
        "id": "ELEC-CLG-01",
        "block": "CLG_LAMP",
        "layer": "0",
        "sheet_discipline": "Electrical",
        "nearby_text": "ROOM 1 Switch (CL) Ceiling Light Point",
        "measurement_kind": "count (Nos)",
    }
    res, source = classify_single_item(
        llm,
        sample_item,
        cache_dir=cfg.get("output", {}).get("cache_dir", "cache"),
        max_new_tokens=int(llm_cfg.get("max_new_tokens", 180)),
        max_retries=int(llm_cfg.get("max_retries", 1)),
        enable_thinking=bool(llm_cfg.get("enable_thinking", False)),
    )
    import torch

    post_alloc = torch.cuda.memory_allocated(0) / (1024**2)
    post_peak = torch.cuda.max_memory_allocated(0) / (1024**2)
    print(f"Classification source={source} | post-infer allocated={post_alloc:.1f} MiB | peak={post_peak:.1f} MiB")
    print("Valid JSON classification:", res.model_dump_json(indent=2))


def run_batch_from_files(
    batch_in_path: str | Path,
    batch_out_path: str | Path,
    *,
    config_path: str | Path = "config.yaml",
    overrides_path: str | Path = "overrides.yaml",
    output_dir: str | Path = "output",
) -> None:
    """Classify all measured items in measurements.json in a clean standalone process."""
    import dataclasses
    from types import SimpleNamespace

    cfg = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    meas_data = json.loads(Path(batch_in_path).read_text(encoding="utf-8"))
    item_objs = [SimpleNamespace(**row) for row in meas_data.get("items", [])]
    classified = classify_measured_items(
        item_objs,
        cfg,
        overrides_path=overrides_path,
        doc=None,
        output_dir=output_dir,
    )
    Path(batch_out_path).write_text(
        json.dumps({k: dataclasses.asdict(v) for k, v in classified.items()}, indent=2),
        encoding="utf-8",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Local Hugging Face LLM smoke test & classifier")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--overrides", default="overrides.yaml", help="Path to overrides.yaml")
    parser.add_argument("--output-dir", default="output", help="Output directory path")
    parser.add_argument("--test", action="store_true", help="Load model, report VRAM, and classify 1 sample item")
    parser.add_argument("--batch-in", default=None, help="Input measurements.json path")
    parser.add_argument("--batch-out", default=None, help="Output classified.json path")
    args = parser.parse_args()
    if args.test:
        run_probe_smoke_test(args.config)
    elif args.batch_in and args.batch_out:
        run_batch_from_files(
            args.batch_in,
            args.batch_out,
            config_path=args.config,
            overrides_path=args.overrides,
            output_dir=args.output_dir,
        )
