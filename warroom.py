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


def get_judge(config: dict, debater_ids: list[str]) -> dict:
    rotation_file = BASE_DIR / config["rotation_state"]
    judges = config["models"]["judges"]

    last_index = -1
    if rotation_file.exists():
        try:
            last_index = int(rotation_file.read_text().strip())
        except ValueError:
            pass

    # Round-robin, skip if judge model overlaps with any debater
    for offset in range(1, len(judges) + 1):
        candidate_index = (last_index + offset) % len(judges)
        candidate = judges[candidate_index]
        if candidate["id"] not in debater_ids:
            rotation_file.write_text(str(candidate_index))
            return candidate

    # Fallback: just pick next even if overlap
    candidate_index = (last_index + 1) % len(judges)
    rotation_file.write_text(str(candidate_index))
    return judges[candidate_index]


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text)
    return text[:50].strip("-")


# ---------------------------------------------------------------------------
# Cost tracking
# ---------------------------------------------------------------------------

# Rough per-token pricing (USD per 1M tokens) — update as needed
MODEL_PRICING = {
    "anthropic/claude-sonnet-4-5": {"input": 3.0, "output": 15.0},
    "anthropic/claude-opus-4": {"input": 15.0, "output": 75.0},
    "openai/gpt-4o": {"input": 5.0, "output": 15.0},
    "google/gemini-2.5-pro": {"input": 1.25, "output": 10.0},
    "deepseek/deepseek-chat": {"input": 0.14, "output": 0.28},
}

DEFAULT_PRICING = {"input": 5.0, "output": 15.0}


def estimate_cost(model_id: str, usage: dict) -> float:
    pricing = MODEL_PRICING.get(model_id, DEFAULT_PRICING)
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
        mock = MOCK_JUDGE_RESPONSE if is_judge else MOCK_RESPONSE
        return mock, {"prompt_tokens": 0, "completion_tokens": 0}, 0.0

    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise ValueError("OPENROUTER_API_KEY not set in .env")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "HTTP-Referer": "https://github.com/investing-warroom",
        "X-Title": "Investing Warroom",
    }

    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": config["budget"]["max_tokens_per_response"],
        "temperature": temperature,
    }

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
            content = data["choices"][0]["message"]["content"]
            usage = data.get("usage", {})
            cost = estimate_cost(model_id, usage)
            return content, usage, cost
        except (httpx.TimeoutException, httpx.HTTPStatusError) as e:
            if attempt < config["timeouts"]["max_retries"]:
                await asyncio.sleep(2 ** attempt)
            else:
                raise RuntimeError(f"Model {model_id} failed after retries: {e}") from e


# ---------------------------------------------------------------------------
# Pipeline rounds
# ---------------------------------------------------------------------------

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

    return results


async def run_round2(
    round1_results: list[dict],
    config: dict,
    dry_run: bool,
) -> list[dict]:
    """Rebuttal round — each debater sees the others' anonymized Round 1 answers."""
    prompt_template = load_prompt("round2_rebuttal.txt")
    active = [r for r in round1_results if not r["failed"]]
    temp = config["temperature"]["debate"]

    if len(active) < 2:
        console.print("[yellow]⚠ Not enough models for rebuttal round.[/yellow]")
        return round1_results

    async def build_rebuttal_prompt(own_result: dict) -> str:
        own_answer = own_result["content"]
        others = [r for r in active if r["model"]["id"] != own_result["model"]["id"]]
        random.shuffle(others)  # shuffle to anonymize ordering bias

        prompt = prompt_template.replace("{own_answer}", own_answer)
        for idx, other in enumerate(others[:3], start=1):
            prompt = prompt.replace(f"{{analyst_{idx}}}", other["content"] or "")

        # Fill any unused analyst slots
        for idx in range(len(others) + 1, 4):
            prompt = prompt.replace(f"{{analyst_{idx}}}", "(No response — analyst unavailable)")

        return prompt

    async with httpx.AsyncClient() as client:
        tasks = []
        prompts = []
        for result in active:
            p = await build_rebuttal_prompt(result)
            prompts.append(p)
            tasks.append(call_model(client, result["model"]["id"], p, config, temp, dry_run))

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
    for i, r in enumerate(round2_results, start=1):
        name = f"Analyst {i}"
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

    for i, r in enumerate(round1_results, start=1):
        lines.append(f"### Analyst {i} — {r['model']['name']}")
        if r.get("content"):
            lines.append(r["content"])
        else:
            lines.append("_Model did not respond._")
        lines.append("")

    lines += ["---", "", "## Round 2 — Rebuttal", ""]
    for i, r in enumerate(round2_results, start=1):
        lines.append(f"### Analyst {i} — {r['model']['name']}")
        if r.get("round2"):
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

def check_cost_budget(total_cost: float, config: dict) -> bool:
    return total_cost <= config["budget"]["max_cost_per_session_usd"]


async def run_warroom(question: str, dry_run: bool = False):
    start_time = time.time()
    config = load_config()
    debaters = config["models"]["debaters"]
    debater_ids = [d["id"] for d in debaters]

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

    judge = get_judge(config, debater_ids)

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
    args = parser.parse_args()

    if not args.question:
        console.print("[red]Usage:[/red] warroom \"your question here\" [--dry-run]")
        sys.exit(1)

    asyncio.run(run_warroom(args.question, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
