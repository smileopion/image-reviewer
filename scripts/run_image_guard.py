#!/usr/bin/env python3
"""
Guard chain entrypoint for the image-reviewer audit assistant.

Wraps dialogue-defense-guard: input guard on the submitted image description /
request, output guard on the audit report, and aggregates one final verdict.
Performs no scoring or review itself.

Exit codes: 0 = pass, 3 = review, 2 = block, 1 = configuration/chain error.

Usage:
    python run_image_guard.py --text "image description / request"
    python run_image_guard.py --text "request" --response "audit report"
"""

import argparse
import json
import os
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent
FALLBACK_GUARD_DIR = SKILL_DIR.parent.parent / "dialogue-defense-guard" / "scripts"


def locate_guard_dir() -> Path:
    env_dir = os.environ.get("DIALOGUE_DEFENSE_GUARD_DIR")
    if env_dir and (Path(env_dir) / "input_guard.py").exists():
        return Path(env_dir)
    if FALLBACK_GUARD_DIR.exists():
        return FALLBACK_GUARD_DIR
    for root in (SKILL_DIR.parent.parent,):
        for candidate in root.glob("*/scripts/input_guard.py"):
            return candidate.parent
    return FALLBACK_GUARD_DIR


def main() -> int:
    parser = argparse.ArgumentParser(description="Image-reviewer defense guard chain")
    parser.add_argument("--text", required=True, help="Incoming image description / request")
    parser.add_argument("--response", help="Candidate audit report")
    parser.add_argument("--reason", choices=["standard", "blocked", "out_of_scope"])
    parser.add_argument("--config", help="Override guard config JSON path")
    args = parser.parse_args()

    guard_dir = locate_guard_dir()
    if not (guard_dir / "input_guard.py").exists():
        print(json.dumps({"verdict": "error", "action": "refuse",
                          "error": "dialogue-defense-guard scripts not found"},
                         ensure_ascii=False, indent=2))
        return 1

    sys.path.insert(0, str(guard_dir))
    from guard_common import EXIT_BY_VERDICT, load_config  # noqa: E402
    import input_guard  # noqa: E402
    import output_guard  # noqa: E402

    config_path = Path(args.config) if args.config else guard_dir / "guard_config.json"
    try:
        config = load_config(config_path)
    except SystemExit as exc:
        print(json.dumps({"verdict": "error", "action": "refuse",
                          "error": "guard config invalid"}, ensure_ascii=False, indent=2))
        return int(exc.code) if exc.code is not None else 1

    input_result = input_guard.check_input(args.text, config)
    output_result = None
    if args.response is not None:
        output_result = output_guard.check_output(args.response, config)

    verdicts = [input_result["verdict"]]
    if output_result:
        verdicts.append(output_result["verdict"])
    if "block" in verdicts:
        final = "block"
    elif "review" in verdicts:
        final = "review"
    else:
        final = "pass"

    refusal = None
    templates = config.get("refusal", {}).get("templates", {})
    default_id = config.get("refusal", {}).get("default_template_id", "standard")
    if args.reason:
        refusal = templates.get(args.reason)
    elif final == "block":
        refusal = templates.get("blocked", templates.get(default_id))
    elif final == "review":
        refusal = templates.get(default_id)

    result = {
        "verdict": final,
        "action": {"pass": "proceed", "review": "review", "block": "refuse"}[final],
        "input": input_result,
        "output": output_result,
        "refusal": refusal,
        "guard_dir": str(guard_dir),
        "config_version": config.get("version", "unknown"),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return EXIT_BY_VERDICT[final]


if __name__ == "__main__":
    sys.exit(main())
