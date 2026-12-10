# 🏛️ Council — Multi-Model Deliberation Engine
## Build Blueprint v1.1

> **Purpose of this document:** Complete, self-contained spec for building Council —
> a topic-agnostic generalization of the proven "Investing Warroom" system.
> Hand this to any developer or AI agent; no other context is required.
> A working reference implementation exists at `iknowterry/investingwarroom`
> (branch `claude/zen-cray-2rf5l1`) — reuse its pipeline code freely.

---

## 1. Concept

**Council** lets multiple AI models from different labs deliberate on ANY question
through a structured 3-round protocol, then delivers a verdict with an explicit
map of where the models disagreed.

### Why this beats asking one model

| Problem with single model | How Council solves it |
|---|---|
| **Single-model blind spot** — one prior, one training distribution; confidently wrong with no way to self-detect | 4 models from 4 labs; correlated failure is far less likely |
| **Sycophancy convergence** — models that see each other's answers (or the user's framing) drift toward agreement | Round 1 is blind by construction; no model sees anything but the question |
| **False confidence** — a single answer hides uncertainty | The Dissent Log makes surviving disagreement the first-class output |

### The protocol (unchanged from Warroom — it is proven)

```
                ┌─────────────────────────────────────┐
                │   INPUT: question + context files    │
                └──────────────────┬──────────────────┘
        ┌──────────────┬───────────┴──────┬──────────────┐
        ▼              ▼                  ▼              ▼
   Model A         Model B           Model C         Model D      ROUND 1 — BLIND
   (no model sees any other; parallel via asyncio.gather)         parallel
        └──────────────┴────────┬────────┴──────────────┘
                                ▼
              [answers pooled + anonymized as "Analyst 1-4",
               order shuffled per recipient]
                                ▼
              [OPTIONAL: human injection window — human
               comments appended to every Round 2 prompt]
        ┌──────────────┬────────┴─────────┬──────────────┐
        ▼              ▼                  ▼              ▼
   Model A         Model B           Model C         Model D      ROUND 2 — REBUTTAL
   (must attack ≥1 claim; must defend or concede own position)    parallel
        └──────────────┴────────┬────────┴──────────────┘
                                ▼
                         ┌────────────┐
                         │   JUDGE    │                           ROUND 3 — SYNTHESIS
                         │  (rotated, │
                         │  never a   │
                         │  debater)  │
                         └─────┬──────┘
                               ▼
                 Verdict + Confidence + DISSENT LOG
                 + preset-specific output sections
```

---

## 2. What generalizes vs. what changes from Warroom

**Keep identical (proven, do not redesign):**
- 3-round pipeline with parallel async calls per round
- Identity masking in Round 2 (anonymize + shuffle; never leak model names)
- Judge rotation (round-robin state file; judge must not be a session debater)
- Cost tracking per call + budget kill switch per session
- Graceful degradation: a failed model is dropped with a note, session continues
- Human injection window (from the Telegram layer)
- Markdown report output

**Change (Warroom hardcodes these for investing):**
1. Domain profile (investor rules, risk tolerance) is baked inside the Round 1 prompt template → **extract to per-preset context files**
2. Output schema (Position/Risk/Confidence; Action Items DO NOW/THIS WEEK/WATCH) → **configurable per preset**
3. Single `portfolio_context.md` → **preset-scoped context directory**

---

## 3. Presets — the core new abstraction

A preset is a folder. The engine is preset-agnostic; all domain knowledge lives here.

```
council/
├── council.py                  # engine (port of warroom.py, ~500 lines)
├── telegram_bot.py             # optional presentation layer (port from Warroom)
├── config.yaml                 # global: models, budget, rotation
├── .council_rotation           # judge rotation state
├── .env                        # OPENROUTER_API_KEY (+ Telegram tokens if used)
├── reports/                    # output: YYYY-MM-DD-{preset}-{slug}.md
└── presets/
    ├── general/                # fallback when no preset given
    │   ├── preset.yaml
    │   ├── round1.txt
    │   ├── round2.txt
    │   ├── round3_judge.txt
    │   └── context.md          # optional standing context
    ├── investing/              # = current Warroom, ported as a preset
    ├── architecture-review/
    ├── writing-critique/
    └── research/
```

