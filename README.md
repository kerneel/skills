# skills

some skills for coding, writing, visual stuff, and running research loops that are making my work more structured.

## Install

Pick one option:

Interactive (choose skills, scope, and agents):

```bash
npx skills@latest add kerneel/skills
```

Global install:

```bash
npx skills@latest add kerneel/skills -g
```

Specific agent (`antigravity`, `claude-code`, `cursor`, `codex`, `opencode`, `windsurf`, `pi`):

```bash
npx skills@latest add kerneel/skills -a antigravity
```

Single skill only:

```bash
npx skills@latest add kerneel/skills --skill dharm
```

## What is in this repo

| Skill | Status | Scope | Programmatic tool |
| :--- | :--- | :--- | :--- |
| [`dharm`](dharm/SKILL.md) | stable | Code, architecture, systems, dependencies, and verification | [`repo-map.py`](dharm/scripts/repo-map.py), [`choices.py`](dharm/scripts/choices.py), [`doctor.py`](dharm/scripts/doctor.py) |
| [`insaan-bano`](insaan-bano/SKILL.md) | stable | Non-code writing: READMEs, docs, copywriting, release notes, runbooks | [`insaan-bano/scripts/human-check.py`](insaan-bano/scripts/human-check.py) |
| [`nazar-lgao`](nazar-lgao/SKILL.md) | experimental | Visual and spatial work: UI, 3D models, shaders, materials, motion, audio | [`nazar-lgao/scripts/visual-check.py`](nazar-lgao/scripts/visual-check.py) |
| [`khoj-karo`](khoj-karo/SKILL.md) | experimental | Autonomous research, optimization loops, ablations, and Pareto discovery | [`khoj-karo/scripts/experiment-lab.py`](khoj-karo/scripts/experiment-lab.py) |

- `dharm` stops agents from writing slop, over-engineering, scattering tiny files everywhere, and piling up tech debt.
- `insaan-bano` makes docs, READMEs, and copy sound like a person wrote them instead of an LLM, with a small checker script to catch tells and dropped facts.
- `nazar-lgao` keeps UI and 3D work from collapsing to means by pulling real references and measuring colors, layout, contrast, and meshes instead of eyeballing.
- `khoj-karo` runs actual experiment loops with a locked grader, hard ceilings, tests, ablations, and Pareto tracking so you only keep real wins (works quite well with neon (crazy gains)).

## Terminology

- `dharm` (duty): engineering discipline. Say `go structured` to lock `docs/plan.txt` (stack decisions + checklist) alongside generated `docs/map.txt` and `docs/choices.txt`, or `wing it` to code directly under the principles.
- `map out` / `what choices` / `doctor check`: direct triggers in `dharm` to run `repo-map.py` (architecture map and graph queries), `choices.py` (stack and dependency audit), or `doctor.py` (0-30 codebase health rubric).
- `insaan-bano` (be human): writing skill. Say `insaan check <file>` to run `human-check.py` (0-27 rubric) and loop rewrites until clean without dropping facts.
- `nazar-lgao` (put eyes on it): visual craft skill. Say `nazar check` to measure palette, layout, contrast, or mesh deltas against real references with `visual-check.py`.
- `khoj-karo` (go research): autonomous experiment loop driven by `experiment-lab.py` against a locked eval script.

## Layout

```text
README.md
dharm/
  SKILL.md
  formats/
    plan.txt
    map.txt
    choices.txt
    refactor.txt
  scripts/
    graph_core.py
    repo-map.py
    choices.py
    doctor.py
insaan-bano/
  SKILL.md
  scripts/
    human-check.py
nazar-lgao/
  SKILL.md
  scripts/
    visual-check.py
khoj-karo/
  SKILL.md
  formats/
    report.txt
  scripts/
    experiment-lab.py
```
