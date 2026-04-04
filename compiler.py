"""
ARCHITECTURAL KNOWLEDGE COMPILER — Gemini Edition
Compiles industry-standard rules from PDF references into a structured
rules engine for prompt-driven floor plan generation.

Supports: Neufert (Architect's Data) + Time-Saver Standards
Output:   rules_v{n}.json  +  room-rules.ts

Usage:
    1. PDFs in same folder as this script (or ./raw/)
    2. pip install google-genai
    3. Set GEMINI_API_KEY below or in .env
    4. python compile_rules.py
"""

import os
import json
import re
import time
import hashlib
from pathlib import Path
from datetime import datetime

from google import genai
from google.genai import types
from pypdf import PdfReader, PdfWriter

# ── CONFIG ─────────────────────────────────────────────────────────────────────

def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip("\"'")
        if key and key not in os.environ:
            os.environ[key] = value

_load_dotenv(Path(".env"))

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "AIzaSyB4nmZN_rQGIUT311YF_QOxyCYcYQbNl5U")

# Primary + fallback models (can override via .env: GEMINI_MODELS=model1,model2)
GEMINI_MODELS = [
    m.strip()
    for m in os.environ.get("GEMINI_MODELS", "gemini-2.5-pro").split(",")
    if m.strip()
]
GEMINI_MODEL = GEMINI_MODELS[0]

# Directories — script looks here AND in ./raw/
SCRIPT_DIR     = Path(__file__).parent
RAW_DIR        = SCRIPT_DIR / "raw"
STRUCTURED_DIR = SCRIPT_DIR / "structured"
CACHE_DIR      = SCRIPT_DIR / ".cache"
PDF_PART_MAX_PAGES = 400
GAP_FILL_MAX_PASSES = int(os.environ.get("GAP_FILL_MAX_PASSES", "3"))
for d in [RAW_DIR, STRUCTURED_DIR, CACHE_DIR]:
    d.mkdir(exist_ok=True)

# ── SCHEMA (embedded in prompt — Gemini reads it natively) ─────────────────────

EXTRACTION_PROMPT = """
You are a senior architectural knowledge engineer with 20 years of experience.

You have been given two industry-standard architectural reference books:
1. Architect's Data (Neufert)
2. Time-Saver Standards for Building Types

Your task: read BOTH books completely and extract ALL explicit spatial rules
for every building type and room type covered.

EXTRACTION RULES:
- Extract ONLY rules explicitly stated in the text
- DO NOT infer, guess, or add rules not in the text
- Cover ALL building types: residential, office, hospital, school, retail, hotel, library, sports, industrial
- Cover ALL room/space types you find rules for
- For adjacency strength: 1.0 = must be adjacent, 0.7 = strongly preferred, 0.5 = preferred, 0.3 = helpful, 0.1 = optional
- If a field has no data from text, use null or []

Return ONLY a valid JSON object. No explanation. No markdown. No preamble.

Exact schema to follow:

{
  "rooms": [
    {
      "type": "snake_case_room_name",
      "building_type": "one of: residential, office, hospital, school, retail, hotel, library, sports, industrial, general",
      "zone": "one of: public, private, service, circulation, semi_public",
      "group": "functional group e.g. sleeping, social, clinical, circulation, learning, work",
      "floor": "one of: ground, upper, basement, any",
      "adjacent_to": [
        {
          "type": "snake_case_room_name",
          "strength": 0.0,
          "reason": "direct quote or paraphrase from the book"
        }
      ],
      "avoid": [
        {
          "type": "snake_case_room_name",
          "reason": "direct quote or paraphrase from the book"
        }
      ],
      "open_to": ["snake_case_room_name"],
      "requires_natural_light": true,
      "requires_ventilation": true,
      "min_area_m2": null,
      "notes": "any other explicit spatial rule from the text"
    }
  ]
}
"""

# ── BASELINE FALLBACK ──────────────────────────────────────────────────────────
# Only used if Gemini extraction produced nothing for a given room type.

