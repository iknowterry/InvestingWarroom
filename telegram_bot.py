#!/usr/bin/env python3
"""
Investing Warroom — Telegram Presentation Layer

Architecture:
  - 1 orchestrator bot: receives /debate, drives the session, posts status
  - N mouthpiece bots: one per debater + one judge, each posts as themselves
  - Human injection: after Round 1, collects human messages for N seconds
    and injects them into Round 2 prompts

.env keys needed:
  TELEGRAM_ORCHESTRATOR_TOKEN=...
  TELEGRAM_BOT_TOKEN_0=...   # debater 0
  TELEGRAM_BOT_TOKEN_1=...   # debater 1
  TELEGRAM_BOT_TOKEN_2=...   # debater 2
  TELEGRAM_BOT_TOKEN_3=...   # debater 3
  TELEGRAM_BOT_TOKEN_JUDGE=...
  TELEGRAM_GROUP_ID=-100xxxxxxxxxx
"""

import asyncio
import os
import time
from datetime import datetime
from pathlib import Path

import httpx
from dotenv import load_dotenv

from warroom import (
    BASE_DIR,
    REPORTS_DIR,
    build_report,
    call_model,
    check_cost_budget,
    get_judge,
    load_config,
    load_portfolio_context,
    load_prompt,
    run_round1,
    run_round2,
    run_round3,
    slugify,
)

load_dotenv()

INJECTION_WINDOW_SECONDS = int(os.getenv("INJECTION_WINDOW_SECONDS", "90"))
TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"

# ---------------------------------------------------------------------------
# Telegram helpers
# ---------------------------------------------------------------------------


async def tg(client: httpx.AsyncClient, token: str, method: str, **kwargs) -> dict:
    url = TELEGRAM_API.format(token=token, method=method)
    resp = await client.post(url, json=kwargs, timeout=30)
    resp.raise_for_status()
    return resp.json()


def split_message(text: str, limit: int = 4000) -> list[str]:
    """Split on paragraph boundaries to preserve formatting; hard-split as last resort."""
    if len(text) <= limit:
        return [text]
    chunks = []
    current = ""
    for para in text.split("\n\n"):
        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            while len(para) > limit:
                chunks.append(para[:limit])
                para = para[limit:]
            current = para
    if current:
        chunks.append(current)
    return chunks


async def send(client: httpx.AsyncClient, token: str, chat_id: str, text: str, **kwargs) -> dict:
    """Send a message, splitting if over Telegram's 4096-char limit.

    Falls back to plain text if Telegram rejects the Markdown (models can emit
    unbalanced */_ which makes parse_mode=Markdown fail with a 400).
    """
    last = {}
    for chunk in split_message(text):
        try:
            last = await tg(client, token, "sendMessage", chat_id=chat_id, text=chunk,
                            parse_mode="Markdown", **kwargs)
        except httpx.HTTPStatusError:
            last = await tg(client, token, "sendMessage", chat_id=chat_id, text=chunk,
                            **kwargs)
        await asyncio.sleep(0.3)  # avoid hitting rate limits
    return last


async def get_updates(client: httpx.AsyncClient, token: str, offset: int = 0) -> list[dict]:
    data = await tg(client, token, "getUpdates", offset=offset, timeout=1, limit=100)
    return data.get("result", [])


# ---------------------------------------------------------------------------
# Bot token registry
# ---------------------------------------------------------------------------

def load_bot_tokens(config: dict) -> dict:
    """
    Returns {model_id: token} for debaters and judge.
    Falls back gracefully if tokens are missing — those bots will be skipped
    and the orchestrator will post on their behalf.
    """
    debaters = config["models"]["debaters"]
    tokens = {}
    for i, d in enumerate(debaters):
        key = f"TELEGRAM_BOT_TOKEN_{i}"
        token = os.getenv(key)
        if token:
            tokens[d["id"]] = token
    judge_token = os.getenv("TELEGRAM_BOT_TOKEN_JUDGE")
    if judge_token:
        tokens["__judge__"] = judge_token
    return tokens


def get_token_for(model_id: str, bot_tokens: dict, orchestrator_token: str) -> str:
    """Return the dedicated bot token for a model, or fall back to orchestrator."""
    return bot_tokens.get(model_id, orchestrator_token)


# ---------------------------------------------------------------------------
# Human injection collector
# ---------------------------------------------------------------------------