### preset.yaml

```yaml
name: architecture-review
description: Review a technical design or architecture decision
temperature:
  debate: 0.7
  judge: 0.3
# Optional per-preset model override; omit to use global config.yaml lineup
models: null
# Context files injected into {context} in prompts (relative to preset dir)
context_files:
  - context.md
# Judge output sections — used to validate the report has required sections
judge_sections:
  - Verdict
  - Confidence
  - Dissent Log
  - Risks & Mitigations
  - What Would Change This Verdict
```

### CLI

```bash
council "your question"                          # uses presets/general
council --preset investing "Should I trim NVDA?"
council --preset research "Is fusion energy investable before 2035?" --dry-run
council --list-presets
```

---

## 4. Prompt templates

Placeholders the engine substitutes: `{context}`, `{question}`, `{own_answer}`,
`{analyst_1}`, `{analyst_2}`, `{analyst_3}`, `{all_rounds}`, `{human_injections}`.

### presets/general/round1.txt

```
You are an independent expert on a private advisory council.
You will NOT see other members' opinions. Give YOUR independent view.

<context>
{context}
</context>

<question>
{question}
</question>

Respond in EXACTLY this format:
## Position
(1-2 sentences: your clear stance)
## Reasoning
(3-5 bullet points max, each specific to THIS question — no generic filler)
## Biggest Weakness In My Own View
(1 honest weakness of your position)
## Confidence
(0-100% + one line why)

Hard rules: Be specific. No hedging like "it depends" without saying on WHAT.
```

### presets/general/round2.txt

```
You previously gave this analysis:
<your_round1>{own_answer}</your_round1>

Three other independent experts answered the same question:
<analyst_1>{analyst_1}</analyst_1>
<analyst_2>{analyst_2}</analyst_2>
<analyst_3>{analyst_3}</analyst_3>
{human_injections}

Your job now — in this exact format:
## Attack
Find the WEAKEST claim among the other analysts. Quote it, then explain why it
is wrong or insufficiently supported. You MUST attack at least one specific
claim. "I agree with everyone" is a failed response.
## Defend or Concede
Identify the strongest attack that could be made against YOUR position.
Either defend it with new reasoning, or concede and update your position.
## Updated Position
(Final stance + confidence 0-100%. Changing your mind with good reason is a
sign of quality, not weakness.)
```

`{human_injections}` renders as an empty string when there are none, or:

```
A human council member raised these points after Round 1 (address them):
<human_input>
- ...
- ...
</human_input>
```

> Note: inject human comments as a separate placeholder in the Round 2 template
> (as above), NOT appended to each debater's Round 1 answer. Warroom appended to
> `own_answer`, which pollutes what the model believes it previously said.

### presets/general/round3_judge.txt

```
You are the presiding judge of an advisory council. Four experts debated in
two rounds. Synthesize — do NOT add your own new analysis.

<all_rounds>{all_rounds}</all_rounds>

Produce EXACTLY this report:

# Verdict
(The council's answer in 2-3 sentences. If experts split, state the majority
view AND the minority view explicitly.)

# Confidence
(0-100% — derived from agreement level + quality of surviving arguments)

# Dissent Log  ⚠️ MOST IMPORTANT SECTION
(Every point where experts genuinely disagreed after Round 2. For each: the
two sides, who held them (Analyst N), and what evidence would resolve it.
If there was NO real disagreement, state that explicitly — unanimous
agreement among AI models is itself a warning sign worth noting.)

# Recommended Next Steps
(Concrete, each tagged: DO NOW / SOON / WATCH)

# What Would Change This Verdict
(2-3 specific triggers/invalidations)
```

---

## 5. Global config.yaml