BASELINE = {
    "residential::living_room": {
        "type": "living_room", "building_type": "residential",
        "zone": "public", "group": "social", "floor": "ground",
        "adjacent_to": [
            {"type": "dining",   "strength": 0.9, "reason": "baseline"},
            {"type": "kitchen",  "strength": 0.8, "reason": "baseline"},
            {"type": "hallway",  "strength": 0.7, "reason": "baseline"},
        ],
        "avoid": [
            {"type": "bedroom",  "reason": "baseline — privacy separation"},
            {"type": "bathroom", "reason": "baseline — hygiene separation"},
        ],
        "open_to": [], "requires_natural_light": True,
        "requires_ventilation": True, "min_area_m2": 14, "notes": "",
    },
    "residential::kitchen": {
        "type": "kitchen", "building_type": "residential",
        "zone": "service", "group": "social", "floor": "ground",
        "adjacent_to": [
            {"type": "dining",       "strength": 1.0, "reason": "baseline"},
            {"type": "living_room",  "strength": 0.8, "reason": "baseline"},
            {"type": "utility",      "strength": 0.7, "reason": "baseline"},
        ],
        "avoid": [
            {"type": "bedroom",  "reason": "baseline — noise/odour"},
            {"type": "bathroom", "reason": "baseline — hygiene"},
        ],
        "open_to": [], "requires_natural_light": True,
        "requires_ventilation": True, "min_area_m2": 8, "notes": "",
    },
    "residential::dining": {
        "type": "dining", "building_type": "residential",
        "zone": "public", "group": "social", "floor": "ground",
        "adjacent_to": [
            {"type": "kitchen",     "strength": 1.0, "reason": "baseline"},
            {"type": "living_room", "strength": 0.9, "reason": "baseline"},
        ],
        "avoid": [], "open_to": [], "requires_natural_light": True,
        "requires_ventilation": False, "min_area_m2": 10, "notes": "",
    },
    "residential::bedroom": {
        "type": "bedroom", "building_type": "residential",
        "zone": "private", "group": "sleeping", "floor": "upper",
        "adjacent_to": [
            {"type": "bathroom", "strength": 0.9, "reason": "baseline"},
            {"type": "corridor", "strength": 0.9, "reason": "baseline"},
        ],
        "avoid": [
            {"type": "living_room", "reason": "baseline — noise"},
            {"type": "kitchen",     "reason": "baseline — noise/odour"},
        ],
        "open_to": [], "requires_natural_light": True,
        "requires_ventilation": True, "min_area_m2": 7, "notes": "",
    },
    "residential::bathroom": {
        "type": "bathroom", "building_type": "residential",
        "zone": "private", "group": "sleeping", "floor": "upper",
        "adjacent_to": [
            {"type": "bedroom", "strength": 0.9, "reason": "baseline"},
            {"type": "corridor","strength": 0.7, "reason": "baseline"},
        ],
        "avoid": [
            {"type": "kitchen",     "reason": "baseline — hygiene"},
            {"type": "living_room", "reason": "baseline — privacy"},
            {"type": "dining",      "reason": "baseline — hygiene"},
        ],
        "open_to": [], "requires_natural_light": False,
        "requires_ventilation": True, "min_area_m2": 4, "notes": "",
    },
    "residential::hallway": {
        "type": "hallway", "building_type": "residential",
        "zone": "circulation", "group": "circulation", "floor": "any",
        "adjacent_to": [
            {"type": "living_room", "strength": 0.8, "reason": "baseline"},
            {"type": "bedroom",     "strength": 0.7, "reason": "baseline"},
        ],
        "avoid": [], "open_to": [], "requires_natural_light": False,
        "requires_ventilation": False, "min_area_m2": None, "notes": "",
    },
    "residential::corridor": {
        "type": "corridor", "building_type": "residential",
        "zone": "circulation", "group": "circulation", "floor": "any",
        "adjacent_to": [
            {"type": "bedroom",  "strength": 0.9, "reason": "baseline"},
            {"type": "bathroom", "strength": 0.8, "reason": "baseline"},
        ],
        "avoid": [], "open_to": [], "requires_natural_light": False,
        "requires_ventilation": False, "min_area_m2": None, "notes": "",
    },
    "office::open_plan_office": {
        "type": "open_plan_office", "building_type": "office",
        "zone": "semi_public", "group": "work", "floor": "any",
        "adjacent_to": [
            {"type": "meeting_room", "strength": 0.8, "reason": "baseline"},
            {"type": "breakout",     "strength": 0.7, "reason": "baseline"},
        ],
        "avoid": [{"type": "server_room", "reason": "baseline — noise/heat"}],
        "open_to": [], "requires_natural_light": True,
        "requires_ventilation": True, "min_area_m2": None, "notes": "",
    },
    "office::reception": {
        "type": "reception", "building_type": "office",
        "zone": "public", "group": "circulation", "floor": "ground",
        "adjacent_to": [
            {"type": "lobby",        "strength": 1.0, "reason": "baseline"},
            {"type": "meeting_room", "strength": 0.7, "reason": "baseline"},
        ],
        "avoid": [], "open_to": [], "requires_natural_light": True,
        "requires_ventilation": True, "min_area_m2": None, "notes": "",
    },
    "hospital::operating_theatre": {
        "type": "operating_theatre", "building_type": "hospital",
        "zone": "private", "group": "clinical", "floor": "any",
        "adjacent_to": [
            {"type": "scrub_room",    "strength": 1.0, "reason": "baseline"},
            {"type": "anaesthetic",   "strength": 0.9, "reason": "baseline"},
            {"type": "recovery_room", "strength": 0.9, "reason": "baseline"},
        ],
        "avoid": [
            {"type": "waiting_room", "reason": "baseline — sterile zone"},
            {"type": "corridor",     "reason": "baseline — infection control"},
        ],
        "open_to": [], "requires_natural_light": False,
        "requires_ventilation": True, "min_area_m2": 37, "notes": "",
    },
    "school::classroom": {
        "type": "classroom", "building_type": "school",
        "zone": "semi_public", "group": "learning", "floor": "any",
        "adjacent_to": [
            {"type": "corridor",   "strength": 0.9, "reason": "baseline"},
            {"type": "laboratory", "strength": 0.5, "reason": "baseline"},
        ],
        "avoid": [
            {"type": "gymnasium", "reason": "baseline — noise"},
            {"type": "cafeteria", "reason": "baseline — noise/odour"},
        ],
        "open_to": [], "requires_natural_light": True,
        "requires_ventilation": True, "min_area_m2": 55, "notes": "",
    },
}

