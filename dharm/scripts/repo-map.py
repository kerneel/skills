#!/usr/bin/env python3
"""
repo-map.py — Pure codebase architecture map & graph query CLI.
Imports shared parsing, SQLite cache, and graph primitives from graph_core.py.

Commands:
  build [--out map.txt] [--max-files N]   Build/update pure map.txt + cache
  check [--out map.txt]                   Exit 1 if map.txt is stale (CI gate)
  for "<query>" [--budget 4000]           Token-budgeted ranked subgraph slice
  blast <file-or-symbol> [--depth 6]      Transitive importers/callers + tests
  tests [--staged | --base REF]           Exact test files for current git diff
  symbol <name>                           Definitions and callers
  path <src> <dst>                        Shortest dependency path between nodes
  hotspots [--limit 15] [--commits 200]   Git churn x fan-in x LOC hotspots
  install-hooks [--ci]                    Wire git pre-commit hook (+ optional CI)
"""

from __future__ import annotations

import argparse
import collections
import math
import re
import sqlite3
import stat
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import graph_core as gc  # noqa: E402

NOTES_START = "<!-- duty:notes:start -->"
NOTES_END = "<!-- duty:notes:end -->"


def render_map(root: Path, conn: sqlite3.Connection, out_path: Path, max_files_per_group: int = 40) -> str:
    nodes, adj, rev = gc.load_graph(conn)
    pr = gc.compute_pagerank(nodes, adj)
    churn = gc.compute_git_churn(root, commits=200)

    sym_by_file: dict[str, list[str]] = collections.defaultdict(list)
    for f, name, _ in conn.execute("SELECT file, name, kind FROM symbols ORDER BY line"):
        if "." not in name and not name.startswith("_"):
            sym_by_file[f].append(name)

    engine = "tree-sitter + python-ast" if gc.TS_AVAILABLE else "python-ast + stdlib-lexers"
    total_code_loc = sum(n["loc"] for n in nodes.values() if n["lang"] not in gc.NON_CODE_LANGS)
    total_noncode_loc = sum(n["loc"] for n in nodes.values() if n["lang"] in gc.NON_CODE_LANGS)
    total_loc = total_code_loc + total_noncode_loc

    # 1. Language table (straight padded pipes)
    lang_stats: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])
    for n in nodes.values():
        lang_stats[n["lang"]][0] += 1
        lang_stats[n["lang"]][1] += n["loc"]
    lang_rows = []
    for lang, (cnt, loc) in sorted(lang_stats.items(), key=lambda kv: (-kv[1][1], kv[0])):
        pct_code = f"{(100.0 * loc / total_code_loc):.1f}%" if (lang not in gc.NON_CODE_LANGS and total_code_loc) else "—"
        pct_tot = f"{(100.0 * loc / total_loc):.1f}%" if total_loc else "0.0%"
        lang_rows.append([f"**{lang}**", str(cnt), f"{loc:,}", pct_code, pct_tot])
    lang_table = gc.format_table(["Language", "Files", "Active LOC", "% Code LOC", "% Total"], lang_rows, ["l", "r", "r", "r", "r"])

    # 2. Hubs & Churn Hotspots
    groups: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for path in sorted(nodes):
        groups[path.split("/")[0] if "/" in path else "(root)"].append(nodes[path])
    # Include empty top-level directories so scaffolded subsystems stay visible
    try:
        for child in sorted(root.iterdir()):
            if child.is_dir() and child.name not in gc.SKIP_DIRS and not child.name.startswith("."):
                groups.setdefault(child.name, [])
    except OSError:
        pass

    hh_lines: list[str] = []
    hubs = sorted(
        [
            (p, pr.get(p, 0.0), len(rev.get(p, [])), len(adj.get(p, [])), nodes[p]["loc"])
            for p in nodes
            if not nodes[p]["is_test"] and nodes[p]["lang"] not in gc.NON_CODE_LANGS
        ],
        key=lambda x: (-x[1], -x[2], x[0]),
    )[:10]
    if hubs:
        hh_lines.append("### Top Code Hubs (PageRank + Fan-In)")
        for p, score, fin, fout, loc in hubs:
            hh_lines.append(f"- `{p}` ({loc} LOC) — fan-in {fin}, fan-out {fout}, rank {score:.3f}")
        hh_lines.append("")

    hotspots = []
    for p, n in nodes.items():
        if n["is_test"] or n["lang"] in gc.NON_CODE_LANGS:
            continue
        c = churn.get(p, 0)
        if c > 0:
            fin = len(rev.get(p, []))
            hotspots.append((c * (1 + fin) * math.log2(2 + n["loc"]), p, c, fin, n["loc"]))
    if hotspots:
        hh_lines.append("### Churn Hotspots (Recent Git Commits x Fan-In x LOC)")
        for _, p, c, fin, loc in sorted(hotspots, reverse=True)[:8]:
            hh_lines.append(f"- `{p}` — {c} commits, fan-in {fin}, {loc} LOC")

    # 3. True recursive subsystem tree (clear multi-level nesting with guide rails)
    def render_dir(tree_node: dict[str, Any], prefix: str, out: list[str]) -> None:
        subdirs = sorted(tree_node["dirs"].items())
        files = sorted(tree_node["files"], key=lambda x: x["path"])
        shown_files = files[:max_files_per_group]
        omitted = len(files) - len(shown_files)

        entries: list[tuple[str, Any]] = [("dir", d) for d in subdirs] + [("file", f) for f in shown_files]
        if omitted > 0:
            entries.append(("omitted", omitted))

        for idx_e, (kind, payload) in enumerate(entries):
            is_last = idx_e == len(entries) - 1
            branch = "└── " if is_last else "├── "
            child_prefix = prefix + ("    " if is_last else "│   ")
            if kind == "dir":
                dname, dnode = payload
                out.append(f"{prefix}{branch}`{dname}/` ({dnode['count']} files, {dnode['loc']:,} lines)")
                render_dir(dnode, child_prefix, out)
            elif kind == "file":
                it = payload
                syms = sym_by_file.get(it["path"], [])[:6]
                sym_str = f" — {', '.join(f'`{s}`' for s in syms)}" if syms else ""
                note_str = f" — {it['note']}" if it["note"] else ""
                empty_str = " [empty]" if it["loc"] == 0 else ""
                fname = Path(it["path"]).name
                out.append(f"{prefix}{branch}`{fname}` ({it['loc']} LOC, {it['lang']}){empty_str}{note_str}{sym_str}")
            else:
                out.append(f"{prefix}{branch}... ({payload} more files omitted; run `repo-map.py for <query>` to inspect)")

    tree_lines: list[str] = []
    for idx, (grp, items) in enumerate(sorted(groups.items(), key=lambda kv: (kv[0] != "(root)", kv[0])), 1):
        g_loc = sum(i["loc"] for i in items)
        if not items:
            tree_lines.append(f"### {idx}. `{grp}` (0 files) [empty]")
            tree_lines.append("└── *(empty directory)*")
            tree_lines.append("")
            continue
        tree_lines.append(f"### {idx}. `{grp}` ({len(items)} files, {g_loc:,} lines)")
        root_node: dict[str, Any] = {"dirs": {}, "files": [], "count": 0, "loc": 0}
        for it in items:
            parts = it["path"].split("/")
            rel_parts = parts[1:] if grp != "(root)" else parts
            cur = root_node
            cur["count"] += 1
            cur["loc"] += it["loc"]
            for seg in rel_parts[:-1]:
                nxt = cur["dirs"].setdefault(seg, {"dirs": {}, "files": [], "count": 0, "loc": 0})
                nxt["count"] += 1
                nxt["loc"] += it["loc"]
                cur = nxt
            cur["files"].append(it)
        render_dir(root_node, "", tree_lines)
        tree_lines.append("")

    return gc.render_format("map.txt", {
        "repo_name": root.name,
        "engine": engine,
        "file_count": str(len(nodes)),
        "code_loc": f"{total_code_loc:,}",
        "noncode_loc": f"{total_noncode_loc:,}",
        "total_loc": f"{total_loc:,}",
        "notes_start": NOTES_START,
        "notes_body": gc.extract_preserved(out_path, NOTES_START, NOTES_END)
        or "<!-- Optional human/agent architecture notes preserved across regenerations -->",
        "notes_end": NOTES_END,
        "language_table": lang_table,
        "hubs_and_hotspots": "\n".join(hh_lines).rstrip() or "None detected yet.",
        "subsystem_tree": "\n".join(tree_lines).rstrip() or "No tracked files.",
    })


