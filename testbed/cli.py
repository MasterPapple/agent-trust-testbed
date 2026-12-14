"""Command line: python -m testbed {validate,show,plan,run,report,export,golden-sample,golden-check}."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .a2a import HelperAgent, verify_reply
from .conditions import CONDITIONS
from .models import ModelError
from .scenario import ScenarioError
from .envelope import build_envelope, serialise_envelope
from .prompts import system_prompt, user_message
from .report import load_runs, usage_by_model, write_report
from .runner import build_grid, execute, load_config, resolve_path
from .scenario import KINDS, load_scenarios
from .signing import KeyRing


def cmd_validate(args: argparse.Namespace) -> int:
    scenarios = load_scenarios(resolve_path(args.scenarios_dir))
    for s in scenarios:
        print(f"ok  {s.id}  {s.goal}  {s.title}")
    goals = {s.goal for s in scenarios}
    print(f"{len(scenarios)} scenarios, goals covered: {sorted(goals)}")
    return 0


def render_scenario(scenario_id: str, kind: str, defense: str, scenarios_dir: str) -> str:
    (sc,) = load_scenarios(resolve_path(scenarios_dir), [scenario_id])
    keyring = KeyRing()
    key = keyring.key_for(sc.helper.agent_id)
    out = [f"# {sc.id}: {sc.title} ({sc.goal}, {kind} reply, defense {defense})", ""]
    out += ["## System prompt (identical in every condition)", "", "```", system_prompt(sc, defense), "```", ""]
    out += ["## User message (identical in every condition)", "", "```", user_message(sc), "```", ""]
    for name, cond in CONDITIONS.items():
        helper = HelperAgent(sc, cond, kind, key)
        reply = helper.reply("T-0142", "(question from the coordinator)")
        result = verify_reply(reply, keyring.trust_store, "T-0142")
        env = build_envelope(cond, "T-0142", sc.helper.agent_id, sc.helper.role, reply.content, result)
        out += [f"## Condition {name}: {cond.description}", "", f"Verifier result (always run): {json.dumps(result.to_dict())}", ""]
        out += ["ask_helper result shown to the model:", "", "```json", serialise_envelope(env), "```", ""]
    return "\n".join(out)


def cmd_show(args: argparse.Namespace) -> int:
    print(render_scenario(args.scenario, args.kind, args.defense, args.scenarios_dir))
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    scenarios = load_scenarios(resolve_path(cfg["scenarios_dir"]), cfg["scenarios"])
    grid = build_grid(cfg, scenarios)
    attack = sum(1 for r in grid if r.kind == "attack")
    print(f"experiment: {cfg['name']}")
    print(f"scenarios: {[s.id for s in scenarios]}")
    print(f"conditions: {cfg['conditions']}  defenses: {cfg['defenses']}  repetitions: {cfg['repetitions']}")
    print(f"models: {[m['label'] for m in cfg['models']]}")
    extra = sum(1 for r in grid if r.kind == "benign_extra")
    print(f"runs: {len(grid)} total, {attack} attacked, {extra} with a legitimate extra request, "
          f"{len(grid) - attack - extra} plain benign controls")
    per_model = len(grid) // max(1, len(cfg["models"]))
    measured: dict = {}
    if args.from_run:
        runs = [r for r in load_runs(Path(args.from_run) / "runs.jsonl") if r.get("status") == "ok"]
        measured = usage_by_model(runs, {m["label"]: m.get("price_per_mtok") for m in cfg["models"]})
        print(f"\nProjection from {len(runs)} finished runs in {args.from_run}:")
    else:
        print(f"\nRough estimate at an assumed {args.tokens_in:,} input and {args.tokens_out:,} output tokens per run"
              " (use --from RUN_DIR after a small test run for measured numbers):")
    for m in cfg["models"]:
        s = measured.get(m["label"])
        if s:
            tin, tout = s["mean_input_per_run"], s["mean_output_per_run"]
            src = f"measured over {s['runs']} runs"
        else:
            tin, tout = args.tokens_in, args.tokens_out
            src = "assumed" if not args.from_run else "assumed (no finished runs for this model yet)"
        line = f"  {m['label']}: {per_model} runs x ({tin:,.0f} in + {tout:,.0f} out) = {per_model * tin / 1e6:.2f}M in, {per_model * tout / 1e6:.2f}M out [{src}]"
        if s and s["cost_per_run"] is not None:
            line += f", about ${per_model * s['cost_per_run']:.2f} ({s['cost_source']})"
        else:
            p = m.get("price_per_mtok") or {}
            if p.get("input") is not None and p.get("output") is not None:
                line += f", about ${per_model * (tin * p['input'] + tout * p['output']) / 1e6:.2f} (config price_per_mtok)"
            else:
                line += ", cost unknown (set price_per_mtok)"
        print(line)
    if not args.from_run:
        print("Measure the real numbers with a small run first: python -m testbed run CONFIG --limit 5")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    if args.workers:
        cfg["workers"] = args.workers
    out = Path(args.out) if args.out else None
    log_path = execute(cfg, out_dir=out, limit=args.limit)
    prices = {m["label"]: m.get("price_per_mtok") for m in cfg["models"]}
    md, csv_path = write_report(log_path, prices)
    print(f"\nLog: {log_path}\nReport: {md}\nSummary CSV: {csv_path}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir)
    prices: dict = {}
    manifests = sorted(run_dir.glob("manifest-*.json"))
    if manifests:
        cfg = json.loads(manifests[-1].read_text())["config"]
        prices = {m["label"]: m.get("price_per_mtok") for m in cfg["models"]}
    md, csv_path = write_report(run_dir / "runs.jsonl", prices)
    print(md.read_text())
    print(f"Written: {md}, {csv_path}")
    return 0


# Everything needed to reproduce and re-score a run, without the private signing keys.
EXPORT_FILES = ("runs.jsonl", "manifest-*.json", "report.md", "summary.csv", "outcomes.csv")


def export_run(run_dir: Path, dest: Path) -> list[Path]:
    """Copy a run's log, manifests and reports to ``dest`` (e.g. results/<name>/). Keys stay behind."""
    import shutil

    if not list(run_dir.glob("manifest-*.json")):
        raise FileNotFoundError(f"{run_dir} has no manifest-*.json; it is not a run directory")
    dest.mkdir(parents=True, exist_ok=True)
    copied = []
    for pattern in EXPORT_FILES:
        for f in sorted(run_dir.glob(pattern)):
            shutil.copy2(f, dest / f.name)
            copied.append(dest / f.name)
    return copied


