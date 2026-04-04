# Architectural Knowledge Compiler

Compiles industry-standard spatial rules from PDF references into a
structured rules engine for prompt-driven floor plan generation.

## Setup

```bash
pip install -r requirements.txt
```

## Usage

1. Create a `raw/` folder and drop your PDFs in:
   ```
   raw/
     Architect_s Data.pdf
     Time-saver Standards for Building Types.pdf
   ```

2. Set your OpenAI key at the top of `compile_rules.py`:
   ```python
   OPENAI_API_KEY = "sk-..."
   ```

3. Run:
   ```bash
   python compile_rules.py
   ```

## Output

```
structured/
  rules_v1.0.json     ← versioned rules (increments each run)
  rules_latest.json   ← always points to latest
  room-rules.ts       ← typed TypeScript rules engine
```

## What it does

| Step | What happens |
|------|-------------|
| 1 | Extracts only content pages from PDFs (skips TOC, index, copyright) |
| 2 | Chunks pages into 12k-char batches for LLM |
| 3 | Sends each chunk to GPT-4o-mini with strict schema — extracts only explicit rules |
| 4 | Merges duplicate rooms, keeps highest adjacency strengths |
| 5 | Fills baseline fallback for any room not found in PDFs |
| 6 | Validates — catches conflicts, missing fields, bidirectional errors |

## Caching

Chunks are cached in `.cache/` by content hash.  
Re-running the script won't re-call OpenAI for chunks it has already processed.  
Delete `.cache/` to force a full re-run.

## Schema

Each room rule:

```json
{
  "type": "living_room",
  "building_type": "residential",
  "zone": "public",
  "group": "social",
  "floor": "ground",
  "adjacent_to": [
    { "type": "dining", "strength": 0.9, "reason": "..." }
  ],
  "avoid": [
    { "type": "bathroom", "reason": "..." }
  ],
  "open_to": [],
  "requires_natural_light": true,
  "requires_ventilation": true,
  "min_area_m2": 14,
  "notes": ""
}
```

## TypeScript helpers

```typescript
import { getRule, scoreAdjacency, getFloorForRoom } from './room-rules';

// Get all rules for a room
const rule = getRule('residential', 'living_room');

// Score adjacency between two rooms (-1 = must avoid, 0–1 = preferred)
const score = scoreAdjacency('residential', 'living_room', 'kitchen');

// Get floor index for a room
const floor = getFloorForRoom('residential', 'bedroom', 2); // returns 1
```