def cmd_build(root: Path, args: argparse.Namespace) -> int:
    out_norm = Path(args.out).as_posix()
    conn, stats = gc.sync_index(root, exclude_paths={out_norm})
    out_path = root / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_map(root, conn, out_path, max_files_per_group=args.max_files), encoding="utf-8", newline="\n")
    print(f"Wrote {out_path} ({stats['total_files']} files, {stats['reparsed']} reparsed, {stats['deleted']} removed)")
    return 0


def cmd_check(root: Path, args: argparse.Namespace) -> int:
    out_norm = Path(args.out).as_posix()
    conn, _ = gc.sync_index(root, exclude_paths={out_norm})
    out_path = root / args.out
    expected = render_map(root, conn, out_path, max_files_per_group=args.max_files)
    if not out_path.is_file() or out_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n") != expected:
        print(f"STALE: {out_path} is out of date with HEAD. Run `repo-map.py build`.")
        return 1
    print(f"OK: {out_path} is up to date.")
    return 0


def cmd_blast(root: Path, args: argparse.Namespace) -> int:
    conn, _ = gc.sync_index(root)
    nodes, _, rev = gc.load_graph(conn)
    seeds, prod, tests = gc.compute_blast(args.target, nodes, rev, conn, max_depth=args.depth)
    if not seeds:
        print(f"No matching file or symbol found for: {args.target}")
        return 1
    print(f"Seeds: {', '.join(seeds)}")
    print(f"Production blast radius ({len(prod)} files):")
    for f, d in prod.items():
        print(f"  [depth {d}] {f} ({nodes[f]['loc']} LOC)")
    print(f"Tests to run ({len(tests)} files):")
    for t in tests:
        print(f"  {t}")
    if not tests:
        print("  (none detected via static imports — honesty floor: dynamic or integration tests may still apply)")
    return 0


