#!/usr/bin/env python3
"""
choices.py — Pure code-verified stack, hand-rolled split, & dependency audit CLI.
Definitive stack decisions & checklists live in docs/plan.txt; choices.py reads
actual code/manifests (and references docs/plan.txt if present) without duplicating intent.

Commands:
  build [--out docs/choices.txt]            Build/update docs/choices.txt
  check [--out docs/choices.txt]            Exit 1 if docs/choices.txt is stale (CI gate)
  refactor --from OLD [--route A=B ...]     Snapshot old repo into docs/refactor.txt (+ routes)
"""

from __future__ import annotations

import argparse
import collections
import importlib.util
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import graph_core as gc  # noqa: E402

REFACTOR_START = "<!-- duty:refactor:start -->"
REFACTOR_END = "<!-- duty:refactor:end -->"


def summarize_plan_choices(plan_path: Path) -> list[str]:
    """Read-only summary of component names locked in docs/plan.txt (if present)."""
    if not plan_path.is_file():
        return []
    text = plan_path.read_text(encoding="utf-8", errors="replace")
    components: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^\|\s*\*\*([^*|]+)\*\*\s*\|", line.strip())
        if m and m.group(1).strip().lower() not in {"component", "subsystem", "language", "package"}:
            components.append(m.group(1).strip())
    return components


