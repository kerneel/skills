#!/usr/bin/env python3
"""Experiment Lab: zero-dep autonomous experiment runner (single/Pareto/geomean, repeats, checks, anti-thrash)."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import statistics
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

Direction = Literal["lower", "higher"]
Strategy = Literal["geomean", "pareto"]
Status = Literal["keep", "discard", "crash", "checks_failed"]

RE_METRIC = re.compile(r"^\s*METRIC\s+([A-Za-z0-9_.-]+)\s*=\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*$")
THRASH_STREAK = 5


@dataclass(frozen=True, slots=True)
class Objective:
    name: str
    direction: Direction
    weight: float = 1.0
    ceiling: float | None = None


@dataclass(frozen=True, slots=True)
class RunRecord:
    run: int
    ts: str
    commit: str
    status: Status
    metrics: dict[str, float]
    spread_stdev: dict[str, float]
    score_delta_pct: float
    wall_sec: float
    description: str
    hypothesis: str
    learning: str
    reason: str


def _slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "-", name.strip()).strip("-").lower()
    return s or "default"


def _exp_root(root: Path) -> Path:
    return root / ".experiments"


def _exp_dir(root: Path, campaign: str | None = None) -> Path:
    eroot = _exp_root(root)
    if campaign:
        return eroot / _slug(campaign)
    active_file = eroot / ".active"
    if active_file.is_file():
        slug = active_file.read_text(encoding="utf-8", errors="replace").strip()
        if slug and (eroot / slug / "config.json").is_file():
            return eroot / slug
    if (eroot / "config.json").is_file():
        return eroot
    raise RuntimeError(f"No active experiment campaign in {eroot}. Run 'experiment-lab.py init --name <campaign> ...' first.")


def _format_table(headers: list[str], rows: list[list[str]], aligns: list[str] | None = None) -> str:
    cols = len(headers)
    al = aligns or ["l"] * cols
    safe_rows = rows if rows else [["—"] * cols]
    widths = [max(len(headers[i]), *(len(r[i]) for r in safe_rows), 3) for i in range(cols)]

    def cell(v: str, w: int, a: str) -> str:
        return v.rjust(w) if a == "r" else (v.center(w) if a == "c" else v.ljust(w))

    def sep(w: int, a: str) -> str:
        return ("-" * max(1, w - 1) + ":") if a == "r" else ((":" + "-" * max(1, w - 2) + ":") if a == "c" else (":" + "-" * max(1, w - 1)))

    out = [
        "| " + " | ".join(cell(headers[i], widths[i], al[i]) for i in range(cols)) + " |",
        "| " + " | ".join(sep(widths[i], al[i]) for i in range(cols)) + " |",
    ]
    for r in safe_rows:
        out.append("| " + " | ".join(cell(r[i], widths[i], al[i]) for i in range(cols)) + " |")
    return "\n".join(out)


def _git_short_head(root: Path) -> str:
    if not (root / ".git").exists():
        return "nogit"
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--short=7", "HEAD"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
    )
    return proc.stdout.strip() if proc.returncode == 0 else "unborn"


def _exclude_exp_in_git(root: Path) -> None:
    exclude = root / ".git" / "info" / "exclude"
    if not exclude.parent.is_dir():
        return
    existing = exclude.read_text(encoding="utf-8", errors="replace") if exclude.exists() else ""
    if ".experiments/" not in existing.splitlines():
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        exclude.write_text(existing + prefix + ".experiments/\n", encoding="utf-8")


def _parse_objective(raw: str) -> Objective:
    parts = raw.split(":")
    if len(parts) < 2 or parts[1] not in {"lower", "higher"}:
        raise argparse.ArgumentTypeError(f"Expected name:lower|higher[:weight], got '{raw}'")
    weight = float(parts[2]) if len(parts) >= 3 and parts[2] else 1.0
    return Objective(name=parts[0].strip(), direction=parts[1], weight=weight)  # type: ignore[arg-type]


def _load_config(edir: Path) -> dict[str, Any]:
    cfg_path = edir / "config.json"
    if not cfg_path.is_file():
        raise RuntimeError(f"Not initialized: missing {cfg_path}. Run 'experiment-lab.py init' first.")
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def _load_log(edir: Path) -> list[dict[str, Any]]:
    log_path = edir / "log.jsonl"
    if not log_path.is_file():
        return []
    return [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _append_log(edir: Path, rec: RunRecord) -> None:
    log_path = edir / "log.jsonl"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(asdict(rec)) + "\n")


def _ratio(val: float, base: float, direction: Direction) -> float:
    if val <= 0 or base <= 0:
        return 1.0
    return (val / base) if direction == "higher" else (base / val)


def _geomean_score(cand: dict[str, float], base: dict[str, float], objs: list[Objective]) -> tuple[float, dict[str, float]]:
    w_sum = 0.0
    log_sum = 0.0
    gains: dict[str, float] = {}
    for o in objs:
        r = _ratio(cand[o.name], base[o.name], o.direction)
        gains[o.name] = round((r - 1.0) * 100.0, 3)
        w_sum += o.weight
        log_sum += o.weight * math.log(max(r, 1e-12))
    ratio = math.exp(log_sum / max(w_sum, 1e-12))
    return round((ratio - 1.0) * 100.0, 3), gains


def _dominates(a: dict[str, float], b: dict[str, float], objs: list[Objective], eps_pct: float) -> bool:
    margin = eps_pct / 100.0
    strictly_better = False
    for o in objs:
        va, vb = a[o.name], b[o.name]
        if o.direction == "higher":
            if va < vb * (1.0 - margin):
                return False
            if va > vb * (1.0 + margin):
                strictly_better = True
        else:
            if va > vb * (1.0 + margin):
                return False
            if va < vb * (1.0 - margin):
                strictly_better = True
    return strictly_better


def compute_frontier(records: list[dict[str, Any]], objs: list[Objective], eps_pct: float = 0.0) -> list[dict[str, Any]]:
    kept = [r for r in records if r["status"] == "keep" and all(o.name in r["metrics"] for o in objs)]
    frontier: list[dict[str, Any]] = []
    for cand in kept:
        if any(_dominates(other["metrics"], cand["metrics"], objs, eps_pct) for other in kept if other["run"] != cand["run"]):
            continue
        frontier.append(cand)
    return frontier


def find_crossover_pair(frontier: list[dict[str, Any]], objs: list[Objective]) -> dict[str, Any] | None:
    if len(objs) < 2 or len(frontier) < 2:
        return None
    champions: dict[str, dict[str, Any]] = {}
    for o in objs:
        key_fn = (lambda r, name=o.name: r["metrics"][name])
        champions[o.name] = max(frontier, key=key_fn) if o.direction == "higher" else min(frontier, key=key_fn)
    names = list(champions.keys())
    for i, left_obj in enumerate(names):
        for right_obj in names[i + 1:]:
            if champions[left_obj]["run"] != champions[right_obj]["run"]:
                return {
                    "left_run": champions[left_obj]["run"], "left_commit": champions[left_obj]["commit"], "left_obj": left_obj,
                    "right_run": champions[right_obj]["run"], "right_commit": champions[right_obj]["commit"], "right_obj": right_obj,
                }
    return None


def _run_command(cmd_str: str, cwd: Path, timeout: int) -> tuple[int, str, float]:
    argv = shlex.split(cmd_str, posix=(os.name != "nt"))
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            argv, cwd=str(cwd), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
        return proc.returncode, proc.stdout + "\n" + proc.stderr, round(time.monotonic() - t0, 3)
    except subprocess.TimeoutExpired as exc:
        out = f"TIMEOUT after {timeout}s\n{exc.stdout or ''}\n{exc.stderr or ''}"
        return 124, out, round(time.monotonic() - t0, 3)


def _parse_metrics(output: str) -> dict[str, float]:
    parsed: dict[str, float] = {}
    for ln in output.splitlines():
        m = RE_METRIC.match(ln)
        if m:
            val = float(m.group(2))
            if math.isfinite(val):
                parsed[m.group(1)] = val
    return parsed


def _decide_verdict(
    cand: dict[str, float],
    records: list[dict[str, Any]],
    objs: list[Objective],
    strategy: Strategy,
    min_delta: float,
    max_reg: float | None,
) -> tuple[Status, float, str]:
    kept = [r for r in records if r["status"] == "keep" and all(o.name in r["metrics"] for o in objs)]
    if not kept:
        return "keep", 0.0, "baseline established"

    baseline = kept[0]["metrics"]
    delta_vs_base, gains = _geomean_score(cand, baseline, objs)

    if max_reg is not None:
        for o in objs:
            if gains[o.name] < -max_reg:
                return "discard", delta_vs_base, f"regression floor breached on {o.name} ({gains[o.name]:+.2f}% < -{max_reg}%)"

    if strategy == "pareto" and len(objs) >= 2:
        frontier = compute_frontier(records, objs, eps_pct=min_delta)
        if any(_dominates(f["metrics"], cand, objs, min_delta) for f in frontier):
            return "discard", delta_vs_base, "dominated by existing Pareto frontier"
        if any(_dominates(cand, f["metrics"], objs, min_delta) for f in frontier) or all(
            not _dominates(f["metrics"], cand, objs, 0.0) for f in frontier
        ):
            return "keep", delta_vs_base, "advances Pareto frontier"
        return "discard", delta_vs_base, "within noise margin of Pareto frontier"

    best = kept[-1]["metrics"]
    delta_vs_best, _ = _geomean_score(cand, best, objs)
    if delta_vs_best >= min_delta and delta_vs_best > 0.0:
        return "keep", delta_vs_base, f"improved {delta_vs_best:+.2f}% over current best"
    return "discard", delta_vs_base, f"delta {delta_vs_best:+.2f}% below keep threshold {min_delta}%"


def _acquire_lock(edir: Path) -> Path:
    lock = edir / "run.lock"
    if lock.exists():
        raise RuntimeError(f"Another experiment run holds lock {lock}; wait or remove stale lock.")
    lock.write_text(str(os.getpid()), encoding="utf-8")
    return lock


def _git_apply_verdict(root: Path, status: Status, description: str) -> str:
    if not (root / ".git").exists():
        return "nogit"
    if status == "keep":
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True, timeout=15)
        subprocess.run(["git", "-C", str(root), "commit", "-m", f"experiment keep: {description}"], capture_output=True, timeout=15)
    else:
        subprocess.run(["git", "-C", str(root), "checkout", "--", "."], capture_output=True, timeout=15)
    return _git_short_head(root)


def cmd_init(ns: argparse.Namespace) -> int:
    root = Path(ns.path).resolve()
    slug = _slug(ns.name)
    eroot = _exp_root(root)
    edir = eroot / slug
    (edir / "logs").mkdir(parents=True, exist_ok=True)
    (edir / "artifacts").mkdir(parents=True, exist_ok=True)
    _exclude_exp_in_git(root)
    (eroot / ".active").write_text(slug + "\n", encoding="utf-8")

    ceilings: dict[str, float] = {}
    for raw in ns.ceiling or []:
        k, v = raw.split("=", 1)
        ceilings[k.strip()] = float(v)

    objs = [
        asdict(Objective(o.name, o.direction, o.weight, ceilings.get(o.name)))
        for o in ns.objective
    ]
    cfg = {
        "name": ns.name,
        "slug": slug,
        "cmd": ns.cmd,
        "checks": ns.checks,
        "strategy": ns.strategy,
        "objectives": objs,
        "timeout_sec": ns.timeout,
        "min_delta_pct": ns.min_delta,
        "max_regression_pct": ns.max_regression,
        "red_lines": list(ns.red_line or []),
    }
    (edir / "config.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    (edir / "log.jsonl").touch(exist_ok=True)
    print(f"Initialized campaign '{ns.name}' in {edir} ({len(objs)} objective(s), strategy={ns.strategy}).")
    return 0


def cmd_run(ns: argparse.Namespace) -> int:
    root = Path(ns.path).resolve()
    edir = _exp_dir(root, ns.campaign)
    cfg = _load_config(edir)
    objs = [Objective(**o) for o in cfg["objectives"]]
    records = _load_log(edir)
    run_id = len(records) + 1
    logs_dir = edir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    run_log = logs_dir / f"run-{run_id:03d}.log"
    checks_log = logs_dir / f"run-{run_id:03d}-checks.log"
    lock = _acquire_lock(edir)

    try:
        samples: dict[str, list[float]] = {o.name: [] for o in objs}
        extra_samples: dict[str, list[float]] = {}
        total_wall = 0.0
        log_chunks: list[str] = []

        for idx in range(ns.warmup + ns.repeats):
            rc, out, elapsed = _run_command(cfg["cmd"], root, cfg["timeout_sec"])
            total_wall += elapsed
            log_chunks.append(f"=== iter {idx + 1} (rc={rc}, {elapsed}s) ===\n{out}")
            if rc != 0:
                run_log.write_text("\n".join(log_chunks), encoding="utf-8")
                commit = _git_apply_verdict(root, "crash", ns.desc) if ns.git_auto else _git_short_head(root)
                rec = RunRecord(run_id, datetime.now(timezone.utc).isoformat(), commit, "crash", {}, {}, 0.0, round(total_wall, 3), ns.desc, ns.hypothesis, ns.learning, f"command exited {rc}")
                _append_log(edir, rec)
                print(f"RUN #{run_id} CRASH (rc={rc}, {total_wall:.1f}s) | log: {run_log.relative_to(root)}")
                return 1
            if idx < ns.warmup:
                continue
            parsed = _parse_metrics(out)
            missing = [o.name for o in objs if o.name not in parsed]
            if missing:
                run_log.write_text("\n".join(log_chunks), encoding="utf-8")
                raise RuntimeError(f"Benchmark output missing METRIC line(s): {', '.join(missing)}")
            for k, v in parsed.items():
                samples.setdefault(k, []).append(v) if k in samples else extra_samples.setdefault(k, []).append(v)

        run_log.write_text("\n".join(log_chunks), encoding="utf-8")
        medians = {k: round(statistics.median(vs), 6) for k, vs in {**samples, **extra_samples}.items() if vs}
        stdevs = {k: round(statistics.stdev(vs), 6) for k, vs in samples.items() if len(vs) >= 2}

        if cfg.get("checks"):
            c_rc, c_out, c_sec = _run_command(cfg["checks"], root, cfg["timeout_sec"])
            total_wall += c_sec
            checks_log.write_text(c_out, encoding="utf-8")
            if c_rc != 0:
                commit = _git_apply_verdict(root, "checks_failed", ns.desc) if ns.git_auto else _git_short_head(root)
                rec = RunRecord(run_id, datetime.now(timezone.utc).isoformat(), commit, "checks_failed", medians, stdevs, 0.0, round(total_wall, 3), ns.desc, ns.hypothesis, ns.learning, f"checks exited {c_rc}")
                _append_log(edir, rec)
                print(f"RUN #{run_id} CHECKS_FAILED (rc={c_rc}) | log: {checks_log.relative_to(root)}")
                return 1

        status, delta_pct, reason = _decide_verdict(medians, records, objs, cfg["strategy"], cfg["min_delta_pct"], cfg.get("max_regression_pct"))
        commit = _git_apply_verdict(root, status, ns.desc) if ns.git_auto else _git_short_head(root)
        rec = RunRecord(run_id, datetime.now(timezone.utc).isoformat(), commit, status, medians, stdevs, delta_pct, round(total_wall, 3), ns.desc, ns.hypothesis, ns.learning, reason)
        _append_log(edir, rec)
        all_recs = [*records, asdict(rec)]

        streak = 0
        for r in reversed(all_recs):
            if r["status"] == "keep":
                break
            streak += 1
        thrash = streak >= THRASH_STREAK
        crossover = find_crossover_pair(compute_frontier(all_recs, objs), objs)

        if ns.as_json:
            print(json.dumps({"record": asdict(rec), "discard_streak": streak, "anti_thrash": thrash, "crossover": crossover}, indent=2))
        else:
            m_str = ", ".join(f"{o.name}={medians[o.name]}" for o in objs)
            print(f"RUN #{run_id} {status.upper()} ({delta_pct:+.2f}% vs base, {total_wall:.2f}s) | {m_str} | {reason}")
            if thrash:
                print(f"ANTI-THRASH: {streak} consecutive non-keeps. Re-read profiler/logs and pivot structurally.")
            if crossover:
                print(f"CROSSOVER: combine run #{crossover['left_run']} ({crossover['left_obj']}) + run #{crossover['right_run']} ({crossover['right_obj']}).")
        return 0
    finally:
        if lock.exists():
            lock.unlink()


def cmd_status(ns: argparse.Namespace) -> int:
    root = Path(ns.path).resolve()
    edir = _exp_dir(root, ns.campaign)
    cfg = _load_config(edir)
    objs = [Objective(**o) for o in cfg["objectives"]]
    records = _load_log(edir)
    frontier = compute_frontier(records, objs)
    crossover = find_crossover_pair(frontier, objs)
    counts = {s: sum(1 for r in records if r["status"] == s) for s in ("keep", "discard", "crash", "checks_failed")}

    payload = {
        "name": cfg["name"], "slug": cfg.get("slug", edir.name), "strategy": cfg["strategy"],
        "total_runs": len(records), "counts": counts, "frontier_size": len(frontier),
        "frontier": [{"run": r["run"], "commit": r["commit"], "metrics": r["metrics"], "desc": r["description"]} for r in frontier],
        "crossover": crossover,
    }
    if ns.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Lab '{cfg['name']}' ({cfg['strategy']}) | runs={len(records)} keep={counts['keep']} discard={counts['discard']} crash={counts['crash']} checks_failed={counts['checks_failed']}")
        for f in payload["frontier"]:
            m_str = ", ".join(f"{o.name}={f['metrics'][o.name]}" for o in objs)
            print(f"  FRONTIER run #{f['run']} ({f['commit']}): {m_str} — {f['desc']}")
        if crossover:
            print(f"  CROSSOVER: run #{crossover['left_run']} ({crossover['left_obj']}) x run #{crossover['right_run']} ({crossover['right_obj']})")
    return 0


def cmd_report(ns: argparse.Namespace) -> int:
    root = Path(ns.path).resolve()
    edir = _exp_dir(root, ns.campaign)
    cfg = _load_config(edir)
    slug = cfg.get("slug", _slug(cfg["name"]))
    objs = [Objective(**o) for o in cfg["objectives"]]
    records = _load_log(edir)
    kept = [r for r in records if r["status"] == "keep" and all(o.name in r["metrics"] for o in objs)]
    frontier = compute_frontier(records, objs)
    counts = {s: sum(1 for r in records if r["status"] == s) for s in ("keep", "discard", "crash", "checks_failed")}

    obj_rows: list[list[str]] = []
    base = kept[0]["metrics"] if kept else {}
    for o in objs:
        bval = base.get(o.name)
        best_val = (max(r["metrics"][o.name] for r in kept) if o.direction == "higher" else min(r["metrics"][o.name] for r in kept)) if kept else None
        delta_s = f"{((_ratio(best_val, bval, o.direction) - 1.0) * 100.0):+.2f}%" if (bval is not None and best_val is not None) else "—"
        ceil_s = str(o.ceiling) if o.ceiling is not None else "—"
        pct_ceil = f"{(_ratio(best_val, o.ceiling, o.direction) * 100.0):.1f}%" if (o.ceiling is not None and best_val is not None) else "—"
        obj_rows.append([
            f"`{o.name}`", o.direction,
            str(bval) if bval is not None else "—",
            str(best_val) if best_val is not None else "—",
            delta_s, ceil_s, pct_ceil,
        ])
    obj_table = _format_table(
        ["Objective", "Dir", "Baseline", "Best", "Delta", "Ceiling", "% Ceiling"],
        obj_rows,
        ["l", "l", "r", "r", "r", "r", "r"],
    )

    fr_rows = [
        [
            f"#{r['run']}", f"`{r['commit']}`",
            ", ".join(f"{o.name}={r['metrics'][o.name]}" for o in objs),
            f"{r['score_delta_pct']:+.2f}%",
            r["description"][:48],
        ]
        for r in frontier
    ]
    fr_table = _format_table(["Run", "Commit", "Metrics", "Delta", "Description"], fr_rows, ["r", "l", "l", "r", "l"])

    learnings = [
        f"- **Run #{r['run']} (`{r['commit']}`, {r['score_delta_pct']:+.2f}%)**: {r['description']}"
        + (f" — *{r['learning']}*" if r.get("learning") else "")
        for r in records
        if r["status"] == "keep"
    ]
    killed = [
        f"- **Run #{r['run']} (`{r['commit']}`, {r['status']})**: {r['description']} — {r['reason']}"
        + (f" | *{r['learning']}*" if r.get("learning") else "")
        for r in records
        if r["status"] != "keep"
    ]
    red_lines = [f"- {ln}" for ln in cfg.get("red_lines") or []]

    out_rel = ns.out or f"docs/research-{slug}.txt"
    out_path = root / out_rel
    next_queue = "- (Add next queued hypotheses or ablations here; preserved across report regenerations.)"
    if out_path.is_file():
        existing_txt = out_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        m_next = re.search(r"<!-- khoj:next:start -->\n(.*?)\n<!-- khoj:next:end -->", existing_txt, re.DOTALL)
        if m_next and m_next.group(1).strip():
            next_queue = m_next.group(1).strip()

    fmt_path = Path(__file__).resolve().parent.parent / "formats" / "report.txt"
    template = fmt_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    vals = {
        "campaign_name": cfg["name"],
        "campaign_slug": slug,
        "strategy": cfg["strategy"],
        "total_runs": str(len(records)),
        "counts_summary": ", ".join(f"{k}={v}" for k, v in counts.items()),
        "red_lines": "\n".join(red_lines) if red_lines else "- None recorded (pass `--red-line` on `init` to pin non-negotiable invariants).",
        "eval_cmd": cfg["cmd"],
        "checks_cmd": cfg.get("checks") or "none",
        "min_delta": str(cfg["min_delta_pct"]),
        "max_reg_line": f"\n- **Max Regression Floor**: `{cfg['max_regression_pct']}%`" if cfg.get("max_regression_pct") is not None else "",
        "objectives_table": obj_table,
        "frontier_table": fr_table,
        "learnings_list": "\n".join(learnings) if learnings else "- No kept runs yet.",
        "killed_list": "\n".join(killed) if killed else "- No killed or discarded mechanisms yet.",
        "next_queue": next_queue,
    }
    for k, v in vals.items():
        template = template.replace("{{" + k + "}}", v)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(template.rstrip() + "\n", encoding="utf-8", newline="\n")
    print(f"Wrote {out_path} ({len(records)} run(s), {len(frontier)} frontier champion(s))")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Experiment Lab: autonomous experiment runner.")
    ap.add_argument("--path", default=".", help="Target repository directory (default: .)")
    ap.add_argument("--campaign", default=None, help="Campaign slug under .experiments/<campaign>/ (default: active)")
    ap.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")
    sub = ap.add_subparsers(dest="sub", required=True)

    p_init = sub.add_parser("init", help="Initialize .experiments/<campaign>/{config.json,log.jsonl,logs/,artifacts/}")
    p_init.add_argument("--name", required=True, help="Experiment campaign name")
    p_init.add_argument("--cmd", required=True, help="Benchmark command emitting 'METRIC name=value' lines")
    p_init.add_argument("--checks", default=None, help="Optional correctness verification command")
    p_init.add_argument("--objective", action="append", type=_parse_objective, required=True, help="name:lower|higher[:weight] (repeatable)")
    p_init.add_argument("--ceiling", action="append", default=[], help="Optional theoretical ceiling name=value (repeatable)")
    p_init.add_argument("--strategy", choices=("geomean", "pareto"), default="geomean")
    p_init.add_argument("--timeout", type=int, default=300)
    p_init.add_argument("--min-delta", type=float, default=0.5, help="Min improvement %% to keep (default: 0.5)")
    p_init.add_argument("--max-regression", type=float, default=None, help="Max allowed %% regression on any objective")
    p_init.add_argument("--red-line", action="append", default=[], help="Non-negotiable invariant pinned in report (repeatable)")

    p_run = sub.add_parser("run", help="Run benchmark + checks, archive per-run log, score, append to log.jsonl")
    p_run.add_argument("--desc", required=True, help="Short description of this experiment")
    p_run.add_argument("--hypothesis", default="", help="Falsifiable hypothesis (If X, then Y, because Z)")
    p_run.add_argument("--learning", default="", help="Takeaway from previous run")
    p_run.add_argument("--repeats", type=int, default=1, help="Measured repeats (takes median + stdev)")
    p_run.add_argument("--warmup", type=int, default=0, help="Warmup runs discarded before measurement")
    p_run.add_argument("--git-auto", action="store_true", help="Auto-commit on keep; git checkout -- . on non-keep")

    sub.add_parser("status", help="Show live scoreboard, Pareto frontier, and crossover suggestions")

    p_rep = sub.add_parser("report", help="Emit human-readable docs/research-<campaign>.txt from formats/report.txt")
    p_rep.add_argument("--out", default=None, help="Output path relative to root (default: docs/research-<campaign>.txt)")
    return ap


def main(argv: list[str] | None = None) -> int:
    ns = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    return {"init": cmd_init, "run": cmd_run, "status": cmd_status, "report": cmd_report}[ns.sub](ns)


if __name__ == "__main__":
    raise SystemExit(main())