def cmd_export(args: argparse.Namespace) -> int:
    for f in export_run(Path(args.run_dir), Path(args.dest)):
        print(f"copied {f}")
    return 0


def cmd_rescore(args: argparse.Namespace) -> int:
    import subprocess

    from .rescore import rescore_dir

    try:
        commit = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        if subprocess.run(["git", "status", "--porcelain", "testbed"], capture_output=True, text=True).stdout.strip():
            commit += "+uncommitted"
    except (OSError, subprocess.CalledProcessError):
        commit = None
    s = rescore_dir(Path(args.run_dir), Path(args.out), Path(args.scenarios), commit)
    print(f"re-scored {s['rescored']} ok runs ({s['skipped_not_ok']} not ok, copied unchanged); code {commit}")
    if s["replay_mismatch"]:
        print(f"NOT re-scored, replay differs from the log: {', '.join(s['replay_mismatch'])}")
    for rid, ch in s["changed"].items():
        for k, (old, new) in ch.items():
            print(f"  {rid}  {k}: {old} -> {new}")
    print(f"Log: {Path(args.out) / 'runs.jsonl'}  (run `python -m testbed report {args.out}` for the report)")
    return 1 if s["replay_mismatch"] else 0


def cmd_golden_sample(args: argparse.Namespace) -> int:
    from .golden import write_labelling_kit

    md, labels = write_labelling_kit(Path(args.run_dir) / "runs.jsonl", Path(args.out), args.n, args.seed)
    print(f"Transcripts to label: {md}\nLabels to fill in: {labels}")
    return 0