def _collect_audit_values(
    root: Path,
    conn: sqlite3.Connection,
    manifest_deps: dict[str, dict[str, Any]],
) -> dict[str, str]:
    nodes, _, _ = gc.load_graph(conn)

    dep_importers: dict[str, list[str]] = collections.defaultdict(list)
    cdns: dict[str, list[str]] = collections.defaultdict(list)
    dockers: dict[str, list[str]] = collections.defaultdict(list)
    unresolved_all: list[tuple[str, str]] = []

    for p, n in sorted(nodes.items()):
        for d in n["external_deps"]:
            if d.startswith("cdn:"):
                cdns[d[4:]].append(p)
            elif d.startswith("docker:"):
                dockers[d[7:]].append(p)
            else:
                dep_importers[d].append(p)
        for u in n["unresolved"]:
            unresolved_all.append((p, u))

    # 1. Subsystem split table (straight padded pipes)
    groups: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for path in sorted(nodes):
        groups[path.split("/")[0] if "/" in path else "(root)"].append(nodes[path])
    split_rows: list[list[str]] = []
    for grp, items in sorted(groups.items(), key=lambda kv: (-sum(i["loc"] for i in kv[1] if i["lang"] not in gc.NON_CODE_LANGS), kv[0])):
        code_items = [i for i in items if i["lang"] not in gc.NON_CODE_LANGS]
        g_loc = sum(i["loc"] for i in code_items)
        hr = sum(i["loc"] for i in code_items if i["tag"] == "HAND-ROLLED")
        hy = sum(i["loc"] for i in code_items if i["tag"] == "HYBRID")
        ve = sum(i["loc"] for i in code_items if i["tag"] in ("VENDORED", "GENERATED"))
        tot_loc = sum(i["loc"] for i in items)
        split = (
            f"{round(100*hr/g_loc)}% / {round(100*hy/g_loc)}% / {round(100*ve/g_loc)}%"
            if g_loc
            else ("empty" if tot_loc == 0 else "non-code")
        )
        dep_counts: collections.Counter[str] = collections.Counter()
        for i in items:
            for d in i["external_deps"]:
                dep_counts[d] += 1
        top_deps = ", ".join(k for k, _ in dep_counts.most_common(4)) or "none"
        split_rows.append([f"`{grp}`", str(len(items)), f"{g_loc:,}", split, top_deps])
    split_table = gc.format_table(
        ["Subsystem", "Files", "LOC", "Hand / Hyb / Vend", "Top External Deps"],
        split_rows,
        ["l", "r", "r", "r", "l"],
        max_widths=[None, None, None, None, 44],
    )

    # 2. Pure hand-rolled seams
    sub_code: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for p, n in nodes.items():
        if n["lang"] in gc.NON_CODE_LANGS:
            continue
        parts = p.split("/")
        key = "/".join(parts[:2]) if len(parts) > 2 else (parts[0] if len(parts) > 1 else "(root)")
        sub_code[key].append(n)
    hand_only = [
        (k, len(v), sum(x["loc"] for x in v))
        for k, v in sorted(sub_code.items())
        if all(x["tag"] == "HAND-ROLLED" for x in v) and sum(x["loc"] for x in v) > 0
    ]
    pure_hand = ", ".join(f"`{k}` ({cnt}f, {loc:,} LOC)" for k, cnt, loc in sorted(hand_only, key=lambda x: (-x[2], x[0]))[:15]) or "None."

    # 3. Active dependencies
    used_rows: list[tuple[str, str, int, str]] = []
    undeclared: list[tuple[str, int]] = []
    seen_norm: set[str] = set()
    for pkg, importers in sorted(dep_importers.items()):
        norm = pkg.lower().replace("-", "_") if not pkg.startswith("@") else pkg.lower()
        seen_norm.add(norm)
        m_info = manifest_deps.get(norm)
        if m_info:
            used_rows.append((pkg, m_info["version"], len(importers), Path(m_info["manifests"][0]).name))
        else:
            undeclared.append((pkg, len(importers)))
    dep_table_rows = [
        [f"`{pkg}`", f"`{ver}`", str(cnt), f"`{man}`"]
        for pkg, ver, cnt, man in sorted(used_rows, key=lambda r: (-r[2], r[0].lower()))
    ]
    dep_table = gc.format_table(["Package", "Version", "Files", "Manifest"], dep_table_rows, ["l", "l", "r", "l"])

    # 4. Honesty audit
    declared_by_manifest: dict[str, list[str]] = collections.defaultdict(list)
    seen_entries: set[int] = set()
    for norm, m_info in sorted(manifest_deps.items()):
        if id(m_info) in seen_entries:
            continue
        seen_entries.add(id(m_info))
        raw = m_info["raw"]
        alias = gc.PY_IMPORT_ALIASES.get(raw.lower())
        if norm in seen_norm or (alias and alias in seen_norm):
            continue
        declared_by_manifest[m_info["manifests"][0]].append(raw)

    audit_lines: list[str] = []
    if undeclared:
        items_str = ", ".join(f"`{p}` ({c}f)" for p, c in sorted(undeclared, key=lambda x: (-x[1], x[0].lower())))
        audit_lines.append(f"- **Undeclared imports** ({len(undeclared)}): {items_str}")
    if declared_by_manifest:
        total_decl = sum(len(v) for v in declared_by_manifest.values())
        audit_lines.append(f"- **Declared-only / transitive / CLI** ({total_decl} across {len(declared_by_manifest)} manifest(s)):")
        for man, pkgs in sorted(declared_by_manifest.items()):
            audit_lines.append(f"  - `{man}` ({len(pkgs)}): {', '.join(f'`{p}`' for p in sorted(pkgs))}")
    if cdns:
        audit_lines.append(f"- **External CDNs** ({len(cdns)}): {', '.join(f'`{h}` ({len(fs)}f)' for h, fs in sorted(cdns.items()))}")
    if dockers:
        audit_lines.append(f"- **Docker base images** ({len(dockers)}): {', '.join(f'`{img}`' for img in sorted(dockers))}")
    if unresolved_all:
        sample = ", ".join(f"`{p}`->`{u}`" for p, u in unresolved_all[:15])
        extra = f" (+{len(unresolved_all) - 15} more)" if len(unresolved_all) > 15 else ""
        audit_lines.append(f"- **Unresolved imports** ({len(unresolved_all)}): {sample}{extra}")
    if not audit_lines:
        audit_lines.append("- Clean: every manifest entry is imported and every import resolved.")

    return {
        "repo_name": root.name,
        "subsystem_split_table": split_table,
        "pure_hand_rolled": pure_hand,
        "active_dep_count": str(len(used_rows)),
        "active_dep_table": dep_table,
        "honesty_audit": "\n".join(audit_lines),
    }


def render_choices(
    root: Path,
    conn: sqlite3.Connection,
    manifest_deps: dict[str, dict[str, Any]],
    plan_path: Path | None = None,
) -> str:
    vals = _collect_audit_values(root, conn, manifest_deps)
    if plan_path and plan_path.is_file():
        planned = summarize_plan_choices(plan_path)
        plan_note = f" ({len(planned)} planned component(s): {', '.join(f'`{c}`' for c in planned[:10])})" if planned else ""
        vals["plan_banner"] = f"> **Plan source of truth**: `docs/plan.txt`{plan_note}\n"
    else:
        vals["plan_banner"] = ""
    return gc.render_format("choices.txt", vals)