# ── NORMALIZATION ──────────────────────────────────────────────────────────────

SYNONYMS = {
    "lounge": "living_room", "sitting_room": "living_room",
    "wc": "toilet", "w.c.": "toilet", "lavatory": "toilet",
    "dining_room": "dining", "dining_area": "dining",
    "study": "home_office",
    "dressing_room": "dressing",
    "hall": "hallway", "entry": "hallway", "entrance": "hallway", "foyer": "hallway",
    "staircase": "corridor", "landing": "corridor", "stair": "corridor",
    "en_suite": "ensuite", "en-suite": "ensuite",
    "store": "storage", "store_room": "storage",
    "cloak": "cloakroom",
}

RESIDENTIAL_FLOOR_OVERRIDES = {
    "kitchen": "ground",
    "living_room": "ground",
    "dining": "ground",
    "open_plan": "ground",
    "lounge": "ground",
    "toilet": "ground",
    "wc": "ground",
    "utility": "ground",
    "utility_room": "ground",
    "laundry": "ground",
    "laundry_area": "ground",
    "bedroom": "upper",
    "master_bedroom": "upper",
    "bedroom_1": "upper",
    "bedroom_2": "upper",
    "bedroom_3": "upper",
    "bedroom_4": "upper",
    "kids_room": "upper",
    "bathroom": "upper",
    "ensuite": "upper",
}

ZONE_ALIASES = {
    "operational": "service",
    "operations": "service",
    "clinical_support": "service",
    "personal_care": "private",
    "technical": "service",
    "reception": "public",
    "outdoor": "public",
    "assembly": "public",
    "performance": "public",
    "sanitary": "service",
    "utility": "service",
    "staff": "private",
}

ALLOWED_ZONES = {
    "public",
    "private",
    "service",
    "circulation",
    "semi_public",
    "semi_private",
    "social",
    "restricted",
    "semi_restricted",
    "n_a",
}

def normalize_type(t: str) -> str:
    key = t.lower().strip().replace(" ", "_").replace("-", "_")
    return SYNONYMS.get(key, key)

def normalize_zone(zone: str) -> str:
    key = str(zone or "").strip().lower().replace("-", "_")
    key = ZONE_ALIASES.get(key, key)
    return key if key in ALLOWED_ZONES else "semi_public"

def _coerce_room_schema(room: dict, default_building_type: str = "general") -> dict | None:
    if not isinstance(room, dict):
        return None

    room_type = normalize_type(str(room.get("type", "")).strip())
    if not room_type:
        return None

    building_type = str(room.get("building_type") or default_building_type or "general").strip().lower()

    adjacent_to = []
    for adj in room.get("adjacent_to", []) or []:
        if not isinstance(adj, dict):
            continue
        adj_type = normalize_type(str(adj.get("type", "")).strip())
        if not adj_type:
            continue
        try:
            strength = float(adj.get("strength", 0.5))
        except Exception:
            strength = 0.5
        adjacent_to.append(
            {
                "type": adj_type,
                "strength": max(0.0, min(1.0, strength)),
                "reason": str(adj.get("reason", "")).strip(),
            }
        )

    avoid = []
    for av in room.get("avoid", []) or []:
        if not isinstance(av, dict):
            continue
        av_type = normalize_type(str(av.get("type", "")).strip())
        if not av_type:
            continue
        avoid.append({"type": av_type, "reason": str(av.get("reason", "")).strip()})

    open_to = []
    for item in room.get("open_to", []) or []:
        value = normalize_type(str(item).strip())
        if value:
            open_to.append(value)

    return {
        "type": room_type,
        "building_type": building_type,
        "zone": normalize_zone(room.get("zone") or "semi_public"),
        "group": str(room.get("group") or "general").strip().lower(),
        "floor": str(room.get("floor") or "any").strip().lower().replace("-", "_"),
        "adjacent_to": adjacent_to,
        "avoid": avoid,
        "open_to": open_to,
        "requires_natural_light": bool(room.get("requires_natural_light", False)),
        "requires_ventilation": bool(room.get("requires_ventilation", False)),
        "min_area_m2": room.get("min_area_m2", None),
        "notes": room.get("notes", None),
    }

