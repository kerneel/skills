---
name: khoj-karo
description: Use for autonomous experimentation, optimization loops, hypothesis testing, ablations, or systematic research ("khoj karo", "autoresearch", "optimize in a loop", "run experiments"). Skip for routine bug fixes or prose.
---

# Autoresearch

Autonomous scientific research and optimization discipline for any measurable target: model training, runtime speed, memory, algorithms, prompts, or system benchmarks. Hypothesize, measure against an immutable grader, keep only real wins, ablate passengers, and map the Pareto frontier.

## Principles

1. **Immutable Grader, Scope & Hard Red Lines**: Keep the evaluation runner, dataset, and correctness tests read-only. Pin non-negotiable invariants as Hard Red Lines (`--red-line` on `init`). Zero exceptions. Never edit the grader, relax assertions, or cherry-pick inputs to inflate a score.
2. **Frozen Baseline, Ceilings & Instrument-First Diagnostics**: Measure the real machine (never trust spec sheets) and compute each metric's theoretical ceiling first. Report progress as a percentage of that ceiling. Lock the unmodified baseline once and never recompute it. Discard cold warmups and measure A/A jitter so noise margins rest on real variance. Before editing code, profile internal components to find real bottlenecks and skip already-clean areas.
3. **Falsifiable Hypotheses First**: Write a testable hypothesis (`If X, then Y, because Z`) with expected direction before every run. Change one factor per run unless synthesizing a deliberate crossover of two proven winners.
4. **Fixed Budget & Fail-Fast Execution**: Bound every experiment with a hard wall-clock timeout and resource ceiling. Redirect verbose logs to disk so stdout stays clean. Parse structured `METRIC name=value` lines, and cap debug retries per broken idea (default 3) before logging `crash`.
5. **Correctness, Raw Traces & Anti-Goodharting**: After every passing benchmark, run correctness tests, output-sanity checks, and untouched held-out checks. Gate wins on worst-domain regret so gains never overfit the tuning split. Suspect weirdly fast wins first (looping output, skipped work, cache hit, or idle hardware). On failures, inspect raw end-to-end traces instead of summary scores alone. When a split saturates (>90-100%), escalate to a harder suite. Any failure logs as `checks_failed` and reverts. Before publishing a final winner, qualify it on a clean pinned checkout.
6. **Simplicity & Marginal Efficiency**: Weigh complexity and regression cost against metric gain. Separate good shift (toward target) from bad regression cost. Cap bad cost strictly without choking good movement, and block greedy steps with weak `dGain / dCost` that starve higher-leverage moves later. Discard small wins that add fragile complexity. Keep equal or better results achieved by deleting code.
7. **Multi-Objective & Pareto Frontier**: Track secondary tradeoffs alongside the primary metric, or optimize 2+ co-equal objectives. Use weighted geometric mean for a single balanced knee. For multi-dimensional tradeoffs, use full non-dominated Pareto tracking so breakthroughs on one objective survive. Inspect complementary champions and synthesize crossover commits.
8. **Noise Control & Causal Nulls**: Keep the host fixed (serialize exclusive hardware jobs with a lock, avoid background load or thermal drift). For noisy workloads, take the median across repeats and interleave controls (`control -> candidate -> control`) so a candidate beats both neighbors. Beat a magnitude-matched random or null control alongside the baseline to prove causality. Never keep gains smaller than measured noise. Report spread and effect size, and never fabricate missing numbers.
9. **Guarded Expansion & Surgical Slicing**: When a mechanism works, expand it geometrically (`1x -> 1.5x -> 2.25x -> ...`) with no arbitrary cap. Stop only at a real turning point, plateau, or safety ceiling, then refine the optimum. When one subsystem hits a wall while others have headroom, slice and cap only that culprit.
10. **Anti-Thrash & Tree Branching**: After 5 consecutive discards, stop tuning the same axis. Read the profiler, raw traces, and prior art. Pivot to a structurally different mechanism or branch from another Pareto champion.
11. **Cold-Start Ablation, Subsumption & Bisection**: Periodically rebuild cold from the frozen baseline and ablate each stacked component head-to-head. If adding an older piece yields `<= 0`, delete it as subsumed. When a stacked run regresses, bisect and excise the offending stage instead of piling compensating hacks on top.
12. **Durable Ledger, Killed Ideas & Living Handoff**: Store campaign state under `.experiments/<campaign>/{config.json,log.jsonl,logs/,artifacts/}` (excluded via `.git/info/exclude`) so code branches hold only clean `keep` commits. Log commit hash, hypothesis, metrics, status (`keep`, `discard`, `crash`, `checks_failed`), and learning on every run. Record exact failure modes of killed ideas so future sessions never repeat dead ends. Run `scripts/experiment-lab.py report` to update `docs/research-<campaign>.txt` with Hard Red Lines, frontier champions, killed mechanisms, and a preserved Next Queue.
13. **Traceable Claims Only**: Every reported gain must cite its exact run ID, commit hash, metric delta vs baseline, and verification command.

## Modes

- **Autonomous Loop (Default)**: Agree on goal, mutable scope, immutable eval command, and objectives. Initialize with `scripts/experiment-lab.py init`, lock the baseline run, and loop (`hypothesize` -> `edit` -> `experiment-lab.py run` -> `keep` or `revert`) until the target is hit or the user interrupts. Never pause to ask "should I continue?" once the loop starts.
- **Reference Ideation**: For a broad topic or reference papers without a concrete change, survey prior work first. Propose 2-3 competing falsifiable hypotheses ranked by expected payoff, then enter the loop.

## Skill Resources

- **Authoritative Report Format** (`formats/report.txt`): template loaded by `experiment-lab.py report` to emit straight-table summaries into `docs/research-<campaign>.txt`.
- **Zero-Dep Experiment Runner** (`scripts/experiment-lab.py`): Python 3 stdlib CLI with `init`, `run`, `status`, and `report`. Isolates campaigns under `.experiments/<campaign>/` (`logs/run-NNN.log` + `artifacts/`), supports single-metric and multi-objective (`geomean` or `pareto`) scoring, repeated-run medians, bounded timeouts, correctness tests, anti-thrash detection, crossover suggestions, optional `--git-auto` keep/revert, and `--json` output.
