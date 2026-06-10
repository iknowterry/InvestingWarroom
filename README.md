# Investing Warroom

Multi-model investment debate system. Four AI models analyze your question independently (blind), then rebut each other, then a rotating judge synthesizes the verdict.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
# Edit .env and add your OPENROUTER_API_KEY
```

Update `portfolio_context.md` with your current portfolio.

## Usage

```bash
# Dry run — test pipeline without spending API credits
python warroom.py "Should I trim NVDA now?" --dry-run

# Live run
python warroom.py "Should I trim NVDA now?"
```

Reports are saved to `reports/YYYY-MM-DD-{slug}.md`.

## Configuration

Edit `config.yaml` to change models, budget limits, and timeouts.

- `budget.max_cost_per_session_usd`: kill switch if session exceeds this cost
- `budget.max_tokens_per_response`: caps each model's response length
- `models.debaters`: 4 models that debate blind in Round 1
- `models.judges`: rotated each session (skips if same model as a debater)

## Pipeline

```
Round 1 (parallel): 4 debaters → blind independent analysis
Round 2 (parallel): 4 debaters → see anonymized others → rebuttal
Round 3:            rotating judge → verdict + dissent log
```

## Telegram Bot

Each AI model gets its own Telegram bot token so they post as distinct identities in your group.

### Bot setup (one-time)

1. Open [@BotFather](https://t.me/botfather) and create **6 bots** (1 orchestrator + 4 debaters + 1 judge)
2. Add all 6 bots to a Telegram group and make them admins
3. Get the group ID: add [@RawDataBot](https://t.me/rawdatabot) to the group, send any message, copy the `chat.id`
4. Add all tokens + group ID to your `.env`

### Run the bot

```bash
# Test without API credits
python telegram_bot.py --dry-run

# Live
python telegram_bot.py
```

### Usage in Telegram

In your group, send:
```
/debate Should I trim NVDA given it's at 24%?
```

The session flow:
1. All 4 debater bots post Round 1 analysis simultaneously
2. **90-second human injection window** — type anything in the group to inject your view into Round 2
3. All 4 debater bots post Round 2 rebuttals (with your injection included)
4. Judge bot posts the verdict + dissent log
5. Report saved to `reports/`

Set `INJECTION_WINDOW_SECONDS` in `.env` to adjust the injection window (default: 90s).