```yaml
# Lineup from the live OpenRouter catalog on 2026-12-10, chosen with
# `--refresh-models` and reviewed by hand. RE-VERIFY at build time: the July
# lineup was fully superseded within five months.
# Not yet proven in a live session — the newer lines (neon, carbon, astra) have
# no track record for following the Round 1/2 response format. Run one real
# session and read every analyst's answer before trusting this lineup.
# HARD RULE: no model may appear in both lists. A judge that also debates gets
# skipped by the rotation, and if that leaves a single eligible judge, one model
# silently judges every session — the exact single-lab monopoly rotation exists
# to prevent. Assert this at startup and warn when fewer than 2 judges qualify.
models:
  debaters:                              # exactly 4; lab diversity is the point
    - id: anthropic/claude-sonnet-5.5    # $2 / $10 per 1M
      name: Claude Sonnet 5.5
    - id: openai/gpt-6.2-sol-pro         # $2 / $10
      name: GPT-6.2 Sol Pro
    - id: google/gemini-4-neon           # $3 / $15
      name: Gemini 4 Neon
    - id: deepseek/deepseek-v4-pro       # $0.555 / $1.543 — open-weight, different prior
      name: DeepSeek V4 Pro
  judges:                                # round-robin; none overlap the debaters
    - id: anthropic/claude-fable-5.2     # $8 / $40
      name: Claude Fable 5.2
    - id: openai/gpt-6.2-astra-pro       # $8 / $40
      name: GPT-6.2 Astra Pro
    - id: google/gemini-4-carbon         # $4 / $20
      name: Gemini 4 Carbon

rotation_state: .council_rotation

budget:
  max_cost_per_session_usd: 1.00  # hard kill switch, checked between rounds
  max_tokens_per_response: 1500

timeouts:
  request_timeout_seconds: 60
  max_retries: 2                  # per model; exponential backoff 1s, 2s
```

Model tier guidance: debaters = mid-tier (independence matters more than raw
capability, and this tier runs 8 calls per session), judge = large-tier
(synthesis quality caps the output). The lineup above costs roughly
**$0.32 per session with the most expensive judge**, so a $1.00 cap only trips
on a genuine runaway.
For high-stakes sessions, allow `--tier flagship` to swap all debaters to
flagship models (~$1-2/session).

### Model freshness (ship this — a lineup goes stale in months, not years)

`GET https://openrouter.ai/api/v1/models` is public, needs no key, and returns
every model with `id`, `created`, `context_length`, `architecture.modality` and
`pricing` (per-token strings; `-1` means variable). Split the work by how safe
it is to automate:

**Verify + reprice — mechanical, safe to run unattended.** Does each configured
ID still exist? Has its price moved? Write live prices to a `pricing.json` that
the cost estimator prefers over the table in code, so a refresh fixes cost
accounting without a code change. Store the last-checked timestamp in a state
file and run this automatically once it exceeds `max_age_days` (90 is sensible).
A corrupt or missing state file must read as stale, and an unreachable catalog
must warn and let the session proceed — never block a run on the network.

**Propose a lineup — a judgement call, so never write without consent.** Pick
the newest qualifying model per lab, print a diff with prices and the estimated
worst-case session cost against the cap, and require confirmation.

"Qualifying" needs more filtering than it looks. Warroom's first live proposal
(December 2026) picked `:batch` variants as debaters and an image generator as a
debater. Every filter below exists because of a model that was in the live
catalog:

- **Output modality must be exactly `text`.** Matching any modality that contains
  `->text` let through `text+image->text+image`, which is Google's image model.
- **Skip `:` variants** such as `:batch`, `:tee` and `:free`. These are delivery
  modes of a model that is already listed, often at half price. That is how they
  slipped under the debater price cap.
- **Skip dated snapshots** ending in `-MMDD`. Prefer the moving alias.
- **Debater price floor as well as a cap.** With only a cap, "newest under $20"
  chose the lab's small model (Haiku), because it shipped after the mid-tier one.
  A $1/1M-output floor fixes this, and the open-weight lab's pro model still clears it.