def merge_room_rules(extracted_rooms: list[dict]) -> dict:
    merged: dict[str, dict] = {}

    for room in extracted_rooms:
        normalized = _coerce_room_schema(room)
        if not normalized:
            continue

        key = f"{normalized['building_type']}::{normalized['type']}"
        if key not in merged:
            merged[key] = normalized
            continue

        existing = merged[key]

        if not existing.get("notes") and normalized.get("notes"):
            existing["notes"] = normalized["notes"]
        if existing.get("min_area_m2") is None and normalized.get("min_area_m2") is not None:
            existing["min_area_m2"] = normalized["min_area_m2"]

        for field in ["requires_natural_light", "requires_ventilation"]:
            existing[field] = bool(existing.get(field, False) or normalized.get(field, False))

        existing["open_to"] = sorted(set((existing.get("open_to") or []) + (normalized.get("open_to") or [])))

        by_adj_type: dict[str, dict] = {
            a["type"]: a for a in existing.get("adjacent_to", []) if isinstance(a, dict) and a.get("type")
        }
        for adj in normalized.get("adjacent_to", []):
            adj_type = adj.get("type")
            if not adj_type:
                continue
            prev = by_adj_type.get(adj_type)
            if prev is None or float(adj.get("strength", 0)) > float(prev.get("strength", 0)):
                by_adj_type[adj_type] = adj
        existing["adjacent_to"] = list(by_adj_type.values())

        by_avoid_type: dict[str, dict] = {
            a["type"]: a for a in existing.get("avoid", []) if isinstance(a, dict) and a.get("type")
        }
        for av in normalized.get("avoid", []):
            av_type = av.get("type")
            if av_type and av_type not in by_avoid_type:
                by_avoid_type[av_type] = av
        existing["avoid"] = list(by_avoid_type.values())

    return merged

def _collect_undefined_references(merged: dict) -> list[tuple[str, str]]:
    defined = set(merged.keys())
    undefined: set[tuple[str, str]] = set()

    for key, room in merged.items():
        bt = key.split("::", 1)[0] if "::" in key else room.get("building_type", "general")
        refs = []
        refs.extend(adj.get("type", "") for adj in room.get("adjacent_to", []) if isinstance(adj, dict))
        refs.extend(av.get("type", "") for av in room.get("avoid", []) if isinstance(av, dict))
        refs.extend(room.get("open_to", []) or [])

        for ref in refs:
            ref_type = normalize_type(str(ref).strip())
            if not ref_type:
                continue
            ref_key = f"{bt}::{ref_type}"
            if ref_key not in defined:
                undefined.add((bt, ref_type))

    return sorted(undefined)

# ── GEMINI EXTRACTION ──────────────────────────────────────────────────────────

def find_pdfs() -> list[Path]:
    """Find PDFs in script dir or raw/ subfolder."""
    pdfs = list(RAW_DIR.glob("*.pdf")) + list(SCRIPT_DIR.glob("*.pdf"))
    # Deduplicate by name
    seen = set()
    unique = []
    for p in pdfs:
        if p.name not in seen:
            seen.add(p.name)
            unique.append(p)
    return unique


def split_pdf_if_needed(pdf: Path, max_pages: int = PDF_PART_MAX_PAGES) -> list[Path]:
    """Split large PDFs into page-limited parts to avoid model INVALID_ARGUMENT on huge docs."""
    reader = PdfReader(str(pdf))
    total_pages = len(reader.pages)
    if total_pages <= max_pages:
        return [pdf]

    parts_dir = CACHE_DIR / "pdf_parts"
    parts_dir.mkdir(exist_ok=True)

    parts: list[Path] = []
    for start in range(0, total_pages, max_pages):
        end = min(start + max_pages, total_pages)
        part_index = start // max_pages + 1
        out_path = parts_dir / f"{pdf.stem}.part{part_index:02d}.pdf"
        if not out_path.exists():
            writer = PdfWriter()
            for i in range(start, end):
                writer.add_page(reader.pages[i])
            with open(out_path, "wb") as f:
                writer.write(f)
        parts.append(out_path)

    print(f"  Split {pdf.name} into {len(parts)} parts ({max_pages} pages each max)")
    return parts


def expand_pdfs_for_upload(pdfs: list[Path]) -> list[Path]:
    expanded: list[Path] = []
    for pdf in pdfs:
        expanded.extend(split_pdf_if_needed(pdf))
    return expanded


