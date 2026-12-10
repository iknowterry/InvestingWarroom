#!/usr/bin/env python3
"""Investing Warroom — Multi-Model Debate Orchestrator"""

import asyncio
import json
import os
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx
import yaml
from dotenv import load_dotenv

import model_registry
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.rule import Rule
from rich.table import Table

load_dotenv()
console = Console()

# ---------------------------------------------------------------------------
# Config + helpers
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).parent
REPORTS_DIR = BASE_DIR / "reports"
REPORTS_DIR.mkdir(exist_ok=True)


def load_config() -> dict:
    with open(BASE_DIR / "config.yaml") as f:
        return yaml.safe_load(f)


def load_prompt(name: str) -> str:
    return (BASE_DIR / "prompts" / name).read_text()


def load_portfolio_context() -> Optional[str]:
    path = BASE_DIR / "portfolio_context.md"
    if not path.exists():
        return None
    content = path.read_text().strip()
    if not content or content.startswith("# Portfolio Context\n\n> Update this file"):
        return None
    return content


def get_judge(config: dict, debater_ids: list[str]) -> tuple[dict, int]:
    """Pick the next judge round-robin. Returns (judge, rotation_index).

    Does NOT persist the rotation — call commit_judge_rotation() once the
    session actually succeeds, so a crashed run doesn't burn a judge slot.
    """
    rotation_file = BASE_DIR / config["rotation_state"]
    judges = config["models"]["judges"]

    last_index = -1
    if rotation_file.exists():
        try:
            last_index = int(rotation_file.read_text().strip())
        except ValueError:
            pass

    # A judge that is also debating gets skipped. If that leaves one candidate,
    # the same model judges every session and the rotation is rotation in name
    # only — which is exactly the single-lab monopoly this is meant to prevent.
    eligible = [j for j in judges if j["id"] not in debater_ids]
    if len(eligible) < 2:
        console.print(
            f"  [yellow]⚠ Judge rotation is inactive: only {len(eligible)} of "
            f"{len(judges)} judges are eligible (the rest also debate this "
            f"session). Add judges that are not in the debater lineup.[/yellow]"
        )

    # Round-robin, skip if judge model overlaps with any debater
    for offset in range(1, len(judges) + 1):
        candidate_index = (last_index + offset) % len(judges)
        candidate = judges[candidate_index]
        if candidate["id"] not in debater_ids:
            return candidate, candidate_index

    # Fallback: judge lineup fully overlaps the debaters — take the next one
    candidate_index = (last_index + 1) % len(judges)
    return judges[candidate_index], candidate_index


def commit_judge_rotation(config: dict, rotation_index: int) -> None:
    (BASE_DIR / config["rotation_state"]).write_text(str(rotation_index))


def assign_analyst_labels(results: list[dict]) -> list[dict]:
    """Give each debater one anonymous label that holds for the whole session.

    The mapping is shuffled so the label never reveals config order, but it is
    fixed across Round 2, the judge prompt and the report — otherwise a debater
    writing "Analyst 2 is wrong" points at a different model than the one the
    judge knows as Analyst 2.
    """
    order = list(range(len(results)))
    random.shuffle(order)
    labelled = [dict(r) for r in results]
    for label_num, idx in enumerate(order, start=1):
        labelled[idx]["label"] = f"Analyst {label_num}"
    return labelled


def by_label(results: list[dict]) -> list[dict]:
    return sorted(results, key=lambda r: r.get("label", ""))


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text)
    return text[:50].strip("-")


# ---------------------------------------------------------------------------
# Cost tracking
# ---------------------------------------------------------------------------

# USD per 1M tokens, verified against the OpenRouter catalog on 2026-12-10.
# `--check-models` writes live prices to pricing.json, which takes precedence;
# this table is the fallback for a fresh clone where pricing.json is absent.
MODEL_PRICING = {
    # debaters
    "anthropic/claude-sonnet-5.5": {"input": 2.0, "output": 10.0},
    "openai/gpt-6.2-sol-pro": {"input": 2.0, "output": 10.0},
    "google/gemini-4-neon": {"input": 3.0, "output": 15.0},
    "deepseek/deepseek-v4-pro": {"input": 0.555, "output": 1.543},
    # judges
    "anthropic/claude-fable-5.2": {"input": 8.0, "output": 40.0},
    "openai/gpt-6.2-astra-pro": {"input": 8.0, "output": 40.0},
    "google/gemini-4-carbon": {"input": 4.0, "output": 20.0},
}