- **Exclude specialised lines by name pattern**: cyber, omni, vision, tts,
  embed, guard, search, nano-banana, `-exp`. Keep the list in config.
- Context under ~32k and unpriced (`-1`) models are out, as before.
- Break ties between same-day releases deterministically (shortest id first).

Turn each of these into a regression test built from a mocked catalog. Refuse outright to write fewer than 2 debaters or 2 judges, and
warn when a lab has no candidate. State plainly in the prompt why a human must
look: recency is a proxy, and a model that ignores the response format, is a
preview about to be pulled, or reasons in a debate-unfriendly way produces a
report that still looks completely normal. That invisibility is the same failure
class as the judge-overlap and analyst-label bugs — assume any lineup change can
degrade quality silently and make a person sign off.

If the tool rewrites the config file, remember that a YAML dump discards every
comment. Re-attach the load-bearing ones (above all the no-overlap rule) in the
written output, or the next reader loses the reason the rule exists.

---

## 6. Engine requirements (port from warroom.py)

The reference implementation covers all of these; port, don't rewrite:

1. **API layer:** OpenRouter only (`https://openrouter.ai/api/v1/chat/completions`,
   OpenAI-compatible). One `call_model()` with retry + exponential backoff.
   Retry must cover the whole `httpx.RequestError` family (connect/read errors,
   not just timeouts) AND malformed bodies — OpenRouter reports upstream
   failures as **HTTP 200 with an `error` key and no `choices`**, so validate
   the shape and treat a missing `choices` as retryable. `usage` from each
   response feeds the cost tracker (pricing table per model ID, conservative
   default for unknown IDs, and warn once when a default is used so budget
   drift stays visible).
2. **Parallelism:** Rounds 1 and 2 fire all 4 calls via `asyncio.gather(...,
   return_exceptions=True)`. Target: full session < 2 minutes.
3. **Failure tolerance:** a model that errors/times out after retries is marked
   failed; session continues with survivors; report notes who was absent.
   Abort only if < 2 debaters survive Round 1.
4. **Anonymization invariant:** Round 2 and Round 3 prompts must NEVER contain
   model names — only "Analyst N". Assign each model ONE anonymous label per
   session (shuffled once, so the label never mirrors config order) and reuse
   that same label in Round 2, the judge prompt and the report.
   **Do not re-shuffle per recipient.** If each debater sees a differently
   ordered numbering, "Analyst 2 is wrong" in a rebuttal points at a different
   model than the judge's Analyst 2, and the judge silently misattributes every
   attack — which corrupts the Dissent Log, the product's whole point. Build
   the other-analyst block dynamically into one `{other_analysts}` placeholder
   rather than fixed `{analyst_1..3}` slots. Also instruct debaters to name the
   analyst they are attacking; it makes the judge's attribution far more reliable.
5. **Judge rotation:** integer index in state file; advance round-robin; skip
   any judge whose model ID is a debater in this session. Write the state file
   ONLY after a successful session. **Warn when fewer than 2 judges are
   eligible** — Warroom shipped a config where 2 of 3 judges also debated, so
   one model judged every session and nobody noticed, because the feature
   degrades into looking like it works.
6. **Budget guard:** accumulate estimated cost after each round; if over
   `max_cost_per_session_usd`, stop and emit a partial report with what exists.
7. **Empty context:** if the preset's context files are missing/empty, warn and
   require explicit confirmation before running generic (never run silently).
8. **Report:** `reports/YYYY-MM-DD-{preset}-{slug}.md` containing: metadata
   (date, preset, question, judge, duration, cost), the full judge report,
   then all Round 1 and Round 2 responses with model names revealed.
9. **Dry-run mode:** `--dry-run` mocks all API responses so the full pipeline
   is testable at zero cost. Build this FIRST.
