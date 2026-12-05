#!/usr/bin/env python3
"""
doctor.py — Deterministic Duty codebase health & rubric grader (0-30 defect rubric).
Imports shared parsing, SQLite cache, and graph primitives from graph_core.py.

Rubric (0 = pristine, 30 = severe tech debt; 6 categories x 5 pts):
  A. Architecture & Coupling   (#8, #9, Flat Layout & Sizing)
  B. Dead Code & Dep Hygiene   (#4, #5)
  C. Complexity & Data Shapes  (#6, #7, #10)
  D. Safety & Portability      (#12, #13, #14, #16)
  E. Delivery & Hygiene        (#17, #25, #26)
  F. Testability & Hotspots    (#18, #24)

Usage:
  doctor.py [--root .] [--strict] [--json] [--max-findings 35]
"""

from __future__ import annotations

import argparse
import ast
import collections
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import graph_core as gc  # noqa: E402

SECRET_RE = re.compile(
    r"""(?x)
    (AKIA[0-9A-Z]{16})|
    (gh[pousr]_[A-Za-z0-9_]{30,})|
    (sk-(?:proj-|ant-)?[A-Za-z0-9_-]{24,})|
    (-----BEGIN\ (?:RSA|EC|OPENSSH|DSA)\ PRIVATE\ KEY-----)|
    ((?:api[_-]?key|secret[_-]?key|auth[_-]?token|password)\s*[:=]\s*['"][A-Za-z0-9+/=_-]{16,}['"])
    """
)
HARDCODED_USER_PATH_RE = re.compile(r"""(?:[A-Za-z]:\\Users\\[^\\\s'"]+\\|/Users/[^/\s'"]+/|/home/[^/\s'"]+/)""")
DEBUG_TAG_RE = re.compile(r"\[DEBUG-[A-Za-z0-9_-]+\]")
STUB_LINE_RE = re.compile(r"\b(?:NotImplementedError|unimplemented!\(\)|todo!\(\)|FIXME\b|XXX\b)")
TODO_COMMENT_RE = re.compile(r"(?:#|//)\s*TODO\b")
EMPTY_CATCH_RE = re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{\s*\}")
HTTP_CALL_RE = re.compile(r"\b(?:requests|httpx)\.(?:get|post|put|patch|delete|head|request)\s*\(([^)]*)\)")
FLAKY_SLEEP_RE = re.compile(r"\b(?:time\.sleep|Thread\.sleep|Future\.delayed)\s*\(")

ENTRYPOINT_NAMES = {
    "main.py", "__main__.py", "__init__.py", "app.py", "server.py", "cli.py",
    "index.ts", "index.js", "index.tsx", "main.ts", "main.dart", "conftest.py",
    "manage.py", "wsgi.py", "asgi.py", "setup.py", "vite.config.ts",
}
TRANSIENT_NAMES = {".DS_Store", "Thumbs.db"}


def inspect_python_ast(rel: str, text: str, is_test: bool) -> dict[str, Any]:
    out: dict[str, Any] = {
        "max_nesting": 0, "complex_funcs": [], "long_params": [], "bool_soup": [],
        "passthroughs": [], "swallowed_excepts": [], "param_tuples": [], "stubs": [],
    }
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return out

    def max_depth(node: ast.AST, cur: int = 0) -> int:
        best = cur
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)):
                inc = 0 if (isinstance(node, ast.If) and child in node.orelse and len(node.orelse) == 1 and isinstance(child, ast.If)) else 1
                best = max(best, max_depth(child, cur + inc))
            else:
                best = max(best, max_depth(child, cur))
        return best

    def func_complexity(fn: ast.AST) -> int:
        c = 1
        for n in ast.walk(fn):
            if isinstance(n, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.AsyncWith)):
                c += 1
            elif isinstance(n, ast.BoolOp):
                c += max(0, len(n.values) - 1)
        return c

    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                if node.type is None or (isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")):
                    out["swallowed_excepts"].append(node.lineno)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out["max_nesting"] = max(out["max_nesting"], max_depth(node, 0))
            if not is_test:
                cplx = func_complexity(node)
                if cplx > 20:
                    out["complex_funcs"].append((node.name, node.lineno, cplx))
                all_params = [a.arg for a in node.args.args if a.arg not in ("self", "cls")] + [a.arg for a in node.args.kwonlyargs]
                if len(all_params) > 6:
                    out["long_params"].append((node.name, node.lineno, len(all_params)))
                if len(all_params) >= 3:
                    out["param_tuples"].append((rel, node.name, node.lineno, tuple(sorted(all_params))))
                bool_cnt = sum(
                    1 for dv in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]
                    if isinstance(dv, ast.Constant) and isinstance(dv.value, bool)
                )
                if bool_cnt >= 2:
                    out["bool_soup"].append((node.name, node.lineno, bool_cnt))
                body = [b for b in node.body if not (isinstance(b, ast.Expr) and isinstance(b.value, ast.Constant) and isinstance(b.value.value, str))]
                if len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Call):
                    if not node.name.startswith("_") and not node.decorator_list:
                        out["passthroughs"].append((node.name, node.lineno))
                for b in body:
                    if isinstance(b, ast.Raise) and isinstance(b.exc, ast.Call) and isinstance(b.exc.func, ast.Name) and b.exc.func.id == "NotImplementedError":
                        out["stubs"].append((node.name, b.lineno))
    return out