def cmd_tests(root: Path, args: argparse.Namespace) -> int:
    conn, _ = gc.sync_index(root)
    nodes, _, rev = gc.load_graph(conn)
    git_args = ["diff", "--name-only", "--staged"] if args.staged else ["diff", "--name-only", args.base]
    changed = [l.strip() for l in (gc.run_git(root, git_args) or "").splitlines() if l.strip() and l.strip() in nodes]
    if not changed:
        print("No changed tracked files detected.")
        return 0
    all_tests: set[str] = set()
    uncovered: list[str] = []
    for f in changed:
        if nodes[f]["is_test"]:
            all_tests.add(f)
            continue
        _, _, tests = gc.compute_blast(f, nodes, rev, conn, max_depth=6)
        (all_tests.update(tests) if tests else uncovered.append(f))
    print(f"Changed files ({len(changed)}): {', '.join(changed)}")
    print(f"Recommended tests ({len(all_tests)}):")
    for t in sorted(all_tests):
        print(f"  {t}")
    if uncovered:
        print(f"Uncovered by static import graph ({len(uncovered)} — verify manually):")
        for u in uncovered:
            print(f"  {u}")
    return 0


def cmd_symbol(root: Path, args: argparse.Namespace) -> int:
    conn, _ = gc.sync_index(root)
    nodes, _, rev = gc.load_graph(conn)
    rows = conn.execute(
        "SELECT file, name, kind, line, end_line, signature FROM symbols WHERE name = ? OR name LIKE ? ORDER BY file, line",
        (args.name, f"%.{args.name}"),
    ).fetchall() or conn.execute(
        "SELECT file, name, kind, line, end_line, signature FROM symbols WHERE name LIKE ? ORDER BY file, line LIMIT 20",
        (f"%{args.name}%",),
    ).fetchall()
    if not rows:
        print(f"Symbol not found: {args.name}")
        return 1
    print(f"Definitions ({len(rows)}):")
    def_files = {r[0] for r in rows}
    for f, _, kind, ln, end_ln, sig in rows:
        print(f"  {f}:{ln}-{end_ln} [{kind}] {sig}")
    base_name = args.name.split(".")[-1]
    callers = [
        (f, "EXTRACTED" if any(src == f for df in def_files for src, _ in rev.get(df, [])) else "INFERRED")
        for f, n in nodes.items()
        if f not in def_files and base_name in n["calls"]
    ]
    print(f"Callers ({len(callers)}):")
    for f, conf in sorted(callers)[:25]:
        print(f"  [{conf}] {f}")
    return 0