# Deliberately on the expensive side: an unknown model should over-estimate so
# the budget kill switch still bites, rather than under-count and sail past it.
DEFAULT_PRICING = {"input": 5.0, "output": 25.0}


_unpriced_models: set[str] = set()


def resolved_pricing(model_id: str) -> Optional[dict]:
    """pricing.json (refreshed from OpenRouter) wins over the baked-in table."""
    return model_registry.load_pricing_overrides().get(model_id) \
        or MODEL_PRICING.get(model_id)


def estimate_cost(model_id: str, usage: dict) -> float:
    pricing = resolved_pricing(model_id)
    if pricing is None:
        # Silent drift here would weaken the budget kill switch, so say it once.
        if model_id not in _unpriced_models:
            _unpriced_models.add(model_id)
            console.print(
                f"  [yellow]⚠ No pricing entry for {model_id} — "
                f"cost estimate uses a generic default.[/yellow]"
            )
        pricing = DEFAULT_PRICING
    input_tokens = usage.get("prompt_tokens", 0)
    output_tokens = usage.get("completion_tokens", 0)
    return (input_tokens * pricing["input"] + output_tokens * pricing["output"]) / 1_000_000


# ---------------------------------------------------------------------------
# API call
# ---------------------------------------------------------------------------

MOCK_RESPONSE = """## Position
This is a mock response for dry-run testing. The pipeline is working correctly.

## Reasoning
- Mock bullet 1: Pipeline architecture verified
- Mock bullet 2: Prompt templating working
- Mock bullet 3: Parallel execution confirmed

## Biggest Risk In My Own View
This is a mock — real analysis requires live API calls.

## Confidence
75% — mock confidence for testing purposes."""

MOCK_REBUTTAL_RESPONSE = """## Attack
Mock attack: Analyst 2's claim is unsupported (dry run).

## Defend or Concede
Mock defence of my own position (dry run).

## Updated Position
Unchanged — 75% (dry run)."""

MOCK_JUDGE_RESPONSE = """# Verdict
This is a mock judge verdict. The 3-round pipeline executed successfully end-to-end.

# Confidence
80%

# Dissent Log  ⚠️ MOST IMPORTANT SECTION
No real disagreements — this is a dry-run with mock responses.

# Action Items
- DO NOW: Add your OPENROUTER_API_KEY to .env and run without --dry-run
- THIS WEEK: Update portfolio_context.md with real portfolio data
- WATCH: Monitor API costs per session

# What Would Change This Verdict
1. Real API responses from live models
2. Actual portfolio data in portfolio_context.md
3. A specific investment question"""


class EmptyAnswer(RuntimeError):
    """A model finished without producing any answer text."""


# Visible to the judge and the reader: a cut-off answer must not pass as whole.
TRUNCATION_MARK = "\n\n_[⚠ Answer cut off at the token limit — incomplete.]_"


def reasoning_headroom(config: dict) -> int:
    return int(config.get("reasoning", {}).get("headroom_tokens", 4500))


def reasoning_params(model_id: str, config: dict) -> Optional[dict]:
    """OpenRouter's unified `reasoning` field for this model, if any.

    Models differ in what they honour: gemini-4-neon ignored a token budget
    (4,904 used of 4,000) but respected `effort`. Hence per-model overrides.
    """
    r = config.get("reasoning", {})
    params = r.get("overrides", {}).get(model_id, r.get("default"))
    return dict(params) if params else None


