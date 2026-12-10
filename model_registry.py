#!/usr/bin/env python3
"""
Model registry — keeps the lineup and pricing honest against OpenRouter.

Two jobs, deliberately kept apart:

  VERIFY + REPRICE  is mechanical and safe, so it can run unattended.
  Does every configured model still exist? Has its price moved? Stale pricing
  silently weakens the budget kill switch, and a retired model ID fails at call
  time rather than startup, so both are worth catching before a session.

  PROPOSE A LINEUP  is a judgement call, so it never writes without consent.
  "Newest model per lab" is a heuristic: it can land on a reasoning-only model
  that ignores the response format, a preview that gets pulled next week, or a
  tier that blows the budget. A bad lineup degrades debate quality invisibly —
  the report still looks fine — which is the same failure mode as the judge
  rotation bug. So the swap is always proposed as a diff for a human to accept.
"""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx

BASE_DIR = Path(__file__).parent
CATALOG_URL = "https://openrouter.ai/api/v1/models"
PRICING_OVERRIDES = BASE_DIR / "pricing.json"

# Domain-specialised or experimental lines that can be the newest in a lab
# without being a general reasoner.
DEFAULT_EXCLUDES = ["cyber", "-exp", "vision", "nano-banana", "omni",
                    "tts", "embed", "guard", "search", "image", "audio"]


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

def fetch_catalog(timeout: float = 45.0) -> list[dict]:
    """Fetch the public OpenRouter model catalog. No API key required."""
    headers = {"X-Title": "Investing Warroom"}
    key = os.getenv("OPENROUTER_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    resp = httpx.get(CATALOG_URL, headers=headers, timeout=timeout)
    resp.raise_for_status()
    data = resp.json().get("data")
    if not isinstance(data, list) or not data:
        raise ValueError("catalog response had no 'data' list")
    return data


def price_per_1m(model: dict) -> Optional[tuple[float, float]]:
    """(input, output) USD per 1M tokens, or None when not priced per token.

    OpenRouter gives per-token prices as strings; "-1" means variable pricing.
    """
    pricing = model.get("pricing") or {}
    try:
        pin = float(pricing.get("prompt", "-1"))
        pout = float(pricing.get("completion", "-1"))
    except (TypeError, ValueError):
        return None
    if pin < 0 or pout < 0:
        return None
    return pin * 1_000_000, pout * 1_000_000


def lab_of(model_id: str) -> str:
    return model_id.split("/")[0]


def is_text_chat(model: dict) -> bool:
    """Output must be text only. "->text+image" is an image generator that
    also captions — it passed the old substring check and got proposed as a
    debater on the first live run."""
    mod = ((model.get("architecture") or {}).get("modality") or "").replace(" ", "")
    if "->" not in mod:
        return False
    inputs, output = mod.split("->", 1)
    return output == "text" and "text" in inputs.split("+")


# ":batch", ":tee", ":free", ":extended" … are delivery variants of a model
# already in the catalog, often at a different price — not distinct models.
# A trailing -MMDD is a pinned snapshot; prefer the moving alias.
_SNAPSHOT = re.compile(r"-\d{4}$")


def is_canonical(model_id: str, exclude_patterns: list[str]) -> bool:
    if ":" in model_id:
        return False
    if _SNAPSHOT.search(model_id):
        return False
    return not any(p in model_id for p in exclude_patterns)


# ---------------------------------------------------------------------------
# Staleness state
# ---------------------------------------------------------------------------

def _state_path(config: dict) -> Path:
    return BASE_DIR / config.get("model_refresh", {}).get("state_file", ".model_check")


def last_checked(config: dict) -> Optional[datetime]:
    path = _state_path(config)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text())["checked_at"]
        stamp = datetime.fromisoformat(raw)
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def age_days(config: dict) -> Optional[int]:
    stamp = last_checked(config)
    if stamp is None:
        return None
    return (datetime.now(timezone.utc) - stamp).days


def is_stale(config: dict) -> bool:
    """True when the lineup has never been checked, or not for max_age_days."""
    age = age_days(config)
    if age is None:
        return True
    return age >= config.get("model_refresh", {}).get("max_age_days", 90)


def record_check(config: dict) -> None:
    _state_path(config).write_text(json.dumps(
        {"checked_at": datetime.now(timezone.utc).isoformat()}, indent=2
    ) + "\n")


# ---------------------------------------------------------------------------
# Verify + reprice
# ---------------------------------------------------------------------------

def configured_models(config: dict) -> list[dict]:
    return config["models"]["debaters"] + config["models"]["judges"]