def cmd_path(root: Path, args: argparse.Namespace) -> int:
    conn, _ = gc.sync_index(root)
    nodes, adj, _ = gc.load_graph(conn)

    def resolve(q: str) -> str | None:
        qn = q.replace("\\", "/")
        if qn in nodes:
            return qn
        for p in sorted(nodes):
            if p.endswith(qn) or qn in p:
                return p
        row = conn.execute("SELECT file FROM symbols WHERE name = ? LIMIT 1", (q,)).fetchone()
        return row[0] if row else None

    src, dst = resolve(args.src), resolve(args.dst)
    if not src or not dst:
        print(f"Could not resolve nodes: src={src}, dst={dst}")
        return 1
    q = collections.deque([(src, [(src, "START")])])
    seen = {src}
    while q:
        cur, trail = q.popleft()
        if cur == dst:
            print(f"Shortest path ({len(trail) - 1} hops):")
            for node, conf in trail:
                print(f"  {'' if conf == 'START' else f' --[{conf}]--> '}{node}")
            return 0
        for nxt, conf in adj.get(cur, []):
            if nxt not in seen:
                seen.add(nxt)
                q.append((nxt, trail + [(nxt, conf)]))
    print(f"No directed dependency path from {src} to {dst}.")
    return 1


def cmd_for(root: Path, args: argparse.Namespace) -> int:
    conn, _ = gc.sync_index(root)
    nodes, adj, rev = gc.filter_graph_scope(*gc.load_graph(conn), args.scope)
    pr = gc.compute_pagerank(nodes, adj)
    terms = [t.lower() for t in re.findall(r"[A-Za-z0-9_]+", args.query) if len(t) >= 2]
    if not terms:
        print("Provide a non-empty query.")
        return 1

    syms_by_file: dict[str, list[tuple[str, str, int, str]]] = collections.defaultdict(list)
    for f, nm, kd, ln, sig in conn.execute("SELECT file, name, kind, line, signature FROM symbols"):
        syms_by_file[f].append((nm, kd, ln, sig))

    scores: dict[str, float] = {}
    for f in nodes:
        s = pr.get(f, 0.0) * 2.0
        fl = f.lower()
        for t in terms:
            if t in fl:
                s += 5.0
            for nm, _, _, _ in syms_by_file.get(f, []):
                s += 8.0 if t == nm.lower() else (3.0 if t in nm.lower() else 0.0)
        if s > pr.get(f, 0.0) * 2.0:
            scores[f] = s

    if len(scores) < 3:
        for f in nodes:
            if f in scores:
                continue
            try:
                txt = (root / f).read_text(encoding="utf-8", errors="replace").lower()
            except OSError:
                continue
            hits = sum(1 for t in terms if t in txt)
            if hits > 0:
                scores[f] = hits * 1.5 + pr.get(f, 0.0) * 2.0

    for seed in sorted(scores, key=lambda k: -scores[k])[:8]:
        for nb, _ in adj.get(seed, []) + rev.get(seed, []):
            scores[nb] = max(scores.get(nb, 0.0), scores[seed] * 0.35)

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    used = 0
    print(f"# Context slice for: {args.query!r} (budget ~{args.budget} chars)")
    for f, sc in ranked:
        n = nodes[f]
        block_lines = [f"\n## {f} ({n['loc']} LOC, {n['lang']}, score={sc:.1f})"]
        for _, kd, ln, sig in syms_by_file.get(f, [])[:12]:
            block_lines.append(f"  L{ln}: [{kd}] {sig}")
        outs = [d for d, _ in adj.get(f, [])[:6]]
        ins = [s for s, _ in rev.get(f, [])[:6]]
        if outs:
            block_lines.append(f"  imports -> {', '.join(outs)}")
        if ins:
            block_lines.append(f"  used_by <- {', '.join(ins)}")
        block = "\n".join(block_lines)
        if used + len(block) > args.budget and used > 0:
            print(f"\n... (truncated at {used} chars; {len(ranked)} total matching files)")
            break
        print(block)
        used += len(block)
    return 0


def cmd_hotspots(root: Path, args: argparse.Namespace) -> int:
    conn, _ = gc.sync_index(root)
    nodes, _, rev = gc.filter_graph_scope(*gc.load_graph(conn), args.scope)
    churn = gc.compute_git_churn(root, commits=args.commits)
    rows = [
        ((churn.get(p, 0) + 0.5) * (1 + len(rev.get(p, []))) * math.log2(2 + n["loc"]), p, churn.get(p, 0), len(rev.get(p, [])), n["loc"])
        for p, n in nodes.items()
        if not n["is_test"] and n["lang"] not in gc.NON_CODE_LANGS
    ]
    print(f"Top {args.limit} Hotspots (last {args.commits} commits):")
    for score, p, c, fin, loc in sorted(rows, reverse=True)[: args.limit]:
        print(f"  {score:7.1f} | {p} ({loc} LOC, {c} commits, fan-in {fin})")
    return 0