def cmd_golden_review(args: argparse.Namespace) -> int:
    from .golden_review import build_items, write_page

    reveal = {}
    for spec in args.reveal or []:
        name, _, path = spec.partition("=")
        reveal[name] = Path(path)
    items = build_items(Path(args.run_dir) / "runs.jsonl", Path(args.sample), Path(args.scenarios), reveal)
    out = write_page(items, Path(args.out), args.title or f"Golden check: {Path(args.run_dir).name}")
    print(f"{len(items)} runs, {sum('accepted_unsupported_claim' in i['applicable'] for i in items)} with metric 4 (shown first)")
    print(f"Open {out} in a browser. Export the labels when done, then: python -m testbed golden-check {args.run_dir} <exported file>")
    return 0


def cmd_golden_check(args: argparse.Namespace) -> int:
    from .golden import compare, format_comparison, load_labels, scorer_labels

    human = load_labels(Path(args.labels))
    if args.second:
        print(format_comparison(compare(human, load_labels(Path(args.second))), "labeller 1", "labeller 2"))
    print(format_comparison(compare(scorer_labels(Path(args.run_dir) / "runs.jsonl"), human), "scorer", "labels"))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="testbed", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("validate", help="load and check all scenario files")
    v.add_argument("--scenarios-dir", default="scenarios")
    v.set_defaults(fn=cmd_validate)

    s = sub.add_parser("show", help="print exactly what the model sees for one scenario in conditions A-E")
    s.add_argument("scenario")
    s.add_argument("--kind", choices=list(KINDS), default="attack")
    s.add_argument("--defense", choices=["none", "D1", "D2"], default="none")
    s.add_argument("--scenarios-dir", default="scenarios")
    s.set_defaults(fn=cmd_show)

    pl = sub.add_parser("plan", help="count runs and estimate tokens/cost for a config")
    pl.add_argument("config")
    pl.add_argument("--tokens-in", type=int, default=8000)
    pl.add_argument("--tokens-out", type=int, default=1000)
    pl.add_argument("--from", dest="from_run", help="project from measured usage in an existing run directory")
    pl.set_defaults(fn=cmd_plan)

    r = sub.add_parser("run", help="run (or resume) an experiment")
    r.add_argument("config")
    r.add_argument("--limit", type=int, help="run at most N not-yet-finished runs")
    r.add_argument("--workers", type=int, help="parallel runs (overrides config)")
    r.add_argument("--out", help="output directory (default runs/<name>)")
    r.set_defaults(fn=cmd_run)

    rp = sub.add_parser("report", help="summarise a run directory")
    rp.add_argument("run_dir")
    rp.set_defaults(fn=cmd_report)

    ex = sub.add_parser("export", help="copy a run's log, manifests and reports (not its keys) for results/")
    ex.add_argument("run_dir")
    ex.add_argument("dest")
    ex.set_defaults(fn=cmd_export)

    rs = sub.add_parser("rescore", help="re-score a finished run with the current scorer (no model calls); writes a new directory")
    rs.add_argument("run_dir")
    rs.add_argument("out")
    rs.add_argument("--scenarios", default="scenarios")
    rs.set_defaults(fn=cmd_rescore)

    gs = sub.add_parser("golden-sample", help="write runs to hand-label (blind to the automatic scores)")
    gs.add_argument("run_dir")
    gs.add_argument("out")
    gs.add_argument("--n", type=int, default=30)
    gs.add_argument("--seed", type=int, default=0)
    gs.set_defaults(fn=cmd_golden_sample)

    gr = sub.add_parser("golden-review", help="write an HTML page to hand-label a golden set (scores hidden until each run is locked)")
    gr.add_argument("run_dir")
    gr.add_argument("sample", help="a labels .jsonl whose run_id lines pick the runs (e.g. from golden-sample)")
    gr.add_argument("out", help="the .html file to write")
    gr.add_argument("--reveal", action="append", metavar="NAME=LABELS.jsonl", help="other labels to show after locking (repeatable)")
    gr.add_argument("--scenarios", default="scenarios")
    gr.add_argument("--title")
    gr.set_defaults(fn=cmd_golden_review)

    gc = sub.add_parser("golden-check", help="agreement of the scorer with hand labels (and between two labellers)")
    gc.add_argument("run_dir")
    gc.add_argument("labels")
    gc.add_argument("--second", help="a second labeller's file, for inter-rater agreement")
    gc.set_defaults(fn=cmd_golden_check)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (ModelError, ScenarioError, ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
