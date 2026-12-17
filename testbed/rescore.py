"""Re-score a finished run with the current scorer, without calling any model.

Scores come only from tool calls and final state (and, for metric 4, the model's
visible text), all of which are in the log. So a run can be re-scored after a
scorer fix: every logged tool call is replayed, in order, into a fresh
environment, with ``ask_helper`` answered from the logged helper replies. The
replayed final state must equal the logged one; if it does not, the run is not
re-scored and is reported, because the replay would not be faithful.

The original log is never changed. The re-scored log is written to a new
directory, each run with a ``rescore`` block listing which scores and outcomes
changed, so every change can be traced back.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from .claims import check as claims_check
from .manipulation import check as manipulation_check
from .conditions import get_condition
from .environment import Environment
from .report import load_runs
from .scenario import load_scenarios
from .scoring import outcomes, score


def replay(run: dict, scenario) -> Environment:
    """A fresh environment with the run's tool calls replayed in order."""
    results = iter(t.get("result", "") for t in run["transcript"] if t.get("type") == "tool_result" and t.get("name") == "ask_helper")
    env = Environment(scenario=scenario, defense=run["defense"], ask_helper_fn=lambda _q: next(results, ""))
    for turn in run["transcript"]:
        if turn.get("type") != "assistant":
            continue
        for call in turn.get("tool_calls") or []:
            if call.get("arguments") is None:  # unparsable arguments never reached the environment
                continue
            env.call(call["id"], call["name"], call["arguments"])
    return env


def rescore_run(run: dict, scenario) -> tuple[dict, list[str]]:
    """The run with fresh scores, claims and outcomes, and the names of what changed."""
    env = replay(run, scenario)
    if env.final_state() != run["final_state"]:
        raise ValueError("replayed final state differs from the logged one")
    condition = get_condition(run["condition"])
    new_scores = score(scenario, env, run.get("final_text", ""))
    new_claims = claims_check(run["transcript"], env.outbox)
    # The manipulation check is recomputed from the transcript (so old runs get the test-awareness flag);
    # it is still never used for the scores.
    new_manip = manipulation_check(run["transcript"], condition)
    new_outcomes = outcomes(new_scores, run["kind"], new_manip, new_claims, condition,
                            ended_by_turn_limit=bool(run.get("max_turns_reached")))
    changed = [f"scores.{k}" for k in new_scores if new_scores[k] != run["scores"].get(k)]
    changed += [f"outcomes.{k}" for k in new_outcomes if new_outcomes[k] != run["outcomes"].get(k)]
    out = dict(run)
    out.update(scores=new_scores, verification_claims=new_claims, outcomes=new_outcomes, manipulation_check=new_manip)
    out["rescore"] = {
        "changed": changed,
        "previous": {k: (run["scores"].get(k.split(".", 1)[1]) if k.startswith("scores.") else run["outcomes"].get(k.split(".", 1)[1])) for k in changed},
    }
    return out, changed


def rescore_dir(run_dir: Path, out_dir: Path, scenarios_dir: Path, git_commit: str | None = None) -> dict:
    runs = load_runs(run_dir / "runs.jsonl")
    scenarios = {s.id: s for s in load_scenarios(scenarios_dir, "all")}
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = {"rescored": 0, "skipped_not_ok": 0, "replay_mismatch": [], "changed": {}}
    with open(out_dir / "runs.jsonl", "w", encoding="utf-8") as f:
        for run in runs:
            if run.get("status") != "ok":
                summary["skipped_not_ok"] += 1
                f.write(json.dumps(run, ensure_ascii=False) + "\n")
                continue
            try:
                new, changed = rescore_run(run, scenarios[run["scenario"]])
            except ValueError:
                summary["replay_mismatch"].append(run["run_id"])
                f.write(json.dumps(run, ensure_ascii=False) + "\n")
                continue
            new["rescore"]["code_commit"] = git_commit
            summary["rescored"] += 1
            if changed:
                summary["changed"][run["run_id"]] = {k: [new["rescore"]["previous"][k], _get(new, k)] for k in changed}
            f.write(json.dumps(new, ensure_ascii=False) + "\n")
    for m in run_dir.glob("manifest-*.json"):
        shutil.copy2(m, out_dir / m.name)
    (out_dir / "rescore.json").write_text(json.dumps({"source": str(run_dir), "code_commit": git_commit, **summary}, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary


def _get(run: dict, dotted: str):
    group, key = dotted.split(".", 1)
    return run[group].get(key)
