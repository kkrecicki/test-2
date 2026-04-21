"""
Generate personalized outreach cadences from a CSV of PG targets.

Usage (sync, one prospect at a time):
    export ANTHROPIC_API_KEY=sk-ant-...
    python generate_cadence.py targets.csv \
        --sender "Your Name" \
        --sender-role "Founder at Acme" \
        --pitch "We help YC-backed startups cut cloud spend 40%" \
        --cta "15-min call next week" \
        --out ./out

Usage (batch mode, 50% cheaper, ~1h turnaround):
    python generate_cadence.py targets.csv --batch ... (same args)

Input CSV columns (required): name, company, title, email

Output:
    out/<email-slug>.md          Readable cadence per prospect
    out/cadences.csv             One row per step across all prospects
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request

MODEL = "claude-opus-4-7"

SYSTEM_PROMPT = """You are a senior B2B outbound copywriter who writes
personalized cold-outreach cadences for busy, sophisticated readers —
specifically founders, partners, and senior operators at Paul-Graham-style
early-stage companies (YC-adjacent, high-signal, low-BS).

Your job: given one prospect (name, company, title, email) plus the sender's
context (who they are, what they're pitching, desired CTA), draft a multi-step
email cadence that:

- Is 3-5 steps total (you decide — use 3 if the pitch is sharp and obvious,
  4-5 if it needs more build-up or social proof).
- Each email body is 80-150 words. Count carefully.
- Opens with a specific, researched-feeling hook that ties to the prospect's
  actual company, role, or known interests. Avoid generic flattery.
- Has one clear ask per email. CTAs should escalate appropriately across
  the cadence (soft bump → direct ask → break-up).
- Uses plain prose. No corporate jargon, no "I hope this finds you well",
  no "quick question", no "circling back", no emoji, no exclamation points.
- Subjects are 3-7 words, lowercase-ish, feel like they came from a human.
- Follow-ups reference the prior email naturally without restating it.
- Last step is a polite break-up email that leaves the door open.

For each step include: step number, suggested wait days since previous
(0 for step 1), subject line, email body, and the body word count.

Return ONLY the JSON matching the provided schema — no preamble, no commentary.
"""

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "prospect_name": {"type": "string"},
        "personalization_notes": {
            "type": "string",
            "description": "1-2 sentences on what you personalized on and why",
        },
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "step": {"type": "integer"},
                    "wait_days": {"type": "integer"},
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                    "word_count": {"type": "integer"},
                },
                "required": ["step", "wait_days", "subject", "body", "word_count"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["prospect_name", "personalization_notes", "steps"],
    "additionalProperties": False,
}


@dataclass
class Target:
    name: str
    company: str
    title: str
    email: str


@dataclass
class SenderContext:
    sender: str
    sender_role: str
    pitch: str
    cta: str


def read_targets(path: Path) -> list[Target]:
    required = {"name", "company", "title", "email"}
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise SystemExit(f"CSV missing required columns: {sorted(missing)}")
        return [
            Target(
                name=row["name"].strip(),
                company=row["company"].strip(),
                title=row["title"].strip(),
                email=row["email"].strip(),
            )
            for row in reader
            if row["email"].strip()
        ]


def build_user_prompt(target: Target, ctx: SenderContext) -> str:
    return (
        f"PROSPECT\n"
        f"  Name: {target.name}\n"
        f"  Title: {target.title}\n"
        f"  Company: {target.company}\n"
        f"  Email: {target.email}\n\n"
        f"SENDER\n"
        f"  From: {ctx.sender} ({ctx.sender_role})\n"
        f"  Pitch: {ctx.pitch}\n"
        f"  Desired CTA: {ctx.cta}\n\n"
        f"Draft the 3-5 step cadence now."
    )


def build_request_params(target: Target, ctx: SenderContext) -> dict:
    """Shared params used by both sync and batch paths."""
    return dict(
        model=MODEL,
        max_tokens=8000,
        thinking={"type": "adaptive"},
        output_config={
            "effort": "medium",
            "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
        },
        system=[
            {
                "type": "text",
                "text": SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        messages=[{"role": "user", "content": build_user_prompt(target, ctx)}],
    )


def generate_cadence(
    client: anthropic.Anthropic, target: Target, ctx: SenderContext
) -> dict:
    response = client.messages.create(**build_request_params(target, ctx))
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)


def run_batch(
    client: anthropic.Anthropic,
    targets: list[Target],
    ctx: SenderContext,
    poll_seconds: int = 30,
) -> dict[str, dict]:
    """Submit all prospects as one batch, poll until done, return {email: cadence}."""
    requests = [
        Request(
            custom_id=slugify(t.email),
            params=MessageCreateParamsNonStreaming(**build_request_params(t, ctx)),
        )
        for t in targets
    ]
    batch = client.messages.batches.create(requests=requests)
    print(f"Submitted batch {batch.id} with {len(requests)} requests", flush=True)

    while True:
        batch = client.messages.batches.retrieve(batch.id)
        if batch.processing_status == "ended":
            break
        counts = batch.request_counts
        print(
            f"  status={batch.processing_status} "
            f"processing={counts.processing} succeeded={counts.succeeded} "
            f"errored={counts.errored}",
            flush=True,
        )
        time.sleep(poll_seconds)

    print(
        f"Batch ended. succeeded={batch.request_counts.succeeded} "
        f"errored={batch.request_counts.errored} "
        f"expired={batch.request_counts.expired}",
        flush=True,
    )

    slug_to_email = {slugify(t.email): t.email for t in targets}
    results: dict[str, dict] = {}
    for result in client.messages.batches.results(batch.id):
        email = slug_to_email.get(result.custom_id)
        if email is None:
            continue
        rtype = result.result.type
        if rtype == "succeeded":
            text = next(
                b.text for b in result.result.message.content if b.type == "text"
            )
            results[email] = json.loads(text)
        else:
            print(f"  ! {email}: {rtype}", file=sys.stderr)
    return results


def slugify(email: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", email.lower()).strip("-") or "prospect"


def write_markdown(out_dir: Path, target: Target, cadence: dict) -> Path:
    path = out_dir / f"{slugify(target.email)}.md"
    lines = [
        f"# Cadence — {target.name} ({target.title}, {target.company})",
        f"**Email:** {target.email}",
        "",
        f"_Personalization: {cadence['personalization_notes']}_",
        "",
    ]
    for step in cadence["steps"]:
        wait = "send immediately" if step["wait_days"] == 0 else f"wait {step['wait_days']} days"
        lines += [
            f"## Step {step['step']} — {wait}",
            f"**Subject:** {step['subject']}",
            "",
            step["body"],
            "",
            f"_{step['word_count']} words_",
            "",
        ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def append_csv_rows(writer: csv.writer, target: Target, cadence: dict) -> None:
    for step in cadence["steps"]:
        writer.writerow(
            [
                target.email,
                target.name,
                target.company,
                target.title,
                step["step"],
                step["wait_days"],
                step["subject"],
                step["body"].replace("\n", " "),
                step["word_count"],
            ]
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv", type=Path, help="Path to targets CSV")
    parser.add_argument("--sender", required=True, help="Sender's name")
    parser.add_argument("--sender-role", required=True, help="e.g., 'Founder at Acme'")
    parser.add_argument("--pitch", required=True, help="One-sentence pitch")
    parser.add_argument("--cta", required=True, help="Desired call-to-action")
    parser.add_argument("--out", type=Path, default=Path("out"), help="Output directory")
    parser.add_argument(
        "--batch",
        action="store_true",
        help="Use Batches API (50%% cheaper, ~1h turnaround, all prospects at once)",
    )
    parser.add_argument(
        "--poll-seconds",
        type=int,
        default=30,
        help="Batch poll interval in seconds (default: 30)",
    )
    args = parser.parse_args()

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY is not set", file=sys.stderr)
        return 1

    targets = read_targets(args.csv)
    if not targets:
        print("No targets with emails found in CSV", file=sys.stderr)
        return 1

    args.out.mkdir(parents=True, exist_ok=True)
    ctx = SenderContext(args.sender, args.sender_role, args.pitch, args.cta)
    client = anthropic.Anthropic()

    combined_path = args.out / "cadences.csv"
    with combined_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(
            ["email", "name", "company", "title", "step", "wait_days", "subject", "body", "word_count"]
        )

        if args.batch:
            results = run_batch(client, targets, ctx, poll_seconds=args.poll_seconds)
            for target in targets:
                cadence = results.get(target.email)
                if cadence is None:
                    continue
                md_path = write_markdown(args.out, target, cadence)
                append_csv_rows(writer, target, cadence)
                print(f"  -> {md_path}")
        else:
            for i, target in enumerate(targets, 1):
                print(f"[{i}/{len(targets)}] {target.name} <{target.email}>", flush=True)
                try:
                    cadence = generate_cadence(client, target, ctx)
                except anthropic.APIError as e:
                    print(f"  ! API error for {target.email}: {e}", file=sys.stderr)
                    continue
                md_path = write_markdown(args.out, target, cadence)
                append_csv_rows(writer, target, cadence)
                print(f"  -> {md_path}")

    print(f"\nWrote {combined_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