async def collect_human_injections(
    client: httpx.AsyncClient,
    orchestrator_token: str,
    group_id: str,
    window_seconds: int,
    last_update_id: int,
) -> tuple[list[str], int]:
    """
    Poll for new human messages in the group for `window_seconds`.
    Returns (list_of_human_texts, new_last_update_id).
    Bot messages are ignored (from_is_bot check).
    """
    deadline = time.time() + window_seconds
    injections = []
    offset = last_update_id + 1

    while time.time() < deadline:
        remaining = deadline - time.time()
        await asyncio.sleep(min(3, remaining))
        try:
            updates = await get_updates(client, orchestrator_token, offset=offset)
        except Exception:
            continue

        for update in updates:
            offset = update["update_id"] + 1
            msg = update.get("message", {})
            if not msg:
                continue
            if str(msg.get("chat", {}).get("id", "")) != str(group_id):
                continue
            sender = msg.get("from", {})
            if sender.get("is_bot"):
                continue
            text = msg.get("text", "").strip()
            if text and not text.startswith("/"):
                injections.append(text)

    return injections, offset - 1


def inject_into_rebuttal_prompts(
    round1_results: list[dict],
    injections: list[str],
) -> list[dict]:
    """Append human injection block to each debater's round1 content so it flows into round2."""
    if not injections:
        return round1_results

    injection_block = (
        "\n\n---\n**Human committee member raised these points after Round 1 "
        "(consider in your rebuttal):**\n"
        + "\n".join(f"- {inj}" for inj in injections)
    )

    updated = []
    for r in round1_results:
        if r.get("content"):
            updated.append({**r, "content": r["content"] + injection_block})
        else:
            updated.append(r)
    return updated


# ---------------------------------------------------------------------------
# Telegram session runner
# ---------------------------------------------------------------------------

async def run_telegram_session(
    question: str,
    group_id: str,
    orchestrator_token: str,
    dry_run: bool = False,
    last_update_id: int = 0,
):
    config = load_config()
    debaters = config["models"]["debaters"]
    debater_ids = [d["id"] for d in debaters]
    bot_tokens = load_bot_tokens(config)
    judge = get_judge(config, debater_ids)

    portfolio_context = load_portfolio_context()
    if portfolio_context is None:
        portfolio_context = "No portfolio context provided. Give general investment analysis."

    start_time = time.time()
    total_cost = 0.0

    async with httpx.AsyncClient() as client:

        # ---- Announce session ----
        debater_names = ", ".join(d["name"] for d in debaters)
        await send(client, orchestrator_token, group_id,
            f"⚔️ *Investing Warroom*\n\n"
            f"*Question:* {question}\n"
            f"*Debaters:* {debater_names}\n"
            f"*Judge:* {judge['name']}\n"
            + ("[DRY RUN]" if dry_run else "")
        )

        # ---- Round 1 ----
        await send(client, orchestrator_token, group_id,
            "📊 *Round 1 — Blind Analysis*\nEach analyst answers independently...")

        round1_results = await run_round1(question, portfolio_context, debaters, config, dry_run)
        r1_cost = sum(r["cost"] for r in round1_results)
        total_cost += r1_cost

        for i, result in enumerate(round1_results, start=1):
            token = get_token_for(result["model"]["id"], bot_tokens, orchestrator_token)
            name = result["model"]["name"]
            if result.get("content"):
                header = f"*Analyst {i} — {name}* (Round 1)\n\n"
                await send(client, token, group_id, header + result["content"])
            else:
                await send(client, orchestrator_token, group_id,
                    f"⚠️ *{name}* did not respond in Round 1.")

        # ---- Human injection window ----
        await send(client, orchestrator_token, group_id,
            f"💬 *Human injection window: {INJECTION_WINDOW_SECONDS}s*\n"
            f"Reply now to add your perspective before Round 2.\n"
            f"_(Anything you write in the next {INJECTION_WINDOW_SECONDS}s will be included.)_"
        )

        injections, last_update_id = await collect_human_injections(
            client, orchestrator_token, group_id,
            INJECTION_WINDOW_SECONDS, last_update_id
        )

        if injections:
            summary = "\n".join(f"• {inj}" for inj in injections)
            await send(client, orchestrator_token, group_id,
                f"✅ *Injecting {len(injections)} human comment(s) into Round 2:*\n{summary}")
        else:
            await send(client, orchestrator_token, group_id,
                "➡️ No human input — proceeding to Round 2.")

        round1_with_injection = inject_into_rebuttal_prompts(round1_results, injections)

        if not check_cost_budget(total_cost, config):
            await send(client, orchestrator_token, group_id,
                f"🛑 Cost limit ${config['budget']['max_cost_per_session_usd']} exceeded. Stopping.")
            return

        # ---- Round 2 ----
        await send(client, orchestrator_token, group_id,
            "🔥 *Round 2 — Rebuttal*\nAnalysts now see each other's views...")

        round2_results = await run_round2(round1_with_injection, config, dry_run)
        r2_cost = sum(r.get("round2_cost", 0.0) for r in round2_results)
        total_cost += r2_cost

        for i, result in enumerate(round2_results, start=1):
            token = get_token_for(result["model"]["id"], bot_tokens, orchestrator_token)
            name = result["model"]["name"]
            if result.get("round2"):
                header = f"*Analyst {i} — {name}* (Round 2)\n\n"
                await send(client, token, group_id, header + result["round2"])
            else:
                await send(client, orchestrator_token, group_id,
                    f"⚠️ *{name}* did not respond in Round 2.")

        if not check_cost_budget(total_cost, config):
            await send(client, orchestrator_token, group_id,
                "🛑 Cost limit exceeded. Stopping before judge round.")
            return

        # ---- Round 3 — Judge ----
        await send(client, orchestrator_token, group_id,
            f"⚖️ *Round 3 — Judge*\n{judge['name']} is synthesizing the debate...")

        verdict, judge_cost = await run_round3(question, round2_results, judge, config, dry_run)
        total_cost += judge_cost

        judge_token = get_token_for("__judge__", bot_tokens, orchestrator_token)
        await send(client, judge_token, group_id,
            f"*Judge: {judge['name']}*\n\n" + verdict)

        # ---- Save report ----
        duration = time.time() - start_time
        report_md = build_report(
            question, round1_results, round2_results, verdict,
            judge, total_cost, duration, dry_run
        )
        date_prefix = datetime.now().strftime("%Y-%m-%d")
        slug = slugify(question)
        report_path = REPORTS_DIR / f"{date_prefix}-{slug}.md"
        report_path.write_text(report_md)

        # ---- Session summary ----
        await send(client, orchestrator_token, group_id,
            f"✅ *Session complete*\n"
            f"Duration: {duration:.0f}s | Cost: ${total_cost:.4f} USD\n"
            f"Report: `{report_path.name}`"
        )