def _build_legacy_tree(nodes: dict[str, dict[str, Any]], routes: dict[str, str]) -> str:
    """Render a compact, pastchoices-style recursive folder tree showing LOC, lang, tag, and deps per folder."""
    groups: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for path in sorted(nodes):
        groups[path.split("/")[0] if "/" in path else "(root)"].append(nodes[path])

    def summarize_folder(dnode: dict[str, Any]) -> str:
        langs = collections.Counter(f["lang"] for f in dnode["all_files"] if f["lang"] not in gc.NON_CODE_LANGS)
        lang_str = "/".join(k for k, _ in langs.most_common(2)) or "Non-Code"
        deps = collections.Counter(
            d for f in dnode["all_files"] for d in f["external_deps"] if not d.startswith("docker:")
        )
        tags = {f["tag"] for f in dnode["all_files"] if f["lang"] not in gc.NON_CODE_LANGS}
        if "HYBRID" in tags or deps:
            tag = "HYBRID"
        elif tags == {"VENDORED"}:
            tag = "VENDORED"
        elif tags == {"GENERATED"}:
            tag = "GENERATED"
        else:
            tag = "HAND-ROLLED"
        dep_str = f" — deps: {', '.join(k for k, _ in deps.most_common(5))}" if deps else ""
        return f"[{lang_str}] | [{tag}]{dep_str}"

    def render_dir(dnode: dict[str, Any], prefix: str, out: list[str], depth: int = 0) -> None:
        subdirs = sorted(dnode["dirs"].items())
        for idx_d, (dname, child) in enumerate(subdirs):
            is_last = idx_d == len(subdirs) - 1
            branch = "└── " if is_last else "├── "
            child_prefix = prefix + ("    " if is_last else "│   ")
            # Leaf directory or max depth 3: print full summary on one legible line
            if not child["dirs"] or depth >= 2:
                summary = summarize_folder(child)
                out.append(f"{prefix}{branch}`{dname}/` ({child['count']}f, {child['code_loc']:,} LOC) — {summary}")
            else:
                out.append(f"{prefix}{branch}`{dname}/` ({child['count']}f, {child['code_loc']:,} LOC)")
                render_dir(child, child_prefix, out, depth + 1)

    lines: list[str] = []
    for grp, items in sorted(groups.items(), key=lambda kv: (-sum(i["loc"] for i in kv[1] if i["lang"] not in gc.NON_CODE_LANGS), kv[0])):
        code_loc = sum(i["loc"] for i in items if i["lang"] not in gc.NON_CODE_LANGS)
        target = f" -> `{routes[grp]}`" if grp in routes else ""
        lines.append(f"### `{grp}`{target} ({len(items)} files, {code_loc:,} code LOC)")
        root_node: dict[str, Any] = {"dirs": {}, "all_files": [], "count": 0, "code_loc": 0}
        for it in items:
            parts = it["path"].split("/")
            rel_parts = parts[1:] if grp != "(root)" else parts
            it_code = it["loc"] if it["lang"] not in gc.NON_CODE_LANGS else 0
            cur = root_node
            cur["count"] += 1
            cur["code_loc"] += it_code
            cur["all_files"].append(it)
            for seg in rel_parts[:-1]:
                nxt = cur["dirs"].setdefault(seg, {"dirs": {}, "all_files": [], "count": 0, "code_loc": 0})
                nxt["count"] += 1
                nxt["code_loc"] += it_code
                nxt["all_files"].append(it)
                cur = nxt
        if root_node["dirs"]:
            render_dir(root_node, "", lines, depth=0)
        else:
            lines.append(f"└── {summarize_folder(root_node)}")
        lines.append("")
    return "\n".join(lines).rstrip()


def render_refactor(
    old_root: Path,
    conn: sqlite3.Connection,
    manifest_deps: dict[str, dict[str, Any]],
    routes: dict[str, str],
    subsystems: list[str],
) -> str:
    nodes, _, _ = gc.load_graph(conn)
    vals = _collect_audit_values(old_root, conn, manifest_deps)
    route_rows = [
        [f"`{k}`", f"`{routes[k]}`" if k in routes else "*(unrouted)*"]
        for k in list(dict.fromkeys(list(routes.keys()) + subsystems))
    ]
    vals.update({
        "refactor_start": REFACTOR_START,
        "refactor_end": REFACTOR_END,
        "source_path": str(old_root),
        "route_table": gc.format_table(["Old Subsystem", "New Target"], route_rows, ["l", "l"]),
        "route_json": json.dumps({"source": str(old_root), "routes": routes}, indent=2),
        "legacy_tree": _build_legacy_tree(nodes, routes),
    })
    return gc.render_format("refactor.txt", vals)


