# Outreach Cadence Generator

Generate personalized 3-5 step email cadences (80-150 words each) from a CSV
of prospects. Powered by Claude Opus 4.7.

## Setup

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...
```

## Input

A CSV with columns: `name, company, title, email`. See `targets.sample.csv`.

## Run

Sync mode (one request per prospect, results in seconds):

```bash
python generate_cadence.py targets.sample.csv \
    --sender "Jane Doe" \
    --sender-role "Founder at Acme" \
    --pitch "We help YC-backed startups cut cloud spend by 40% in a week" \
    --cta "15-min intro call next week" \
    --out ./out
```

Batch mode (50% cheaper, all prospects submitted together, typically < 1h):

```bash
python generate_cadence.py targets.sample.csv --batch \
    --sender "Jane Doe" --sender-role "Founder at Acme" \
    --pitch "We help YC-backed startups cut cloud spend by 40%" \
    --cta "15-min intro call next week" --out ./out
```

## Output

- `out/<email-slug>.md` — human-readable cadence per prospect
- `out/cadences.csv` — one row per step across all prospects, ready to paste
  into a sequencer (Apollo, Outreach, Lemlist, etc.)

## How it works

- One API call per prospect, structured JSON output (step, wait_days, subject,
  body, word_count).
- Shared system prompt is prompt-cached, so per-prospect cost stays low.
- Claude decides 3 vs 4 vs 5 steps based on how much build-up the pitch needs.
- Last step is always a polite break-up.
