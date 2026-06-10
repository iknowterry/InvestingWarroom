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