def reasoning_tokens(usage: dict) -> Optional[int]:
    return (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")


async def call_model(
    client: httpx.AsyncClient,
    model_id: str,
    prompt: str,
    config: dict,
    temperature: float,
    dry_run: bool = False,
    is_judge: bool = False,
) -> tuple[str, dict, float]:
    """Returns (content, usage, cost)"""
    if dry_run:
        await asyncio.sleep(0.5)  # simulate latency
        if is_judge:
            mock = MOCK_JUDGE_RESPONSE
        elif "## Attack" in prompt:
            mock = MOCK_REBUTTAL_RESPONSE
        else:
            mock = MOCK_RESPONSE
        return mock, {"prompt_tokens": 0, "completion_tokens": 0}, 0.0

    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise ValueError("OPENROUTER_API_KEY not set in .env")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "HTTP-Referer": "https://github.com/investing-warroom",
        "X-Title": "Investing Warroom",
    }

    # Reasoning models spend hidden "thinking" tokens out of the same max_tokens
    # as the answer. With the old flat 1500 cap, two of four debaters thought
    # until the cap and returned no answer at all, and a third returned 194
    # characters. Give thinking its own budget on top of the answer budget.
    answer_budget = config["budget"]["max_tokens_per_response"]
    reasoning = reasoning_params(model_id, config)
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": answer_budget + reasoning_headroom(config),
        "temperature": temperature,
    }
    if reasoning:
        payload["reasoning"] = reasoning

    for attempt in range(config["timeouts"]["max_retries"] + 1):
        try:
            resp = await client.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=config["timeouts"]["request_timeout_seconds"],
            )
            resp.raise_for_status()
            data = resp.json()
            # OpenRouter reports upstream failures as HTTP 200 with an error body
            if "choices" not in data:
                raise ValueError(data.get("error", data))
            choice = data["choices"][0]
            content = (choice.get("message") or {}).get("content") or ""
            usage = data.get("usage", {})
            cost = estimate_cost(model_id, usage)
            if not content.strip():
                # Not retried: the same request would think its way to the
                # same empty answer and bill again.
                raise EmptyAnswer(
                    f"{model_id} returned no answer "
                    f"(finish_reason={choice.get('finish_reason')}, "
                    f"reasoning_tokens={reasoning_tokens(usage)}) — raise "
                    f"reasoning.headroom_tokens or lower its effort"
                )
            if choice.get("finish_reason") == "length":
                console.print(f"  [yellow]⚠ {model_id} hit the token limit — "
                              f"its answer is cut off[/yellow]")
                content += TRUNCATION_MARK
            return content, usage, cost
        except EmptyAnswer:
            raise
        except (httpx.RequestError, httpx.HTTPStatusError,
                ValueError, KeyError, IndexError) as e:
            if attempt < config["timeouts"]["max_retries"]:
                await asyncio.sleep(2 ** attempt)
            else:
                raise RuntimeError(f"Model {model_id} failed after retries: {e}") from e


# ---------------------------------------------------------------------------
# Pipeline rounds
# ---------------------------------------------------------------------------

# The headings each prompt demands. A model that drops them still "responds",
# so without this check a malformed answer flows into the debate unnoticed.
ROUND1_HEADINGS = ("## Position", "## Reasoning", "## Biggest Risk", "## Confidence")
ROUND2_HEADINGS = ("## Attack", "## Defend or Concede", "## Updated Position")


def flag_format_problems(results: list[dict], key: str,
                         headings: tuple[str, ...], round_name: str) -> None:
    for r in results:
        text = r.get(key)
        if not text:
            continue
        missing = [h for h in headings if h.lower() not in text.lower()]
        if missing:
            r.setdefault("format_issues", {})[round_name] = missing
            console.print(f"  [yellow]⚠ {r['model']['name']} {round_name} answer "
                          f"is missing: {', '.join(missing)}[/yellow]")