def load_refactor_routes(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"<!-- duty:refactor:json\s*(.*?)\s*duty:refactor:end -->", text, re.S)
    if not m:
        return {}
    try:
        data = json.loads(m.group(1))
        return data.get("routes", {}) if isinstance(data, dict) else {}
    except (json.JSONDecodeError, ValueError):
        return {}


def cmd_build(root: Path, args: argparse.Namespace) -> int:
    out_norm = Path(args.out).as_posix()
    conn, stats = gc.sync_index(root, exclude_paths={out_norm})
    out_path = root / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_choices(root, conn, stats["manifest_deps"], plan_path=root / "docs" / "plan.txt"), encoding="utf-8", newline="\n")
    print(f"Wrote {out_path} ({stats['total_files']} files, {stats['reparsed']} reparsed, {stats['deleted']} removed)")
    return 0


def cmd_check(root: Path, args: argparse.Namespace) -> int:
    out_norm = Path(args.out).as_posix()
    conn, stats = gc.sync_index(root, exclude_paths={out_norm})
    out_path = root / args.out
    expected = render_choices(root, conn, stats["manifest_deps"], plan_path=root / "docs" / "plan.txt")
    if not out_path.is_file() or out_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n") != expected:
        print(f"STALE: {out_path} is out of date with HEAD. Run `choices.py build`.")
        return 1
    print(f"OK: {out_path} is up to date.")
    return 0


def cmd_refactor(root: Path, args: argparse.Namespace) -> int:
    old_root = Path(args.source).resolve()
    if not old_root.is_dir():
        print(f"Source directory not found: {old_root}", file=sys.stderr)
        return 1

    out_path = root / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)

    git_dir = root / ".git"
    old_db = (git_dir / "repo-map-old.db") if git_dir.is_dir() else (root / ".repo-map-old.db")
    conn, stats = gc.sync_index(old_root, db_path=old_db)
    nodes, _, _ = gc.load_graph(conn)
    subsystems = sorted({p.split("/")[0] if "/" in p else "(root)" for p in nodes})

    routes = load_refactor_routes(out_path)
    for spec in args.route or []:
        if "=" not in spec:
            print(f"Invalid --route '{spec}': expected OLD=NEW", file=sys.stderr)
            return 1
        old_k, new_v = spec.split("=", 1)
        routes[old_k.strip()] = new_v.strip()

    out_path.write_text(
        render_refactor(old_root, conn, stats["manifest_deps"], routes, subsystems),
        encoding="utf-8",
        newline="\n",
    )
    msg = f"Wrote {out_path} from {old_root} ({stats['total_files']} files, {len(routes)} route(s))"

    if args.with_map:
        rm_path = Path(__file__).resolve().parent / "repo-map.py"
        spec_mod = importlib.util.spec_from_file_location("repo_map_cli", str(rm_path))
        if spec_mod and spec_mod.loader:
            rm_mod = importlib.util.module_from_spec(spec_mod)
            spec_mod.loader.exec_module(rm_mod)
            map_out = root / args.map_out
            map_out.parent.mkdir(parents=True, exist_ok=True)
            map_out.write_text(rm_mod.render_map(old_root, conn, map_out), encoding="utf-8", newline="\n")
            msg += f" + {map_out}"

    print(msg)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="choices.py", description="Code-verified dependency & hand-rolled audit CLI")
    ap.add_argument("--root", default=".", help="Repository root directory (default: .)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_b = sub.add_parser("build", help="Build/update docs/choices.txt")
    p_b.add_argument("--out", default="docs/choices.txt")

    p_c = sub.add_parser("check", help="Exit 1 if docs/choices.txt is stale")
    p_c.add_argument("--out", default="docs/choices.txt")

    p_rf = sub.add_parser("refactor", help="Snapshot an older repo into docs/refactor.txt with old->new routing")
    p_rf.add_argument("--from", dest="source", required=True, help="Path to the older repo/folder (read-only)")
    p_rf.add_argument("--out", default="docs/refactor.txt")
    p_rf.add_argument("--route", action="append", default=[], help="Map old subsystem to new target (OLD=NEW, repeatable)")
    p_rf.add_argument("--with-map", action="store_true", help="Also snapshot old architecture into docs/oldmap.txt")
    p_rf.add_argument("--map-out", default="docs/oldmap.txt")

    args = ap.parse_args(argv)
    root = gc.resolve_root(args.root)
    return {"build": cmd_build, "check": cmd_check, "refactor": cmd_refactor}[args.cmd](root, args)


if __name__ == "__main__":
    raise SystemExit(main())