def verify(config: dict, catalog: list[dict], known_pricing: dict) -> dict:
    """Compare the configured lineup against the live catalog.

    Returns {"missing": [...], "repriced": [...], "ok": [...]}.
    `missing` is the serious one: that ID will fail at call time.
    """
    by_id = {m["id"]: m for m in catalog}
    report = {"missing": [], "repriced": [], "ok": []}

    for entry in configured_models(config):
        mid = entry["id"]
        live = by_id.get(mid)
        if live is None:
            report["missing"].append(entry)
            continue
        live_price = price_per_1m(live)
        local = known_pricing.get(mid)
        if live_price and local:
            lin, lout = live_price
            moved = (abs(lin - local["input"]) > 0.01
                     or abs(lout - local["output"]) > 0.01)
            if moved:
                report["repriced"].append({
                    "id": mid, "name": entry.get("name", mid),
                    "was": local, "now": {"input": lin, "output": lout},
                })
                continue
        report["ok"].append(entry)
    return report


def write_pricing_overrides(catalog: list[dict], config: dict) -> dict:
    """Persist live prices for the configured lineup to pricing.json.

    estimate_cost() prefers this file over the table baked into warroom.py, so
    a refresh fixes cost accounting without a code change.
    """
    by_id = {m["id"]: m for m in catalog}
    out = {}
    for entry in configured_models(config):
        live = by_id.get(entry["id"])
        if not live:
            continue
        p = price_per_1m(live)
        if p:
            out[entry["id"]] = {"input": round(p[0], 6), "output": round(p[1], 6)}
    PRICING_OVERRIDES.write_text(json.dumps(
        {"updated_at": datetime.now(timezone.utc).isoformat(), "pricing": out},
        indent=2,
    ) + "\n")
    return out


def load_pricing_overrides() -> dict:
    if not PRICING_OVERRIDES.exists():
        return {}
    try:
        return json.loads(PRICING_OVERRIDES.read_text()).get("pricing", {})
    except (json.JSONDecodeError, OSError):
        return {}


# ---------------------------------------------------------------------------
# Propose a lineup (never auto-applied)
# ---------------------------------------------------------------------------

def propose_lineup(config: dict, catalog: list[dict]) -> dict:
    """Suggest a debater/judge lineup: newest qualifying model per lab.

    Heuristic by design — a human reads the diff. Keeping one model per lab is
    the part that actually matters; which model within the lab is secondary.
    """
    opts = config.get("model_refresh", {})
    labs = opts.get("labs", ["anthropic", "openai", "google", "deepseek"])
    deb_max = float(opts.get("debater_output_price_max", 20.0))
    # Without a floor, "newest under the cap" picks the lab's small model
    # whenever it ships after the mid-tier one (Haiku over Sonnet).
    deb_min = float(opts.get("debater_output_price_min", 1.0))
    judge_min = float(opts.get("judge_output_price_min", 12.0))
    exclude = opts.get("exclude_patterns", DEFAULT_EXCLUDES)

    usable = []
    for m in catalog:
        if not is_text_chat(m) or not is_canonical(m["id"], exclude):
            continue
        p = price_per_1m(m)
        if not p:
            continue
        if (m.get("context_length") or 0) < 32_000:
            continue  # round 3 feeds the judge the whole debate
        usable.append({"id": m["id"], "name": m.get("name", m["id"]),
                       "lab": lab_of(m["id"]), "created": m.get("created") or 0,
                       "in": p[0], "out": p[1]})

    def newest(pool):
        # same-day releases tie on `created`; the shorter id is the base model
        return sorted(pool, key=lambda x: (-x["created"], len(x["id"]), x["id"]))

    debaters, judges, notes = [], [], []

    for lab in labs:
        pool = [m for m in usable
                if m["lab"] == lab and deb_min <= m["out"] <= deb_max]
        if pool:
            debaters.append(newest(pool)[0])
        else:
            notes.append(f"no debater candidate for '{lab}' between "
                         f"${deb_min:g} and ${deb_max:g}/1M output")

    chosen = {d["id"] for d in debaters}
    for lab in labs:
        pool = [m for m in usable if m["lab"] == lab
                and m["out"] >= judge_min and m["id"] not in chosen]
        if pool:
            judges.append(newest(pool)[0])

    if len(judges) < 2:
        notes.append("fewer than 2 eligible judges — rotation would be "
                     "inactive; widen judge_output_price_min or add a lab")

    return {"debaters": debaters, "judges": judges, "notes": notes}


def lineup_to_config_block(proposal: dict) -> dict:
    """Shape the proposal like config.yaml's models section."""
    def short(m):
        return {"id": m["id"], "name": m["name"].split(":")[-1].strip()[:24]}
    return {
        "debaters": [short(m) for m in proposal["debaters"]],
        "judges": [short(m) for m in proposal["judges"]],
    }