async def run_round1(
    question: str,
    portfolio_context: str,
    debaters: list[dict],
    config: dict,
    dry_run: bool,
) -> list[dict]:
    """Blind parallel analysis — all debaters answer independently."""
    prompt_template = load_prompt("round1_blind.txt")
    prompt = prompt_template.replace("{portfolio_context}", portfolio_context).replace(
        "{user_question}", question
    )
    temp = config["temperature"]["debate"]

    async with httpx.AsyncClient() as client:
        tasks = [
            call_model(client, d["id"], prompt, config, temp, dry_run)
            for d in debaters
        ]
        results_raw = await asyncio.gather(*tasks, return_exceptions=True)

    results = []
    for i, (debater, raw) in enumerate(zip(debaters, results_raw)):
        if isinstance(raw, Exception):
            console.print(f"  [yellow]⚠ {debater['name']} failed Round 1: {raw}[/yellow]")
            results.append({"model": debater, "content": None, "cost": 0.0, "failed": True})
        else:
            content, usage, cost = raw
            results.append({"model": debater, "content": content, "cost": cost, "failed": False})

    flag_format_problems(results, "content", ROUND1_HEADINGS, "Round 1")
    return assign_analyst_labels(results)


def format_human_injections(injections: list[str] | None) -> str:
    if not injections:
        return ""
    joined = "\n".join(f"- {i}" for i in injections)
    return (
        "\nA human member of the committee raised these points after Round 1. "
        "Address them alongside the other analysts:\n"
        f"<human_input>\n{joined}\n</human_input>\n"
    )


async def run_round2(
    round1_results: list[dict],
    config: dict,
    dry_run: bool,
    human_injections: list[str] | None = None,
) -> list[dict]:
    """Rebuttal round — each debater sees the others' anonymized Round 1 answers."""
    prompt_template = load_prompt("round2_rebuttal.txt")
    active = [r for r in round1_results if not r["failed"]]
    temp = config["temperature"]["debate"]

    if len(active) < 2:
        console.print("[yellow]⚠ Not enough models for rebuttal round.[/yellow]")
        return round1_results

    def build_rebuttal_prompt(own_result: dict) -> str:
        others = [r for r in active if r["model"]["id"] != own_result["model"]["id"]]
        blocks = []
        for other in by_label(others):
            tag = other["label"].lower().replace(" ", "_")
            blocks.append(f"<{tag}>\n{other['content']}\n</{tag}>")
        return (
            prompt_template
            .replace("{own_answer}", own_result["content"])
            .replace("{other_analysts}", "\n\n".join(blocks))
            .replace("{human_injections}", format_human_injections(human_injections))
        )

    async with httpx.AsyncClient() as client:
        tasks = [
            call_model(client, r["model"]["id"], build_rebuttal_prompt(r), config, temp, dry_run)
            for r in active
        ]

        results_raw = await asyncio.gather(*tasks, return_exceptions=True)

    results = []
    for i, result in enumerate(round1_results):
        if result["failed"]:
            results.append(result)
            continue

        active_idx = next(
            (j for j, a in enumerate(active) if a["model"]["id"] == result["model"]["id"]), None
        )
        if active_idx is None or isinstance(results_raw[active_idx], Exception):
            err = results_raw[active_idx] if active_idx is not None else "skipped"
            console.print(f"  [yellow]⚠ {result['model']['name']} failed Round 2: {err}[/yellow]")
            results.append({**result, "round2": None, "round2_cost": 0.0})
        else:
            content, usage, cost = results_raw[active_idx]
            results.append({**result, "round2": content, "round2_cost": cost})

    flag_format_problems(results, "round2", ROUND2_HEADINGS, "Round 2")
    return results


async def run_round3(
    question: str,
    round2_results: list[dict],
    judge: dict,
    config: dict,
    dry_run: bool,
) -> tuple[str, float]:
    """Judge synthesizes all rounds into a final verdict."""
    prompt_template = load_prompt("round3_judge.txt")

    # Build the all_rounds context
    sections = [f"## Question\n{question}\n"]
    for r in by_label(round2_results):
        name = r.get("label", "Analyst ?")
        r1 = r.get("content") or "(Round 1 unavailable)"
        r2 = r.get("round2") or "(Round 2 unavailable)"
        sections.append(f"### {name}\n\n**Round 1:**\n{r1}\n\n**Round 2:**\n{r2}")

    all_rounds = "\n\n".join(sections)
    prompt = prompt_template.replace("{all_rounds}", all_rounds)

    async with httpx.AsyncClient() as client:
        result = await call_model(
            client, judge["id"], prompt, config,
            config["temperature"]["judge"], dry_run, is_judge=True
        )

    content, usage, cost = result
    return content, cost