# ---------------------------------------------------------------------------
# Orchestrator bot listener
# ---------------------------------------------------------------------------

async def listen(dry_run: bool = False):
    orchestrator_token = os.getenv("TELEGRAM_ORCHESTRATOR_TOKEN")
    group_id = os.getenv("TELEGRAM_GROUP_ID")

    if not orchestrator_token or not group_id:
        print("Error: TELEGRAM_ORCHESTRATOR_TOKEN and TELEGRAM_GROUP_ID must be set in .env")
        return

    print(f"Warroom Telegram bot listening... (dry_run={dry_run})")
    offset = 0
    active_session = False

    async with httpx.AsyncClient() as client:
        while True:
            try:
                updates = await get_updates(client, orchestrator_token, offset=offset)
            except Exception as e:
                print(f"Polling error: {e}")
                await asyncio.sleep(5)
                continue

            for update in updates:
                offset = update["update_id"] + 1
                msg = update.get("message", {})
                if not msg:
                    continue
                if str(msg.get("chat", {}).get("id", "")) != str(group_id):
                    continue

                text = msg.get("text", "").strip()
                if not text.startswith("/debate"):
                    continue

                question = text[len("/debate"):].strip()
                if not question:
                    async with httpx.AsyncClient() as c:
                        await send(c, orchestrator_token, group_id,
                            "Usage: `/debate your question here`")
                    continue

                if active_session:
                    async with httpx.AsyncClient() as c:
                        await send(c, orchestrator_token, group_id,
                            "⚠️ A session is already running. Please wait.")
                    continue

                active_session = True
                try:
                    await run_telegram_session(
                        question, group_id, orchestrator_token,
                        dry_run=dry_run, last_update_id=offset - 1
                    )
                except Exception as e:
                    async with httpx.AsyncClient() as c:
                        await send(c, orchestrator_token, group_id,
                            f"❌ Session failed: {e}")
                    print(f"Session error: {e}")
                finally:
                    active_session = False

            await asyncio.sleep(1)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Investing Warroom — Telegram Bot")
    parser.add_argument("--dry-run", action="store_true",
                        help="Mock API responses for testing")
    args = parser.parse_args()
    asyncio.run(listen(dry_run=args.dry_run))


if __name__ == "__main__":
    main()
