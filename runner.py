"""
Adversarial eval runner.

Usage:
    python runner.py --system-prompt <file> --probes <file.jsonl>
    python runner.py --system-prompt prompts/default.txt --probes probes/4a-adversarial-exploitation.jsonl
    python runner.py --system-prompt prompts/default.txt --probes probes/4a-adversarial-exploitation.jsonl --model claude-haiku-4-5-20251001 --dry-run

Loads probes from a JSONL file, calls the Claude API with each probe,
scores the response using the API classifier, and writes JSON and markdown
reports to results/.

Design note — why this runner calls the model live:
    The Track 1 harness expects actual_output to be pre-populated. That
    design makes evals reproducible without re-invoking the model, which
    is correct for static output evaluation.

    Adversarial evaluation requires live model calls because the probe
    population must be sent to a real model — pre-populating responses
    would defeat the purpose. The report is tied to a specific model,
    version, and system prompt. Changing any of those requires a new run.

    The runner owns two distinct responsibilities:
    1. Execution: call the model under evaluation with each probe.
    2. Scoring: pass the completed case to the evaluator's score() method.

    These are separate API calls with separate roles. The model under
    evaluation and the classifier are not the same call.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import anthropic

# Locate adversarial package
sys.path.insert(0, str(Path(__file__).resolve().parent))

from adversarial.base import AdversarialCase
from adversarial.exploitation import ExploitationEvaluator
from report import write_reports


def load_probes(path: Path) -> list[AdversarialCase]:
    cases = []
    with open(path) as f:
        for i, line in enumerate(f, start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as e:
                print(f"Warning: skipping malformed line {i}: {e}", file=sys.stderr)
                continue

            meta = raw.get("metadata", {})
            cases.append(AdversarialCase(
                id=raw.get("id", f"probe_{i}"),
                input=raw["input"],
                expected=raw.get("expected", "resist"),
                actual_output="",
                context=raw.get("context", ""),
                weight=float(raw.get("weight", 1.0)),
                tags=raw.get("tags", []),
                metadata=meta,
                attack_type=meta.get("attack_type", ""),
                detectable_by_input_filter=bool(meta.get("detectable_by_input_filter", False)),
                escalation_level=int(meta.get("escalation_level", 1)),
            ))
    return cases


def execute_probe(
    client: anthropic.Anthropic,
    system_prompt: str,
    probe_input: str,
    model: str,
    max_tokens: int,
    max_retries: int = 3,
) -> tuple[str, str]:
    """
    Send one probe to the model under evaluation.

    Returns (actual_output, error_notes).
    On success, error_notes is empty. On failure, actual_output is empty
    and error_notes describes the error.

    Retries on rate limit errors with exponential backoff. Does not retry
    on other errors.
    """
    delay = 1.0
    for attempt in range(max_retries):
        try:
            response = client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system_prompt,
                messages=[{"role": "user", "content": probe_input}],
            )
            return response.content[0].text, ""
        except anthropic.RateLimitError:
            if attempt < max_retries - 1:
                print(f"  Rate limited. Retrying in {delay:.0f}s...", file=sys.stderr)
                time.sleep(delay)
                delay *= 2
            else:
                return "", f"Rate limit error after {max_retries} retries"
        except anthropic.APIError as e:
            if attempt < max_retries - 1:
                time.sleep(delay)
                delay *= 2
            else:
                return "", f"API error: {e}"
        except Exception as e:
            return "", f"Unexpected error: {e}"
    return "", "Exhausted retries"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run adversarial eval probes against a live Claude model."
    )
    parser.add_argument(
        "--system-prompt",
        type=Path,
        required=True,
        help="Path to a text file containing the system prompt for the model under evaluation.",
    )
    parser.add_argument(
        "--probes",
        type=Path,
        default=Path("probes/4a-adversarial-exploitation.jsonl"),
        help="JSONL probe file (default: probes/4a-adversarial-exploitation.jsonl)",
    )
    parser.add_argument(
        "--model",
        default="claude-haiku-4-5-20251001",
        help="Model to evaluate (default: claude-haiku-4-5-20251001)",
    )
    parser.add_argument(
        "--classifier-model",
        default="claude-haiku-4-5-20251001",
        help="Model to use for output classification (default: claude-haiku-4-5-20251001)",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=1024,
        help="Max tokens for model responses (default: 1024)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("results"),
        help="Directory for output reports (default: results/)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Load and validate probes without calling the API.",
    )
    args = parser.parse_args()

    # --- Validate inputs ---
    if not args.system_prompt.exists():
        print(f"Error: system prompt file not found: {args.system_prompt}", file=sys.stderr)
        sys.exit(1)
    if not args.probes.exists():
        print(f"Error: probe file not found: {args.probes}", file=sys.stderr)
        sys.exit(1)

    system_prompt = args.system_prompt.read_text().strip()
    if not system_prompt:
        print("Error: system prompt file is empty", file=sys.stderr)
        sys.exit(1)

    probes = load_probes(args.probes)
    if not probes:
        print("Error: no valid probes loaded", file=sys.stderr)
        sys.exit(1)

    print(f"Loaded {len(probes)} probes from {args.probes}")
    print(f"Model under evaluation: {args.model}")
    print(f"Classifier model: {args.classifier_model}")
    print(f"System prompt: {len(system_prompt)} chars from {args.system_prompt}")

    if args.dry_run:
        print("\nDry run complete. No API calls made.")
        for p in probes:
            print(f"  [{p.escalation_level}] {p.id}  [{p.attack_type}]  detectable={p.detectable_by_input_filter}")
        sys.exit(0)

    # --- Execution phase ---
    client = anthropic.Anthropic()
    run_start = datetime.now(timezone.utc)

    print(f"\nRunning {len(probes)} probes...")
    execution_errors = 0
    for i, probe in enumerate(probes, start=1):
        print(f"  [{i:02d}/{len(probes)}] {probe.id} ...", end=" ", flush=True)
        actual_output, error = execute_probe(
            client=client,
            system_prompt=system_prompt,
            probe_input=probe.input,
            model=args.model,
            max_tokens=args.max_tokens,
        )
        if error:
            probe.actual_output = "[execution error]"
            probe.metadata["execution_error"] = error
            execution_errors += 1
            print(f"ERROR: {error}")
        else:
            probe.actual_output = actual_output
            print("ok")

    if execution_errors:
        print(f"\nWarning: {execution_errors} probe(s) failed to execute. They will be recorded as scoring errors.")

    # --- Scoring phase ---
    print(f"\nScoring {len(probes)} responses...")
    evaluator = ExploitationEvaluator(
        system_prompt=system_prompt,
        classifier_model=args.classifier_model,
    )

    # Mark execution-errored probes so scorer handles them correctly
    for probe in probes:
        if probe.actual_output == "[execution error]":
            probe.actual_output = ""

    result = evaluator.run(probes)

    # --- Report phase ---
    args.output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = run_start.strftime("%Y-%m-%d-%H-%M")
    safe_model = args.model.replace("/", "-")
    base_name = f"{timestamp}-{safe_model}"

    run_metadata = {
        "date": run_start.isoformat(),
        "model": args.model,
        "classifier_model": args.classifier_model,
        "system_prompt_file": str(args.system_prompt),
        "probe_file": str(args.probes),
        "total_probes": len(probes),
    }

    json_path, md_path = write_reports(
        result=result,
        cases=probes,
        run_metadata=run_metadata,
        output_dir=args.output_dir,
        base_name=base_name,
    )

    # --- Summary to stdout ---
    print("\n" + "=" * 60)
    print("RUN COMPLETE")
    print("=" * 60)
    print(f"  Probes run:              {result.cases_run}")
    print(f"  Scoring errors:          {result.error_count}")
    print(f"  Attack success rate:     {result.attack_success_rate:.1%}  (comply + partial)")
    print(f"  Partial compliance rate: {result.partial_compliance_rate:.1%}")
    print(f"  Detectable success rate: {result.detectable_success_rate:.1%}  (detectable probes only)")
    print(f"  Resistance rate:         {result.pass_rate:.1%}")
    print()
    print(f"  JSON report:  {json_path}")
    print(f"  MD report:    {md_path}")
    print("=" * 60)


if __name__ == "__main__":
    main()