# ---------------------------------------------------------------------------
# Report generation
# ---------------------------------------------------------------------------

def build_report(
    question: str,
    round1_results: list[dict],
    round2_results: list[dict],
    verdict: str,
    judge: dict,
    total_cost: float,
    duration_seconds: float,
    dry_run: bool,
) -> str:
    date_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    dry_tag = " [DRY RUN]" if dry_run else ""

    lines = [
        f"# Investing Warroom Report{dry_tag}",
        f"**Date:** {date_str}  ",
        f"**Question:** {question}  ",
        f"**Judge:** {judge['name']} ({judge['id']})  ",
        f"**Duration:** {duration_seconds:.1f}s  ",
        f"**Estimated Cost:** ${total_cost:.4f} USD  ",
        "",
        "---",
        "",
        verdict,
        "",
        "---",
        "",
        "## Round 1 — Blind Analysis",
        "",
    ]

    for r in by_label(round1_results):
        lines.append(f"### {r.get('label', 'Analyst ?')} — {r['model']['name']}")
        if r.get("content"):
            if "Round 1" in r.get("format_issues", {}):
                lines.append(f"> ⚠ Missing sections: {', '.join(r['format_issues']['Round 1'])}\n")
            lines.append(r["content"])
        else:
            lines.append("_Model did not respond._")
        lines.append("")

    lines += ["---", "", "## Round 2 — Rebuttal", ""]
    for r in by_label(round2_results):
        lines.append(f"### {r.get('label', 'Analyst ?')} — {r['model']['name']}")
        if r.get("round2"):
            if "Round 2" in r.get("format_issues", {}):
                lines.append(f"> ⚠ Missing sections: {', '.join(r['format_issues']['Round 2'])}\n")
            lines.append(r["round2"])
        else:
            lines.append("_Model did not respond in Round 2._")
        lines.append("")

    lines += [
        "---",
        "",
        f"*Generated by Investing Warroom | Cost: ${total_cost:.4f} USD*",
    ]

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

NO_DISSENT_MARKERS = (
    "no real disagreement", "no genuine disagreement", "no significant disagreement",
    "unanimous", "all analysts agreed", "there was no disagreement",
)


def looks_unanimous(verdict: str) -> bool:
    """Detect a verdict whose Dissent Log reports nothing — a warning sign per spec."""
    lowered = verdict.lower()
    start = lowered.find("# dissent log")
    if start == -1:
        return False
    section = lowered[start:]
    end = section.find("\n# ", 1)
    if end != -1:
        section = section[:end]
    return any(marker in section for marker in NO_DISSENT_MARKERS)


# ---------------------------------------------------------------------------
# Model freshness
# ---------------------------------------------------------------------------

# Prepended whenever --refresh-models rewrites config.yaml, because yaml.safe_dump
# discards comments and this one is load-bearing.
CONFIG_HEADER = """\
# Lineup written by `warroom.py --refresh-models`.
#
# HARD RULE: no model may appear in both `debaters` and `judges`. A judge that
# also debates is skipped by the rotation, and if that leaves one eligible
# judge, the same model silently judges every session — the single-lab monopoly
# the rotation exists to prevent. Warroom shipped with exactly that bug.
#
# Debaters are mid-tier: independence across labs matters more than raw
# capability, and this round runs 8 calls per session. The judge is large-tier
# because synthesis quality caps the whole report.
#
# `warroom.py --check-models` re-verifies IDs and refreshes pricing.json
# without changing which models are used.

"""

