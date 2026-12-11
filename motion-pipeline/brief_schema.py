#!/usr/bin/env python
# /// script
# requires-python = ">=3.11"
# dependencies = ["jsonschema>=4.18"]
# ///
"""Load and validate a motion brief (motion-brief/1).

Shared by render.py and check.py so both read a brief the same way. Schema
errors and cross-field errors both raise BriefError with every message, never
a partial brief.
"""
from __future__ import annotations

import json
from pathlib import Path

from jsonschema import Draft202012Validator

HERE = Path(__file__).resolve().parent
SCHEMA_PATH = HERE / "brief.schema.json"
DEFAULT_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


class BriefError(ValueError):
    """The brief is invalid. The message lists every problem found."""


def load_brief(path: str | Path) -> dict:
    """Read, validate and normalise a brief. Relative paths resolve from its folder."""
    path = Path(path).resolve()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BriefError(f"cannot read brief {path}: {exc}") from exc

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    problems = [
        f"{'/'.join(str(p) for p in err.path) or '<root>'}: {err.message}"
        for err in sorted(validator.iter_errors(raw), key=str)
    ]

    duration = float(raw.get("duration_s", 0) or 0)
    lines = raw.get("lines", []) if isinstance(raw.get("lines"), list) else []
    seen: set[str] = set()
    for line in lines:
        if not isinstance(line, dict):
            continue
        lid = line.get("id")
        if lid in seen:
            problems.append(f"lines: duplicate id '{lid}'")
        seen.add(lid)
        start = line.get("start_s", 0)
        end = line.get("end_s", duration)
        if isinstance(start, (int, float)) and start >= duration:
            problems.append(f"line '{lid}': start_s {start} is not before duration_s {duration}")
        if isinstance(end, (int, float)) and isinstance(start, (int, float)) and end <= start:
            problems.append(f"line '{lid}': end_s {end} must be after start_s {start}")
        if isinstance(end, (int, float)) and end > duration:
            problems.append(f"line '{lid}': end_s {end} is past duration_s {duration}")

    if problems:
        raise BriefError(f"{path.name} is not a valid motion brief:\n  - " + "\n  - ".join(problems))

    base = path.parent
    brief = json.loads(json.dumps(raw))  # deep copy
    brief["_path"] = str(path)
    font = Path(brief.get("font", DEFAULT_FONT))
    brief["font"] = str(font if font.is_absolute() else (base / font).resolve())
    brief.setdefault("motion", {})
    brief["motion"].setdefault("rise_px", 40)
    brief["motion"].setdefault("fade_s", 0.5)
    if brief.get("audio"):
        audio = brief["audio"]
        audio_path = Path(audio["file"])
        audio["file"] = str(audio_path if audio_path.is_absolute() else (base / audio_path).resolve())
    for line in brief["lines"]:
        line.setdefault("end_s", duration)
    return brief