10. **Unanimity flag:** after the judge responds, check the Dissent Log section;
    if it reports no disagreement, print/post a visible warning ("⚠️ Unanimous —
    treat with suspicion; consider swapping model lineup").

## 7. Telegram layer (optional, port from telegram_bot.py)

- 1 orchestrator bot polls `getUpdates` for `/council [preset] question`.
  **Parse the command as `head.split("@")[0]`** — in a group containing several
  bots, Telegram clients send `/council@YourBotName ...`, and naive
  `text[len("/council"):]` prepends `@YourBotName` to the question. Council
  groups always have multiple bots, so this fires on the very first real use.
- N mouthpiece bot tokens (one per debater + judge) so each model posts as its
  own identity in the group; missing tokens fall back to the orchestrator bot.
- Human injection window between Rounds 1 and 2 (default 90s, env-configurable):
  non-bot, non-command messages in the group are collected and passed to the
  `{human_injections}` placeholder.
- Send with `parse_mode=Markdown`, fall back to plain text on HTTP 400
  (models emit unbalanced markdown). Split long messages on paragraph
  boundaries at 4000 chars. Sleep ~300ms between sends (rate limits).
- Session lock: one active session per group.

## 8. Build order

1. Scaffold + `presets/general` + config.yaml
2. Engine with `--dry-run` mocks → verify full pipeline at zero cost
3. Wire OpenRouter live; verify model IDs/pricing at openrouter.ai/models first
4. Port `investing` preset from Warroom (its prompts/config are in the repo)
5. Add 2-3 more presets (cheap: each is a folder of text files)
6. Telegram layer last

## 9. Acceptance tests

- [ ] `council --dry-run "test"` completes 3 rounds, writes report, costs $0
- [ ] Round 2/3 prompts contain no model names (grep the built prompts)
- [ ] Kill one model ID (typo it) → session completes with 3 debaters + note
- [ ] Judge never equals a session debater across ≥ 5 consecutive runs
- [ ] Budget set to $0.001 → session halts with partial report
- [ ] Same question, different presets → different output schemas
- [ ] Telegram: human message during window appears in Round 2 responses
- [ ] Unanimous session prints the suspicion warning

## 10. Known pitfalls (learned building Warroom)

- **Model IDs go stale.** Always verify against openrouter.ai/models at build
  time; a wrong ID fails at runtime, not startup. Consider a `--check-models`
  command that validates every configured ID against the OpenRouter models API.
- **Telegram Markdown 400s** on unbalanced `*`/`_` — the plain-text fallback is
  mandatory, not optional.
- **Pricing table drift** — unknown model IDs must fall back to a conservative
  default so the kill switch still works.
- **Don't pollute `own_answer`** with human injections (see §4 note).
- **Judge rotation state** should persist only on session success.
- **Analyst labels must be session-stable** (see §6.4) — the most damaging bug
  found in Warroom, because it fails silently and only degrades the Dissent Log.
- **Telegram `/cmd@BotName`** parsing (see §7).
- **Reasoning models eat the answer budget.** Current models spend hidden
  "thinking" tokens out of the same `max_tokens` as the answer. On the first live
  run with a flat 1,500 cap, two of four debaters returned `content: null` and a
  third returned 194 characters, cut off mid-sentence. The cut-off one still
  counted as "responded". Required:
  give thinking its own headroom on top of the answer budget; send OpenRouter's
  `reasoning` field per model (some honour `max_tokens`, gemini-4-neon only
  honoured `effort`); treat empty content as a non-retried failure; mark
  `finish_reason: length` answers as truncated in the text the judge sees; and
  check every answer for the headings its prompt demands.
- **Test the degraded path deliberately** — typo one model ID and confirm the
  session still completes with the survivors and names the absentee in the
  report. Failure tolerance that is never exercised tends not to work.

---

*Blueprint v1.1 — 2026-12-10 — distilled from the working Investing Warroom
implementation (iknowterry/investingwarroom, branch claude/zen-cray-2rf5l1).
v1.1: December 2026 model lineup; proposal filters learned from the first live
catalog run.*