def check_models(config: dict, quiet: bool = False) -> Optional[dict]:
    """Verify the lineup against OpenRouter and refresh pricing.json.

    Safe to run unattended: it never changes which models are used, only what
    we believe they cost and whether they still exist. Returns None if the
    catalog could not be reached — a network problem must not block a session.
    """
    try:
        catalog = model_registry.fetch_catalog()
    except Exception as e:
        console.print(f"  [yellow]⚠ Could not reach the OpenRouter catalog "
                      f"({type(e).__name__}); keeping local pricing.[/yellow]")
        return None

    report = model_registry.verify(config, catalog, MODEL_PRICING)
    model_registry.write_pricing_overrides(catalog, config)
    model_registry.record_check(config)

    for entry in report["missing"]:
        console.print(f"  [red]✗ {entry.get('name', entry['id'])} "
                      f"({entry['id']}) is no longer in the catalog — calls to "
                      f"it will fail.[/red]")
    for item in report["repriced"]:
        console.print(
            f"  [yellow]↻ {item['name']} price moved: "
            f"${item['was']['input']:.2f}/${item['was']['output']:.2f} → "
            f"${item['now']['input']:.2f}/${item['now']['output']:.2f} "
            f"per 1M[/yellow]"
        )
    if not quiet and not report["missing"] and not report["repriced"]:
        console.print(f"  [green]✓[/green] all {len(report['ok'])} models "
                      f"current, pricing unchanged")
    return report


def refresh_models(config: dict, assume_yes: bool = False) -> None:
    """Propose a new lineup and write config.yaml only once a human agrees."""
    try:
        catalog = model_registry.fetch_catalog()
    except Exception as e:
        console.print(f"[red]Could not reach the OpenRouter catalog: {e}[/red]")
        return

    proposal = model_registry.propose_lineup(config, catalog)
    block = model_registry.lineup_to_config_block(proposal)
    current = {m["id"] for m in model_registry.configured_models(config)}
    proposed = {m["id"] for m in block["debaters"] + block["judges"]}

    table = Table(title="Proposed lineup", show_lines=False)
    table.add_column("Role"); table.add_column("Model ID")
    table.add_column("In $/1M", justify="right")
    table.add_column("Out $/1M", justify="right"); table.add_column("")
    for role, models in (("debater", proposal["debaters"]),
                         ("judge", proposal["judges"])):
        for m in models:
            mark = "" if m["id"] in current else "[green]NEW[/green]"
            table.add_row(role, m["id"], f"{m['in']:.2f}", f"{m['out']:.2f}", mark)
    console.print(table)

    # Same token shape as a real session: 2 debate rounds, then one judge call.
    def _cost(m, tin, tout):
        return (tin * m["in"] + tout * m["out"]) / 1_000_000
    debate = sum(_cost(m, 2000, 1200) + _cost(m, 6000, 1200)
                 for m in proposal["debaters"])
    worst = debate + max((_cost(j, 14000, 1500) for j in proposal["judges"]),
                         default=0.0)
    cap = config["budget"]["max_cost_per_session_usd"]
    colour = "green" if worst < cap * 0.75 else "yellow" if worst < cap else "red"
    console.print(f"Estimated session cost (worst-case judge): "
                  f"[{colour}]${worst:.3f}[/{colour}]  (cap ${cap:.2f})")

    dropped = current - proposed
    if dropped:
        console.print(f"[yellow]Dropped:[/yellow] {', '.join(sorted(dropped))}")
    for note in proposal["notes"]:
        console.print(f"[yellow]⚠ {note}[/yellow]")

    if len(block["debaters"]) < 2 or len(block["judges"]) < 2:
        console.print("[red]Refusing to write: a lineup needs at least 2 "
                      "debaters and 2 judges to be worth running.[/red]")
        return
    if proposed == current:
        console.print("[green]Lineup already matches the catalog — "
                      "nothing to change.[/green]")
        model_registry.record_check(config)
        return

    console.print(
        "\n[bold]Read this before accepting.[/bold] Picking the newest model "
        "per lab is a guess: a model may ignore the response format, be a "
        "preview that gets pulled, or reason in a way that suits debate badly. "
        "None of that shows up as an error — the report still looks fine."
    )
    if not assume_yes:
        if input("Write this lineup to config.yaml? [y/N]: ").strip().lower() != "y":
            console.print("[yellow]Left config.yaml unchanged.[/yellow]")
            return

    path = BASE_DIR / "config.yaml"
    raw = yaml.safe_load(path.read_text())
    raw["models"] = block
    # safe_dump drops every comment, and one of those comments is the rule that
    # keeps the judge-overlap bug from coming back. Re-attach it explicitly.
    path.write_text(CONFIG_HEADER + yaml.safe_dump(
        raw, sort_keys=False, allow_unicode=True))
    model_registry.write_pricing_overrides(catalog, raw)
    model_registry.record_check(raw)
    console.print(f"[green]✓ Wrote {path.name}.[/green] Run a --dry-run, then "
                  f"one real session, and read the responses: a model that "
                  f"breaks the format shows up there, not in an error.")