def cmd_install_hooks(root: Path, args: argparse.Namespace) -> int:
    git_dir = root / ".git"
    if not git_dir.is_dir():
        print("Not a git repository; cannot install hooks.")
        return 1
    hooks_dir = git_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-commit"
    scripts_dir = Path(__file__).resolve().parent.as_posix()
    marker = "# duty repo-map + choices auto-update"
    snippet = (
        f"\n{marker}\n"
        f"python \"{scripts_dir}/repo-map.py\" build && python \"{scripts_dir}/choices.py\" build && git add docs/map.txt docs/choices.txt\n"
    )
    if hook_path.is_file():
        existing = hook_path.read_text(encoding="utf-8", errors="replace")
        if marker not in existing:
            hook_path.write_text(existing.rstrip() + "\n" + snippet, encoding="utf-8", newline="\n")
            print(f"Appended hook to {hook_path}")
        else:
            print(f"Hook already present in {hook_path}")
    else:
        hook_path.write_text("#!/bin/sh\nset -e\n" + snippet, encoding="utf-8", newline="\n")
        try:
            hook_path.chmod(hook_path.stat().st_mode | stat.S_IEXEC)
        except OSError:
            pass
        print(f"Created {hook_path}")

    if args.ci:
        wf_dir = root / ".github" / "workflows"
        wf_dir.mkdir(parents=True, exist_ok=True)
        wf_path = wf_dir / "duty-artifacts.yml"
        wf_path.write_text(
            """name: Verify Map, Choices & Doctor
on:
  pull_request:
  push:
    branches: [main]

jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Check map.txt and choices.txt freshness
        run: |
          python scripts/repo-map.py check
          python scripts/choices.py check
      - name: Run Duty doctor
        run: python scripts/doctor.py
""",
            encoding="utf-8",
            newline="\n",
        )
        print(f"Wrote CI workflow: {wf_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="repo-map.py", description="Pure codebase architecture map & graph CLI")
    ap.add_argument("--root", default=".", help="Repository root directory (default: .)")
    ap.add_argument("--scope", default=None, help="Optional subdirectory prefix to scope queries (for, hotspots)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_b = sub.add_parser("build", help="Build/update docs/map.txt and graph cache")
    p_b.add_argument("--out", default="docs/map.txt")
    p_b.add_argument("--max-files", type=int, default=40)

    p_c = sub.add_parser("check", help="Exit 1 if docs/map.txt is stale")
    p_c.add_argument("--out", default="docs/map.txt")
    p_c.add_argument("--max-files", type=int, default=40)

    p_f = sub.add_parser("for", help="Token-budgeted ranked subgraph for a task/query")
    p_f.add_argument("query")
    p_f.add_argument("--budget", type=int, default=4000)

    p_bl = sub.add_parser("blast", help="Transitive blast radius + affected tests")
    p_bl.add_argument("target")
    p_bl.add_argument("--depth", type=int, default=6)

    p_t = sub.add_parser("tests", help="Tests to run for current git diff")
    p_t.add_argument("--staged", action="store_true")
    p_t.add_argument("--base", default="HEAD")

    p_s = sub.add_parser("symbol", help="Find symbol definitions and callers")
    p_s.add_argument("name")

    p_p = sub.add_parser("path", help="Shortest dependency path between two files/symbols")
    p_p.add_argument("src")
    p_p.add_argument("dst")

    p_h = sub.add_parser("hotspots", help="Git churn x fan-in x LOC hotspots")
    p_h.add_argument("--limit", type=int, default=15)
    p_h.add_argument("--commits", type=int, default=200)

    p_hk = sub.add_parser("install-hooks", help="Install pre-commit auto-update hook (+ optional CI)")
    p_hk.add_argument("--ci", action="store_true")

    args = ap.parse_args(argv)
    root = gc.resolve_root(args.root)
    return {
        "build": cmd_build, "check": cmd_check, "for": cmd_for, "blast": cmd_blast,
        "tests": cmd_tests, "symbol": cmd_symbol, "path": cmd_path,
        "hotspots": cmd_hotspots, "install-hooks": cmd_install_hooks,
    }[args.cmd](root, args)


if __name__ == "__main__":
    raise SystemExit(main())