def upload_pdfs(client: genai.Client, pdfs: list[Path]) -> list:
    """Upload PDFs to Gemini Files API. Returns file handles."""
    handles = []
    for pdf in pdfs:
        print(f"  Uploading: {pdf.name} ({pdf.stat().st_size / 1e6:.1f} MB)...")
        handle = None
        last_err = None
        for attempt in range(1, 6):
            try:
                handle = client.files.upload(
                    file=str(pdf),
                    config=types.UploadFileConfig(
                        mime_type="application/pdf",
                        display_name=pdf.stem,
                    )
                )
                break
            except Exception as e:
                last_err = e
                if attempt < 5:
                    wait_s = attempt * 5
                    print(f"    Upload attempt {attempt}/5 failed, retrying in {wait_s}s...")
                    time.sleep(wait_s)
                else:
                    raise RuntimeError(f"Upload failed for {pdf.name} after 5 attempts: {last_err}")

        if handle is None:
            raise RuntimeError(f"Upload failed for {pdf.name}: no handle returned")
        # Wait for processing
        while handle.state.name == "PROCESSING":
            time.sleep(2)
            handle = client.files.get(name=handle.name)
        if handle.state.name != "ACTIVE":
            raise RuntimeError(f"File upload failed for {pdf.name}: {handle.state}")
        print(f"  ✓ Ready: {pdf.name} ({handle.name})")
        handles.append(handle)
    return handles


def generate_with_fallback(client: genai.Client, contents: list, purpose: str) -> tuple[object, str]:
    """Retry generation and fall back across configured models on transient failures."""
    last_err = None
    for model in GEMINI_MODELS:
        for attempt in range(1, 6):
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(temperature=0),
                )
                return response, model
            except Exception as e:
                last_err = e
                if attempt < 5:
                    wait_s = attempt * 5
                    print(f"  {purpose}: {model} attempt {attempt}/5 failed, retrying in {wait_s}s...")
                    time.sleep(wait_s)
                else:
                    print(f"  {purpose}: {model} failed after 5 attempts")
    raise RuntimeError(f"{purpose} failed for all models {GEMINI_MODELS}: {last_err}")