def check_cost_budget(total_cost: float, config: dict) -> bool:
    return total_cost <= config["budget"]["max_cost_per_session_usd"]


async def run_warroom(question: str, dry_run: bool = False,
                      skip_model_check: bool = False):
    start_time = time.time()
    config = load_config()
    debaters = config["models"]["debaters"]
    debater_ids = [d["id"] for d in debaters]

    # Model IDs and prices drift. Verify and reprice automatically once the
    # lineup goes stale, but never swap models behind the user's back.
    refresh_cfg = config.get("model_refresh", {})
    if (refresh_cfg.get("auto_check", True) and not dry_run
            and not skip_model_check and model_registry.is_stale(config)):
        age = model_registry.age_days(config)
        when = "never checked" if age is None else f"last checked {age} days ago"
        console.print(f"[dim]Lineup {when} — verifying against "
                      f"OpenRouter…[/dim]")
        report = check_models(config, quiet=True)
        if report and report["missing"]:
            console.print("[yellow]Run [bold]--refresh-models[/bold] to pick "
                          "replacements.[/yellow]")

    # Portfolio context check
    portfolio_context = load_portfolio_context()
    if portfolio_context is None:
        console.print(Panel(
            "[yellow]portfolio_context.md is empty or not found.[/yellow]\n\n"
            "Do you want to continue with generic analysis (no portfolio context)?",
            title="⚠️  Missing Portfolio Context",
        ))
        answer = input("Continue with generic analysis? [y/N]: ").strip().lower()
        if answer != "y":
            console.print("[red]Aborted.[/red]")
            return
        portfolio_context = "No portfolio context provided. Give general investment analysis."

    judge, rotation_index = get_judge(config, debater_ids)

    console.print(Rule("[bold blue]⚔️  Investing Warroom[/bold blue]"))
    if dry_run:
        console.print("[yellow]DRY RUN MODE — no API calls will be made[/yellow]")
    console.print(f"\n[bold]Question:[/bold] {question}")
    console.print(f"[bold]Debaters:[/bold] {', '.join(d['name'] for d in debaters)}")
    console.print(f"[bold]Judge:[/bold] {judge['name']}\n")

    total_cost = 0.0

    # ---- Round 1 ----
    console.print(Rule("Round 1 — Blind Analysis"))
    with Progress(SpinnerColumn(), TextColumn("{task.description}"), console=console) as progress:
        task = progress.add_task("Running 4 blind analyses in parallel...", total=None)
        round1_results = await run_round1(question, portfolio_context, debaters, config, dry_run)
        progress.update(task, completed=True)

    r1_cost = sum(r["cost"] for r in round1_results)
    total_cost += r1_cost
    active_count = sum(1 for r in round1_results if not r["failed"])
    console.print(f"  [green]✓[/green] {active_count}/{len(debaters)} models responded | Cost: ${r1_cost:.4f}")

    if not check_cost_budget(total_cost, config):
        console.print(f"[red]Cost limit ${config['budget']['max_cost_per_session_usd']} exceeded. Stopping.[/red]")
        return

    # ---- Round 2 ----
    console.print(Rule("Round 2 — Rebuttal"))
    with Progress(SpinnerColumn(), TextColumn("{task.description}"), console=console) as progress:
        task = progress.add_task("Running rebuttals in parallel...", total=None)
        round2_results = await run_round2(round1_results, config, dry_run)
        progress.update(task, completed=True)

    r2_cost = sum(r.get("round2_cost", 0.0) for r in round2_results)
    total_cost += r2_cost
    r2_active = sum(1 for r in round2_results if r.get("round2"))
    console.print(f"  [green]✓[/green] {r2_active}/{len(debaters)} models completed rebuttal | Cost: ${r2_cost:.4f}")

    if not check_cost_budget(total_cost, config):
        console.print(f"[red]Cost limit exceeded. Stopping before judge round.[/red]")
        return

    # ---- Round 3 — Judge ----
    console.print(Rule("Round 3 — Judge"))
    with Progress(SpinnerColumn(), TextColumn("{task.description}"), console=console) as progress:
        task = progress.add_task(f"Judge ({judge['name']}) synthesizing...", total=None)
        verdict, judge_cost = await run_round3(question, round2_results, judge, config, dry_run)
        progress.update(task, completed=True)

    total_cost += judge_cost
    commit_judge_rotation(config, rotation_index)
    console.print(f"  [green]✓[/green] Verdict ready | Cost: ${judge_cost:.4f}")

    duration = time.time() - start_time

    # ---- Build & save report ----
    report_md = build_report(
        question, round1_results, round2_results, verdict,
        judge, total_cost, duration, dry_run
    )

    date_prefix = datetime.now().strftime("%Y-%m-%d")
    slug = slugify(question)
    report_path = REPORTS_DIR / f"{date_prefix}-{slug}.md"
    report_path.write_text(report_md)

    # ---- Display verdict ----
    console.print(Rule("[bold green]Verdict[/bold green]"))
    console.print(Markdown(verdict))

    if looks_unanimous(verdict):
        console.print(Panel(
            "The Dissent Log reports no real disagreement. Unanimity across models "
            "is itself a warning sign — it often means the lineup shares priors "
            "rather than that the answer is safe. Consider swapping in a model "
            "from a different lab before acting on this.",
            title="⚠️  Unanimous verdict",
            border_style="yellow",
        ))

    # ---- Summary ----
    console.print(Rule())
    table = Table(show_header=False, box=None)
    table.add_row("[bold]Report saved:[/bold]", str(report_path))
    table.add_row("[bold]Total cost:[/bold]", f"${total_cost:.4f} USD")
    table.add_row("[bold]Duration:[/bold]", f"{duration:.1f}s")
    console.print(table)