def run_doctor(root: Path, max_findings: int = 35, scope: str | None = None) -> dict[str, Any]:
    conn, stats = gc.sync_index(root)
    nodes, adj, rev = gc.filter_graph_scope(*gc.load_graph(conn), scope)
    pr = gc.compute_pagerank(nodes, adj)
    cycles = gc.detect_cycles(nodes, adj, max_cycles=15)
    manifest_deps = stats["manifest_deps"]

    findings: dict[str, list[dict[str, Any]]] = {k: [] for k in ("A", "B", "C", "D", "E", "F")}

    def add(cat: str, code: str, path: str, line: int, msg: str, weight: int = 1) -> None:
        findings[cat].append({"cat": cat, "code": code, "path": path, "line": line, "msg": msg, "weight": weight})

    code_nodes = {p: n for p, n in nodes.items() if n["lang"] not in gc.NON_CODE_LANGS}
    prod_code = {p: n for p, n in code_nodes.items() if not n["is_test"] and n["tag"] not in ("VENDORED", "GENERATED")}

    # A: Architecture & Coupling
    for cyc in cycles:
        add("A", "IMPORT-CYCLE", cyc[0], 1, f"Circular import: {' -> '.join(cyc)}", weight=2)
    for p, n in sorted(prod_code.items()):
        if n["loc"] > 2000:
            add("A", "GOD-FILE", p, 1, f"{n['loc']:,} LOC exceeds 2,000 LOC soft cap", weight=2)
        depth = len(Path(p).parts) - 1
        if depth > 4:
            add("A", "DEEP-DIR", p, 1, f"Directory depth {depth} (>4 levels)", weight=1)

    # B: Dead Code & Dependency Hygiene
    dep_importers: dict[str, int] = collections.Counter()
    for n in nodes.values():
        for d in n["external_deps"]:
            if not d.startswith(("cdn:", "docker:")):
                dep_importers[d] += 1
    if manifest_deps:
        for pkg, cnt in sorted(dep_importers.items(), key=lambda x: (-x[1], x[0])):
            norm = pkg.lower().replace("-", "_") if not pkg.startswith("@") else pkg.lower()
            if norm not in manifest_deps and not pkg.startswith("$"):
                add("B", "UNDECLARED-DEP", "(manifests)", 1, f"`{pkg}` imported by {cnt} file(s) but missing from manifests", weight=1)

    seen_m: set[int] = set()
    for m_info in manifest_deps.values():
        if id(m_info) in seen_m:
            continue
        seen_m.add(id(m_info))
        if m_info["version"] in ("*", "latest", "any"):
            add("B", "UNPINNED-DEP", m_info["manifests"][0], 1, f"`{m_info['raw']}` has unpinned version `{m_info['version']}`", weight=1)

    orphan_count = 0
    for p, n in sorted(prod_code.items()):
        if n["lang"] in ("HTML", "CSS", "SQL", "Shell", "Dockerfile", "Makefile", "YAML/TOML", "CMake"):
            continue
        fname = Path(p).name
        if fname in ENTRYPOINT_NAMES or fname.startswith(("test_", "run_")):
            continue
        if len(rev.get(p, [])) == 0 and n["loc"] >= 40:
            try:
                src_head = (root / p).read_text(encoding="utf-8", errors="replace")
            except OSError:
                src_head = ""
            if src_head.startswith("#!") or 'if __name__ == "__main__"' in src_head or "if __name__ == '__main__'" in src_head:
                continue
            orphan_count += 1
            if orphan_count <= 8:
                add("B", "ORPHAN-FILE", p, 1, f"0 static importers ({n['loc']} LOC) — verify entrypoint or dead code", weight=1)

    # C, D, E: File-Level AST & Pattern Scans
    param_clumps: dict[tuple[str, ...], list[tuple[str, str, int]]] = collections.defaultdict(list)
    for p, n in sorted(code_nodes.items()):
        if n["tag"] in ("VENDORED", "GENERATED"):
            continue
        try:
            text = (root / p).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        is_test = n["is_test"]

        if n["lang"] == "Python":
            py = inspect_python_ast(p, text, is_test)
            if py["max_nesting"] > 5 and not is_test:
                add("C", "DEEP-NESTING", p, 1, f"Control-flow nesting depth {py['max_nesting']} (>5)", weight=1)
            for fn, ln, cplx in py["complex_funcs"][:3]:
                add("C", "HIGH-COMPLEXITY", p, ln, f"`{fn}` cyclomatic complexity {cplx} (>20)", weight=1)
            for fn, ln, cnt in py["long_params"][:3]:
                add("C", "LONG-PARAMS", p, ln, f"`{fn}` takes {cnt} parameters (>6)", weight=1)
            for fn, ln, cnt in py["bool_soup"][:2]:
                add("C", "BOOL-FLAG-SOUP", p, ln, f"`{fn}` has {cnt} boolean mode flags", weight=1)
            for ln in py["swallowed_excepts"][:3]:
                add("D", "SWALLOWED-ERROR", p, ln, "Bare/broad `except: pass` swallows failure", weight=2)
            for fn, ln in py["stubs"][:3]:
                add("E", "STUB-NOT-IMPL", p, ln, f"`{fn}` raises NotImplementedError", weight=2)
            for _, fn, ln, ptup in py["param_tuples"]:
                param_clumps[ptup].append((p, fn, ln))
            if len(py["passthroughs"]) >= 4:
                add("A", "SHALLOW-WRAPPERS", p, py["passthroughs"][0][1], f"{len(py['passthroughs'])} single-call pass-through wrappers", weight=1)

        if n["lang"] == "Shell" and not is_test and n["loc"] >= 10:
            ext = Path(p).suffix.lower()
            if ext in (".sh", ".bash") and not re.search(r"set\s+-[a-zA-Z]*e", text):
                add("D", "SHELL-NO-FAILFAST", p, 1, "Shell script missing `set -e` fail-fast guard", weight=1)
            elif ext == ".ps1" and "$ErrorActionPreference" not in text:
                add("D", "PS1-NO-FAILFAST", p, 1, "PowerShell script missing `$ErrorActionPreference = 'Stop'`", weight=1)

        for idx, line in enumerate(text.splitlines(), 1):
            if not is_test and SECRET_RE.search(line) and not re.search(r"(?:example|dummy|placeholder|changeme|your[_-]|xxx|<|>)", line, re.I):
                add("D", "HARDCODED-SECRET", p, idx, "Potential hardcoded credential/token", weight=3)
            if not is_test and HARDCODED_USER_PATH_RE.search(line) and "re.compile" not in line:
                add("D", "HARDCODED-PATH", p, idx, "Machine-local absolute user path hurts portability", weight=1)
            if DEBUG_TAG_RE.search(line):
                add("E", "LEFTOVER-DEBUG", p, idx, "Leftover temporary `[DEBUG-*]` instrumentation", weight=2)
            if not is_test and (STUB_LINE_RE.search(line) or TODO_COMMENT_RE.search(line)):
                if n["lang"] != "Python" or "NotImplementedError" not in line:
                    add("E", "STUB-OR-TODO", p, idx, line.strip()[:72], weight=1)
            if not is_test and n["lang"] in ("JavaScript", "TypeScript", "Dart", "Java", "Kotlin", "C#") and EMPTY_CATCH_RE.search(line):
                add("D", "SWALLOWED-ERROR", p, idx, "Empty `catch {}` block swallows failure", weight=2)
            if not is_test and n["lang"] == "Python":
                hm = HTTP_CALL_RE.search(line)
                if hm and "timeout" not in hm.group(1):
                    add("D", "NO-HTTP-TIMEOUT", p, idx, "HTTP call missing explicit `timeout=`", weight=1)
            if is_test and FLAKY_SLEEP_RE.search(line):
                add("F", "FLAKY-SLEEP", p, idx, "Fixed `sleep()` inside test risks flakiness", weight=1)

    for ptup, locs in sorted(param_clumps.items()):
        if len(locs) >= 3:
            sample = ", ".join(f"{f}:{ln}" for f, _, ln in locs[:3])
            add("C", "DATA-CLUMP", locs[0][0], locs[0][2], f"Params ({', '.join(ptup[:5])}) repeated in {len(locs)} funcs ({sample})", weight=1)

    for p in sorted(nodes):
        nm = Path(p).name
        if nm in TRANSIENT_NAMES or nm.endswith((".tmp", ".bak")) or "__pycache__" in p:
            add("E", "TRACKED-TRANSIENT", p, 1, "Transient/artifact file tracked in repo", weight=2)

    # F: Testability & Hotspots
    top_hubs = sorted([(pr.get(p, 0.0), len(rev.get(p, [])), p) for p in prod_code if len(rev.get(p, [])) >= 3], reverse=True)[:10]
    for _, fin, hub in top_hubs:
        _, _, tests = gc.compute_blast(hub, nodes, rev, conn, max_depth=4)
        if not tests:
            add("F", "UNTESTED-HUB", hub, 1, f"High fan-in hub (fan-in {fin}) has 0 static covering tests", weight=2)

    cat_meta = {
        "A": "Architecture & Coupling (#8, #9, Layout)",
        "B": "Dead Code & Dep Hygiene (#4, #5)",
        "C": "Complexity & Data Shapes (#6, #7, #10)",
        "D": "Safety & Portability (#12, #13, #14, #16)",
        "E": "Delivery & Hygiene (#17, #25, #26)",
        "F": "Testability & Hotspots (#18, #24)",
    }
    cat_scores = {
        cat: (0 if not findings[cat] else min(5, max(1, round(math.log2(1 + sum(f["weight"] for f in findings[cat]))))))
        for cat in ("A", "B", "C", "D", "E", "F")
    }
    total = sum(cat_scores.values())
    verdict = "Clean" if total <= 5 else ("Watch" if total <= 12 else ("Tech Debt" if total <= 20 else "Critical"))
    all_findings = sorted(
        [f for cat in ("A", "B", "C", "D", "E", "F") for f in findings[cat]],
        key=lambda x: (-x["weight"], x["cat"], x["path"], x["line"]),
    )

    return {
        "root": str(root), "files_scanned": len(code_nodes),
        "total_score": total, "max_score": 30, "verdict": verdict,
        "categories": {
            cat: {"name": cat_meta[cat], "score": cat_scores[cat], "max": 5, "finding_count": len(findings[cat])}
            for cat in ("A", "B", "C", "D", "E", "F")
        },
        "findings": all_findings[:max_findings], "total_findings": len(all_findings),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="doctor.py", description="Deterministic Duty codebase health rubric (0-30)")
    ap.add_argument("--root", default=".", help="Repository root directory (default: .)")
    ap.add_argument("--scope", default=None, help="Optional subdirectory prefix to scope the check (e.g. LandingPage)")
    ap.add_argument("--strict", action="store_true", help="Exit 1 if score > 5 (non-Clean)")
    ap.add_argument("--json", action="store_true", help="Emit JSON report")
    ap.add_argument("--max-findings", type=int, default=35, help="Max findings to print")
    args = ap.parse_args(argv)

    root = gc.resolve_root(args.root)
    report = run_doctor(root, max_findings=args.max_findings, scope=args.scope)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        label = f"{root.name} [{args.scope}]" if args.scope else root.name
        print(f"{label}: {report['total_score']}/{report['max_score']} ({report['verdict']}) | {report['files_scanned']} code files | {report['total_findings']} finding(s)")
        for cat, info in report["categories"].items():
            print(f"  [{cat}] {info['score']}/{info['max']}  {info['name']} ({info['finding_count']} hits)")
        if report["findings"]:
            print("\nTop Findings:")
            for f in report["findings"]:
                print(f"  [{f['cat']}:{f['code']}] {f['path']}:{f['line']} — {f['msg']}")
            if report["total_findings"] > len(report["findings"]):
                print(f"  ... ({report['total_findings'] - len(report['findings'])} more; raise --max-findings or use --json)")

    return 1 if (args.strict and report["total_score"] > 5) else 0


if __name__ == "__main__":
    raise SystemExit(main())