def extract_rules_gemini(client: genai.Client, file_handles: list) -> list[dict]:
    """
    Send both PDFs + extraction prompt to Gemini in ONE call.
    Gemini reads the full books natively — no chunking needed.
    """
    cache_inputs = "".join(h.name for h in file_handles) + EXTRACTION_PROMPT
    ck = hashlib.md5(cache_inputs.encode()).hexdigest()
    cache_file = CACHE_DIR / f"gemini_{ck}.json"

    if cache_file.exists():
        print("  Cache hit — skipping Gemini call")
        with open(cache_file) as f:
            return json.load(f)

    print(f"  Sending to Gemini ({', '.join(GEMINI_MODELS)})...")
    print("  This may take 5–10 minutes for full books...")

    rooms = []
    for idx, fh in enumerate(file_handles, start=1):
        print(f"  Processing file {idx}/{len(file_handles)}: {getattr(fh, 'display_name', fh.name)}")
        contents = [fh, EXTRACTION_PROMPT]
        response, used_model = generate_with_fallback(client, contents, f"Extraction file {idx}/{len(file_handles)}")
        if used_model != GEMINI_MODEL:
            print(f"  Using fallback model: {used_model}")

        raw = response.text.strip()
        raw = re.sub(r"^```json\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)

        data = json.loads(raw)
        rooms.extend(data.get("rooms", []))

    with open(cache_file, "w") as f:
        json.dump(rooms, f, indent=2)

    print(f"  Gemini extracted {len(rooms)} rooms")
    return rooms


def gap_fill_pass(client: genai.Client, merged: dict) -> dict:
    """Second Gemini pass to define referenced-but-undefined room types."""
    gaps = _collect_undefined_references(merged)
    if not gaps:
        print("  No gaps found — skipping gap-fill pass")
        return merged

    print(f"  Found {len(gaps)} undefined referenced rooms — running gap-fill...")
    ck = hashlib.md5((GEMINI_MODEL + "|" + json.dumps(gaps)).encode()).hexdigest()
    cache_file = CACHE_DIR / f"gap_fill_{ck}.json"

    if cache_file.exists():
        print("  Gap-fill cache hit")
        with open(cache_file) as f:
            gap_rooms = json.load(f)
    else:
        gap_list = "\n".join(f"- building_type: {bt}, type: {rt}" for bt, rt in gaps)
        schema_example = {
            "rooms": [
                {
                    "type": "snake_case_room_name",
                    "building_type": "residential",
                    "zone": "public",
                    "group": "social",
                    "floor": "any",
                    "adjacent_to": [{"type": "kitchen", "strength": 0.7, "reason": "..."}],
                    "avoid": [{"type": "bedroom", "reason": "..."}],
                    "open_to": ["living_room"],
                    "requires_natural_light": True,
                    "requires_ventilation": True,
                    "min_area_m2": None,
                    "notes": ""
                }
            ]
        }
        prompt = f"""
You are an architectural knowledge engineer.

The following room types were referenced in extracted rules but were never fully defined.
Define ONLY these exact rooms using architectural standards knowledge.

Rooms to define:
{gap_list}

Return ONLY valid JSON using this exact schema:
{json.dumps(schema_example, indent=2)}

Rules:
- Define ONLY the listed room types
- Keep room type names in snake_case
- strength: 1.0 = must, 0.7 = strongly preferred, 0.5 = preferred, 0.3 = helpful
- No markdown, no explanation
"""

        try:
            response, used_model = generate_with_fallback(client, [prompt], "Gap-fill")
            if used_model != GEMINI_MODEL:
                print(f"  Gap-fill using fallback model: {used_model}")
        except Exception as e:
            print(f"  Gap-fill failed after retries/fallbacks: {e}")
            print("  Continuing without gap-fill for this run.")
            return merged

        if response is None:
            print("  Gap-fill returned no response; continuing without gap-fill.")
            return merged

        raw = response.text.strip()
        raw = re.sub(r"^```json\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)

        data = json.loads(raw)
        gap_rooms = data.get("rooms", [])

        with open(cache_file, "w") as f:
            json.dump(gap_rooms, f, indent=2)

    requested_defaults = {room_type: bt for bt, room_type in gaps}
    added = 0
    for room in gap_rooms:
        if not isinstance(room, dict):
            continue
        default_bt = requested_defaults.get(normalize_type(room.get("type", "")), "general")
        normalized = _coerce_room_schema(room, default_bt)
        if not normalized:
            continue
        key = f"{normalized['building_type']}::{normalized['type']}"
        if key not in merged:
            merged[key] = normalized
            added += 1

    print(f"  Gap-fill: {added} rooms added")
    return merged


def gap_fill_pass_iterative(client: genai.Client, merged: dict) -> dict:
    total_added = 0
    passes_run = 0
    for i in range(1, GAP_FILL_MAX_PASSES + 1):
        passes_run = i
        before_count = len(merged)
        merged = gap_fill_pass(client, merged)
        added = len(merged) - before_count
        total_added += max(0, added)
        if i > 1:
            print(f"  Gap-fill pass {i}: {added} rooms added")
        if added <= 0:
            if i > 1:
                print("  Gap-fill converged (no new rooms added)")
            break

    if GAP_FILL_MAX_PASSES > 1:
        print(f"  Gap-fill total: {total_added} rooms added across {passes_run} pass(es)")
    return merged


def apply_baseline_fallback(merged: dict) -> dict:
    added = 0
    for key, rule in BASELINE.items():
        if key not in merged:
            merged[key] = rule
            added += 1
    if added:
        print(f"  Baseline fallback: added {added} rooms not found in PDFs")
    return merged


def apply_residential_floor_overrides(merged: dict) -> dict:
    overridden = 0
    for rule in merged.values():
        if not isinstance(rule, dict):
            continue
        if rule.get("building_type") != "residential":
            continue
        if rule.get("floor") != "any":
            continue

        room_type = normalize_type(str(rule.get("type", "")).strip())
        override = RESIDENTIAL_FLOOR_OVERRIDES.get(room_type)
        if override:
            rule["floor"] = override
            overridden += 1

    if overridden:
        print(f"  Residential floor overrides: updated {overridden} ambiguous room(s)")
    return merged


def apply_residential_layout_fixes(merged: dict) -> dict:
    """Apply deterministic residential data corrections for planner compatibility."""
    key = "residential::living_room"
    rule = merged.get(key)
    if not isinstance(rule, dict):
        return merged

    avoids = rule.get("avoid", []) or []
    filtered = [a for a in avoids if isinstance(a, dict) and normalize_type(str(a.get("type", "")).strip()) != "kitchen"]
    if len(filtered) != len(avoids):
        rule["avoid"] = filtered
        print("  Residential layout fix: removed living_room -> kitchen avoidance")
    return merged


# ── VALIDATION ────────────────────────────────────────────────────────────────

def validate_rules(rooms: list[dict]) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    room_map = {r["type"]: r for r in rooms}

    for r in rooms:
        rtype = r.get("type", "?")

        if not r.get("zone"):
            warnings.append(f"{rtype}: missing zone")
        if not r.get("floor"):
            warnings.append(f"{rtype}: missing floor")

        adj_types = set()
        for adj in r.get("adjacent_to", []):
            if isinstance(adj, dict):
                t = adj.get("type", "")
                adj_types.add(t)
                if t and t not in room_map:
                    warnings.append(f"{rtype}: adjacent_to unknown type '{t}'")
                s = adj.get("strength", 0)
                if not (0.0 <= s <= 1.0):
                    errors.append(f"{rtype}: adjacent_to '{t}' strength {s} out of range")

        avoid_types = set()
        for av in r.get("avoid", []):
            if isinstance(av, dict):
                t = av.get("type", "")
                avoid_types.add(t)
                if t and t not in room_map:
                    warnings.append(f"{rtype}: avoids unknown type '{t}'")

        for c in adj_types & avoid_types:
            errors.append(f"{rtype}: '{c}' is both adjacent_to AND avoid — conflict!")

    return errors, warnings


# ── VERSIONED OUTPUT ──────────────────────────────────────────────────────────

def get_next_version() -> str:
    existing = list(STRUCTURED_DIR.glob("rules_v*.json"))
    versions = []
    for f in existing:
        m = re.search(r"rules_v(\d+)\.(\d+)\.json", f.name)
        if m:
            versions.append((int(m.group(1)), int(m.group(2))))
    if not versions:
        return "1.0"
    major, minor = max(versions)
    return f"{major}.{minor + 1}"

def save_outputs(rooms: list[dict], version: str, errors: list, warnings: list, pdfs: list[Path]):
    output = {
        "version":    version,
        "generated":  datetime.now().isoformat(),
        "model":      GEMINI_MODEL,
        "source_pdfs": [p.name for p in pdfs],
        "stats": {
            "total_rooms":         len(rooms),
            "building_types":      sorted({r.get("building_type") for r in rooms}),
            "validation_errors":   len(errors),
            "validation_warnings": len(warnings),
        },
        "validation": {"errors": errors, "warnings": warnings},
        "rooms": rooms,
    }

    json_path = STRUCTURED_DIR / f"rules_v{version}.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)
    print(f"  Saved: {json_path}")

    latest_path = STRUCTURED_DIR / "rules_latest.json"
    with open(latest_path, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)
    print(f"  Saved: {latest_path}")


def generate_typescript(rooms: list[dict], version: str):
    by_building: dict[str, list] = {}
    for r in rooms:
        bt = r.get("building_type", "general")
        by_building.setdefault(bt, []).append(r)

    lines = [
        "// AUTO-GENERATED — DO NOT EDIT MANUALLY",
        f"// Version: {version}  |  Model: {GEMINI_MODEL}  |  Generated: {datetime.now().isoformat()}",
        "",
        "export type Zone = 'public' | 'private' | 'service' | 'circulation' | 'semi_public' | 'semi_private' | 'social' | 'restricted' | 'semi_restricted' | 'n_a';",
        "export type Floor = 'ground' | 'upper' | 'basement' | 'any' | 'below_ground' | 'roof' | 'exterior';",
        "export type BuildingType = " + " | ".join(f"'{bt}'" for bt in sorted(by_building.keys())) + ";",
        "",
        "export interface Adjacency {",
        "  type: string;",
        "  strength: number; // 0.0 – 1.0",
        "  reason?: string;",
        "}",
        "",
        "export interface Avoidance {",
        "  type: string;",
        "  reason?: string;",
        "}",
        "",
        "export interface RoomRule {",
        "  type: string;",
        "  building_type: BuildingType;",
        "  source?: string;",
        "  zone: Zone | null;",
        "  group: string | null;",
        "  floor: Floor;",
        "  adjacent_to: Adjacency[];",
        "  avoid: Avoidance[];",
        "  open_to: string[];",
        "  requires_natural_light: boolean | null;",
        "  requires_ventilation: boolean | null;",
        "  min_area_m2: number | null;",
        "  notes: string | null;",
        "}",
        "",
        "export const ROOM_RULES: Record<string, RoomRule> = {",
    ]

    for r in rooms:
        key = f"{r.get('building_type', 'general')}::{r['type']}"
        lines.append(f"  '{key}': {json.dumps(r, ensure_ascii=False)},")
    lines += [
        "};",
        "",
        "export const RESIDENTIAL_FLOOR_OVERRIDES: Record<string, Floor> = {",
        "  kitchen: 'ground',",
        "  living_room: 'ground',",
        "  dining: 'ground',",
        "  open_plan: 'ground',",
        "  lounge: 'ground',",
        "  toilet: 'ground',",
        "  wc: 'ground',",
        "  utility: 'ground',",
        "  utility_room: 'ground',",
        "  laundry: 'ground',",
        "  laundry_area: 'ground',",
        "  bedroom: 'upper',",
        "  master_bedroom: 'upper',",
        "  bedroom_1: 'upper',",
        "  bedroom_2: 'upper',",
        "  bedroom_3: 'upper',",
        "  bedroom_4: 'upper',",
        "  kids_room: 'upper',",
        "  bathroom: 'upper',",
        "  ensuite: 'upper',",
        "};",
        "",
        "export function getRule(buildingType: BuildingType, roomType: string): RoomRule | null {",
        "  return ROOM_RULES[`${buildingType}::${roomType}`] ?? null;",
        "}",
        "",
        "export function getAdjacencies(buildingType: BuildingType, roomType: string): Adjacency[] {",
        "  return getRule(buildingType, roomType)?.adjacent_to ?? [];",
        "}",
        "",
        "export function getAvoidances(buildingType: BuildingType, roomType: string): Avoidance[] {",
        "  return getRule(buildingType, roomType)?.avoid ?? [];",
        "}",
        "",
        "export function getRoomsByBuildingType(buildingType: BuildingType): RoomRule[] {",
        "  return Object.values(ROOM_RULES).filter(r => r.building_type === buildingType);",
        "}",
        "",
        "export function getFloorForRoom(buildingType: BuildingType, roomType: string, totalFloors: number): number {",
        "  if (totalFloors <= 1) return 0;",
        "",
        "  const normalizedRoomType = roomType.toLowerCase().trim().replace(/[\\s-]+/g, '_');",
        "  const rule = getRule(buildingType, roomType);",
        "",
        "  // Explicit rule floor wins first",
        "  if (rule?.floor === 'ground')   return 0;",
        "  if (rule?.floor === 'upper')    return totalFloors - 1;",
        "  if (rule?.floor === 'basement') return -1;",
        "",
        "  // Residential day/night override for ambiguous ('any') rooms",
        "  if (buildingType === 'residential') {",
        "    const override = RESIDENTIAL_FLOOR_OVERRIDES[normalizedRoomType];",
        "    if (override === 'ground') return 0;",
        "    if (override === 'upper') return totalFloors - 1;",
        "",
        "    // Residential circulation can legitimately be upper in multi-floor homes",
        "    if (rule?.floor === 'any' && ['corridor', 'hallway', 'landing'].includes(normalizedRoomType)) {",
        "      return totalFloors - 1;",
        "    }",
        "  }",
        "",
        "  return 0;",
        "}",
        "",
        "export function scoreAdjacency(buildingType: BuildingType, roomA: string, roomB: string): number {",
        "  const rule = getRule(buildingType, roomA);",
        "  if (!rule) return 0;",
        "  if (rule.avoid.find(a => a.type === roomB)) return -1;",
        "  return rule.adjacent_to.find(a => a.type === roomB)?.strength ?? 0;",
        "}",
    ]

    ts_path = STRUCTURED_DIR / "room-rules.ts"
    with open(ts_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"  Saved: {ts_path}")


# ── MAIN ──────────────────────────────────────────────────────────────────────

def main():
    print("\n" + "═" * 60)
    print("  ARCHITECTURAL KNOWLEDGE COMPILER — Gemini Edition")
    print("═" * 60)

    if GEMINI_API_KEY == "YOUR_GEMINI_KEY_HERE":
        raise ValueError("Set GEMINI_API_KEY at the top of the file or in .env")

    client = genai.Client(api_key=GEMINI_API_KEY)

    # Find PDFs
    pdfs = find_pdfs()
    if not pdfs:
        raise FileNotFoundError("No PDFs found. Place them in the same folder as this script or in ./raw/")
    selected_pdfs = [p for p in pdfs if "architect" in p.stem.lower()]
    if not selected_pdfs:
        raise FileNotFoundError("Could not find Architect's Data PDF. Ensure filename contains 'Architect'.")
    selected_pdfs = [selected_pdfs[0]]
    print("\n📚 Using 1 PDF (Architect's Data only):")
    print(f"  - {selected_pdfs[0].name}")

    # Upload to Gemini Files API
    print("\n[1/6] Uploading PDFs to Gemini...")

    upload_pdfs_list = expand_pdfs_for_upload(selected_pdfs)
    file_handles = upload_pdfs(client, upload_pdfs_list)

    # Extract — Gemini reads BOTH books in one call
    print("\n[2/6] Extracting rules (Gemini reads full books)...")

    extracted_rooms = extract_rules_gemini(client, file_handles)
    print(f"  Extracted: {len(extracted_rooms)} raw rooms")

    # Merge
    print("\n[3/6] Merging and normalizing...")

    merged = merge_room_rules(extracted_rooms)

    # Gap-fill pass
    print("\n[4/6] Gap-filling undefined referenced rooms...")

    merged = gap_fill_pass(client, merged)

    # Baseline fallback
    print("\n[5/6] Applying baseline fallback...")

    merged = apply_baseline_fallback(merged)
    merged = apply_residential_floor_overrides(merged)
    merged = apply_residential_layout_fixes(merged)
    rooms = list(merged.values())

    # Validate
    print("\n[6/6] Validating...")

    errors, warnings = validate_rules(rooms)
    print(f"  Errors:   {len(errors)}")
    print(f"  Warnings: {len(warnings)}")
    for e in errors:
        print(f"    ✗ {e}")
    for w in warnings[:15]:
        print(f"    ⚠ {w}")

    # Save
    version = get_next_version()
    print(f"\n💾 Saving version {version}...")
    save_outputs(rooms, version, errors, warnings, selected_pdfs)
    generate_typescript(rooms, version)

    print("\n" + "═" * 60)
    print(f"  DONE — {len(rooms)} rooms compiled")
    print(f"  Version:  {version}")
    print(f"  Output:   ./structured/")
    print("═" * 60 + "\n")


if __name__ == "__main__":
    main()