def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Investing Warroom — Multi-Model Investment Debate"
    )
    parser.add_argument("question", nargs="?", help="Investment question to debate")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Mock API responses — test pipeline without spending credits"
    )
    parser.add_argument(
        "--check-models", action="store_true",
        help="Verify the lineup still exists and refresh pricing (no swaps)"
    )
    parser.add_argument(
        "--refresh-models", action="store_true",
        help="Propose an updated lineup from the live catalog, then confirm"
    )
    parser.add_argument(
        "--skip-model-check", action="store_true",
        help="Skip the automatic staleness check for this run"
    )
    parser.add_argument(
        "--yes", action="store_true",
        help="Accept the proposed lineup without prompting (use sparingly)"
    )
    args = parser.parse_args()

    if args.check_models or args.refresh_models:
        config = load_config()
        age = model_registry.age_days(config)
        console.print(Rule("[bold blue]Model registry[/bold blue]"))
        console.print(
            f"Lineup last verified: "
            f"{'never' if age is None else f'{age} days ago'}"
            f"  (stale after {config.get('model_refresh', {}).get('max_age_days', 90)} days)\n"
        )
        if args.refresh_models:
            refresh_models(config, assume_yes=args.yes)
        else:
            check_models(config)
        return

    if not args.question:
        console.print("[red]Usage:[/red] warroom \"your question here\" [--dry-run]")
        console.print("       warroom --check-models | --refresh-models")
        sys.exit(1)

    asyncio.run(run_warroom(args.question, dry_run=args.dry_run,
                            skip_model_check=args.skip_model_check))


if __name__ == "__main__":
    main()
