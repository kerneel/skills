#!/usr/bin/env python3
"""
graph_core.py — Shared zero-dependency codebase discovery, AST/lexer parsing,
manifest reading, incremental SQLite graph cache (.git/repo-map.db), and graph
analytics primitives imported by repo-map.py, choices.py, and doctor.py.
"""

from __future__ import annotations

import ast
import collections
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Optional tree-sitter accelerator (never required)
# ---------------------------------------------------------------------------
TS_AVAILABLE = False
_TS_GET_PARSER = None
try:
    from tree_sitter_language_pack import get_parser as _ts_get_parser  # type: ignore

    TS_AVAILABLE = True
    _TS_GET_PARSER = _ts_get_parser
except (ImportError, OSError):
    try:
        from tree_sitter_languages import get_parser as _ts_get_parser  # type: ignore

        TS_AVAILABLE = True
        _TS_GET_PARSER = _ts_get_parser
    except (ImportError, OSError):
        _TS_GET_PARSER = None

SCHEMA_VERSION = 2

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".venv", "venv", "env", ".env", "dist",
    "build", "out", "target", ".next", ".nuxt", ".dart_tool", ".gradle",
    ".idea", ".vscode", "Pods", "DerivedData", ".experiments", ".visual",
    "coverage", ".turbo", ".cache",
}

SKIP_FILES = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock",
    "poetry.lock", "Cargo.lock", "pubspec.lock", "Pipfile.lock", "uv.lock",
    "composer.lock", "Gemfile.lock", "map.txt", "choices.txt",
}

BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".psd",
    ".mp3", ".wav", ".ogg", ".flac", ".m4a", ".mp4", ".mov", ".avi", ".webm",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".wasm", ".onnx", ".pt", ".pth", ".bin", ".so", ".dll", ".dylib", ".exe",
    ".ttf", ".otf", ".woff", ".woff2", ".eot", ".sf2", ".mid", ".midi",
    ".sqlite", ".db", ".pyc", ".pyo", ".class", ".o", ".a", ".obj", ".lib",
}

EXT_LANG = {
    ".py": "Python", ".pyi": "Python",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".mts": "TypeScript", ".cts": "TypeScript",
    ".js": "JavaScript", ".jsx": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
    ".dart": "Dart",
    ".go": "Go",
    ".rs": "Rust",
    ".c": "C/C++", ".h": "C/C++", ".cc": "C/C++", ".cpp": "C/C++", ".cxx": "C/C++", ".hpp": "C/C++",
    ".java": "Java",
    ".kt": "Kotlin", ".kts": "Kotlin",
    ".swift": "Swift",
    ".rb": "Ruby",
    ".php": "PHP",
    ".cs": "C#",
    ".sql": "SQL",
    ".sh": "Shell", ".bash": "Shell", ".zsh": "Shell", ".ps1": "Shell", ".cmd": "Shell", ".bat": "Shell",
    ".html": "HTML", ".htm": "HTML",
    ".css": "CSS", ".scss": "CSS", ".less": "CSS",
    ".yaml": "YAML/TOML", ".yml": "YAML/TOML", ".toml": "YAML/TOML",
    ".json": "JSON", ".arb": "JSON",
    ".md": "Markdown", ".mdx": "Markdown",
    ".xml": "XML", ".svg": "XML", ".musicxml": "XML", ".mei": "XML", ".plist": "XML",
    ".txt": "Text",
    ".cmake": "CMake",
}

NON_CODE_LANGS = {"JSON", "Markdown", "XML", "Text", "Other"}

TS_LANG_MAP = {
    "TypeScript": "typescript", "JavaScript": "javascript", "Go": "go",
    "Rust": "rust", "Dart": "dart", "Java": "java", "Kotlin": "kotlin",
    "Swift": "swift", "C/C++": "cpp",
}

PY_STDLIB = getattr(sys, "stdlib_module_names", set()) | {
    "os", "sys", "re", "json", "math", "time", "datetime", "pathlib", "typing",
    "collections", "itertools", "functools", "subprocess", "argparse", "sqlite3",
    "hashlib", "base64", "io", "shutil", "tempfile", "unittest", "logging",
    "asyncio", "concurrent", "dataclasses", "enum", "abc", "copy", "csv",
    "http", "urllib", "socket", "ssl", "struct", "threading", "multiprocessing",
    "xml", "html", "email", "uuid", "random", "statistics", "decimal", "fractions",
    "inspect", "ast", "dis", "tokenize", "importlib", "pkgutil", "platform",
    "signal", "stat", "glob", "fnmatch", "textwrap", "string", "codecs", "zlib",
    "gzip", "tarfile", "zipfile", "contextlib", "warnings", "traceback", "errno",
    "__future__", "builtins",
}

NODE_STDLIB = {
    "assert", "async_hooks", "buffer", "child_process", "cluster", "crypto", "dgram",
    "diagnostics_channel", "dns", "events", "fs", "http", "http2", "https", "inspector",
    "module", "net", "os", "path", "perf_hooks", "process", "punycode", "querystring",
    "readline", "repl", "stream", "string_decoder", "timers", "tls", "trace_events",
    "tty", "url", "util", "v8", "vm", "wasi", "worker_threads", "zlib", "test",
}

CPP_STDLIB = {
    "algorithm", "any", "array", "atomic", "bitset", "cassert", "cctype", "cerrno",
    "chrono", "climits", "cmath", "complex", "condition_variable", "cstdarg",
    "cstddef", "cstdint", "cstdio", "cstdlib", "cstring", "ctime", "deque",
    "exception", "filesystem", "format", "forward_list", "fstream", "functional",
    "future", "initializer_list", "iomanip", "ios", "iosfwd", "iostream", "istream",
    "iterator", "limits", "list", "locale", "map", "memory", "mutex", "new",
    "numeric", "optional", "ostream", "queue", "random", "ranges", "ratio", "regex",
    "scoped_allocator", "set", "shared_mutex", "span", "sstream", "stack",
    "stdexcept", "streambuf", "string", "string_view", "strstream", "system_error",
    "thread", "tuple", "type_traits", "typeindex", "typeinfo", "unordered_map",
    "unordered_set", "utility", "valarray", "variant", "vector", "version",
}

PLATFORM_SDKS = {
    "std", "core", "alloc", "crate", "self", "super", "java", "javax", "android",
    "androidx", "kotlin", "kotlinx", "Foundation", "UIKit", "SwiftUI", "AppKit",
    "Cocoa", "AVFoundation", "CoreAudioKit", "CoreFoundation", "CoreGraphics",
    "CoreMIDI", "CoreServices", "CoreText", "Combine", "Dispatch", "Metal",
    "QuartzCore", "Security", "UserNotifications", "WebKit", "XCTest", "OSLog",
    "Flutter", "FlutterMacOS", "flutter_localizations", "System", "Windows",
}

SYS_HEADER_PREFIXES = ("windows", "win", "shlobj", "dwmapi", "commctrl", "gtk/", "glib", "gdk/", "gio/", "flutter/", "sys/", "arpa/", "netinet/", "unistd", "fcntl", "pthread", "signal", "errno", "stdio", "stdlib", "string", "stdint", "stdbool", "stddef", "math", "time", "limits", "ctype", "assert")
PY_IMPORT_ALIASES = {
    "pyyaml": "yaml",
    "pyjwt": "jwt",
    "pillow": "pil",
    "scikit-learn": "sklearn",
    "opencv-python": "cv2",
    "beautifulsoup4": "bs4",
    "python-dotenv": "dotenv",
    "python-multipart": "multipart",
    "psycopg2-binary": "psycopg2",
    "psycopg-binary": "psycopg",
}

TEST_PATTERNS = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs|evals)/|(_test\.|\.test\.|\.spec\.|^test_)",
    re.IGNORECASE,
)
VENDOR_PATTERNS = re.compile(
    r"(^|/)(vendor|vendored|third_party|3rdparty|extern|external)/|\.min\.(js|css)$",
    re.IGNORECASE,
)
GENERATED_PATTERNS = re.compile(
    r"(\.g\.dart|\.freezed\.dart|_pb2\.py|\.pb\.go|\.gen\.\w+|app_localizations.*\.dart)$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Git, Root & File Discovery
# ---------------------------------------------------------------------------
def run_git(root: Path, args: list[str]) -> str | None:
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if res.returncode == 0:
            return res.stdout
    except (subprocess.SubprocessError, OSError):
        return None


def detect_git_root(start: Path) -> Path | None:
    out = run_git(start, ["rev-parse", "--show-toplevel"])
    return Path(out.strip()) if out else None


def resolve_root(root_arg: str) -> Path:
    root = Path(root_arg).resolve()
    if root_arg == ".":
        git_root = detect_git_root(root)
        if git_root:
            return git_root
    return root


MANIFEST_NAMES = {
    "package.json", "pyproject.toml", "pubspec.yaml", "Cargo.toml", "go.mod", "requirements.txt",
}


def detect_child_git_repos(root: Path) -> list[Path]:
    """If root itself is not a git repo, return immediate child directories that are git repos."""
    if (root / ".git").exists():
        return []
    repos: list[Path] = []
    try:
        for child in sorted(root.iterdir()):
            if child.is_dir() and child.name not in SKIP_DIRS and not child.name.startswith("."):
                if (child / ".git").exists():
                    repos.append(child)
    except OSError:
        pass
    return repos


def detect_project_roots(files: list[str]) -> list[str]:
    """Return sorted POSIX prefixes (ending with '/') of monorepo/sub-repo package roots."""
    roots: set[str] = set()
    for rel in files:
        p = Path(rel)
        if p.name in MANIFEST_NAMES and p.parent.as_posix() != ".":
            roots.add(p.parent.as_posix() + "/")
    # Longest prefixes first so nested monorepo packages match before outer dirs
    return sorted(roots, key=lambda s: (-len(s), s))


def discover_files(root: Path, exclude_paths: set[str] | None = None) -> list[str]:
    files: list[str] = []
    extra_skip = exclude_paths or set()
    child_repos = detect_child_git_repos(root)
    if child_repos:
        candidates: list[str] = []
        for repo in child_repos:
            prefix = repo.name + "/"
            out = run_git(repo, ["ls-files", "--cached", "--others", "--exclude-standard"])
            if out is not None:
                candidates.extend(prefix + line.strip() for line in out.splitlines() if line.strip())
    else:
        git_out = run_git(root, ["ls-files", "--cached", "--others", "--exclude-standard"])
        if git_out is not None:
            candidates = [line.strip() for line in git_out.splitlines() if line.strip()]
        else:
            candidates = []
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
                rel_dir = Path(dirpath).relative_to(root)
                for fn in filenames:
                    rel = (rel_dir / fn).as_posix() if str(rel_dir) != "." else fn
                    candidates.append(rel)

    for rel in candidates:
        if rel in extra_skip:
            continue
        parts = rel.split("/")
        if any(p in SKIP_DIRS for p in parts[:-1]):
            continue
        name = parts[-1]
        if name in SKIP_FILES or name.startswith(".repo-map"):
            continue
        if Path(name).suffix.lower() in BINARY_EXTS:
            continue
        full = root / rel
        if not full.is_file():
            continue
        try:
            if full.stat().st_size > 2_000_000:
                continue
        except OSError:
            continue
        files.append(rel)

    return sorted(set(files))


def detect_lang(rel_path: str) -> str:
    name = Path(rel_path).name
    low = name.lower()
    if low == "dockerfile" or low.startswith("dockerfile."):
        return "Dockerfile"
    if low == "makefile" or low.endswith(".mk"):
        return "Makefile"
    if low == "cmakelists.txt":
        return "CMake"
    return EXT_LANG.get(Path(rel_path).suffix.lower(), "Other")


def is_test_file(rel_path: str) -> bool:
    return bool(TEST_PATTERNS.search(rel_path))


def extract_preserved(path: Path, start_marker: str, end_marker: str) -> str:
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    m = re.search(rf"{re.escape(start_marker)}(.*?){re.escape(end_marker)}", text, re.S)
    return m.group(1).strip() if m else ""


def format_table(
    headers: list[str],
    rows: list[list[str]],
    aligns: list[str] | None = None,
    max_widths: list[int | None] | None = None,
) -> str:
    """Render a Markdown table with padded columns so vertical `|` pipes align straight without wrapping."""
    cols = len(headers)
    al = aligns or ["l"] * cols
    caps = max_widths or [None] * cols

    def clip(val: str, cap: int | None) -> str:
        if cap is not None and len(val) > cap:
            return val[: max(1, cap - 3)].rstrip(", `") + "..."
        return val

    safe_rows = [[clip(r[i], caps[i]) for i in range(cols)] for r in (rows if rows else [["—"] * cols])]
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in safe_rows), 3)
        for i in range(cols)
    ]

    def fmt_cell(val: str, w: int, a: str) -> str:
        if a == "c":
            return val.center(w)
        if a == "r":
            return val.rjust(w)
        return val.ljust(w)

    def fmt_sep(w: int, a: str) -> str:
        if a == "c":
            return ":" + "-" * max(1, w - 2) + ":"
        if a == "r":
            return "-" * max(1, w - 1) + ":"
        return ":" + "-" * max(1, w - 1)

    out = [
        "| " + " | ".join(fmt_cell(headers[i], widths[i], al[i]) for i in range(cols)) + " |",
        "| " + " | ".join(fmt_sep(widths[i], al[i]) for i in range(cols)) + " |",
    ]
    for r in safe_rows:
        out.append("| " + " | ".join(fmt_cell(r[i], widths[i], al[i]) for i in range(cols)) + " |")
    return "\n".join(out)


def render_format(template_name: str, values: dict[str, str]) -> str:
    """Load an authoritative format template from ../formats/<template_name> and substitute {{keys}}."""
    fmt_path = Path(__file__).resolve().parent.parent / "formats" / template_name
    if not fmt_path.is_file():
        raise FileNotFoundError(f"Missing authoritative format template: {fmt_path}")
    text = fmt_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", v)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.rstrip() + "\n"


# ---------------------------------------------------------------------------
# Manifest Reader
# ---------------------------------------------------------------------------
def read_manifests(root: Path, files: list[str]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    deps: dict[str, dict[str, Any]] = {}
    local_dart_pkgs: dict[str, str] = {}

    def add_dep(raw_pkg: str, version: str, manifest_rel: str) -> None:
        norm = raw_pkg.strip()
        if not norm:
            return
        key = norm.lower().replace("-", "_") if not norm.startswith("@") else norm.lower()
        entry = deps.setdefault(key, {"raw": norm, "version": version or "*", "manifests": []})
        if manifest_rel not in entry["manifests"]:
            entry["manifests"].append(manifest_rel)
        if entry["version"] == "*" and version:
            entry["version"] = version
        alias = PY_IMPORT_ALIASES.get(norm.lower())
        if alias and alias not in deps:
            deps[alias] = entry

    for rel in files:
        name = Path(rel).name
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        if name == "package.json":
            try:
                data = json.loads(text)
                for key in ("dependencies", "devDependencies", "peerDependencies"):
                    for pkg, ver in (data.get(key) or {}).items():
                        add_dep(pkg, str(ver), rel)
            except (json.JSONDecodeError, ValueError):
                continue
        elif name == "pyproject.toml":
            in_deps = False
            for line in text.splitlines():
                s = line.strip()
                if re.match(r"^(dependencies|dev-dependencies|optional-dependencies)\s*=", s) or s.startswith("[tool.poetry.dependencies"):
                    in_deps = True
                    continue
                if s.startswith("[") and "dependencies" not in s:
                    in_deps = False
                if in_deps:
                    m = re.search(r'["\']([A-Za-z0-9_.-]+)\s*([^"\']*)["\']', s)
                    if m:
                        add_dep(m.group(1), m.group(2).strip(), rel)
        elif name.startswith("requirements") and name.endswith(".txt"):
            for line in text.splitlines():
                line = line.split("#", 1)[0].strip()
                if not line or line.startswith("-"):
                    continue
                parts = re.split(r"([><=!~]+)", line, maxsplit=1)
                pkg = re.split(r"[\[\s;]", parts[0], maxsplit=1)[0].strip()
                ver = (parts[1] + parts[2]).strip() if len(parts) >= 3 else "*"
                if pkg:
                    add_dep(pkg, ver, rel)
        elif name == "pubspec.yaml":
            m_name = re.search(r"^name\s*:\s*([A-Za-z0-9_]+)", text, re.M)
            if m_name:
                pub_dir = Path(rel).parent.as_posix()
                local_dart_pkgs[m_name.group(1)] = f"{pub_dir}/lib/" if pub_dir != "." else "lib/"
            in_deps = False
            for line in text.splitlines():
                if re.match(r"^(dependencies|dev_dependencies)\s*:", line):
                    in_deps = True
                    continue
                if in_deps:
                    if line and not line[0].isspace():
                        in_deps = False
                        continue
                    m = re.match(r"^\s{2}([a-zA-Z0-9_]+)\s*:\s*(.*)$", line)
                    if m and m.group(1) not in {"flutter", "flutter_localizations", "sdk", "path"}:
                        ver = m.group(2).split("#", 1)[0].strip().strip("'\"")
                        add_dep(m.group(1), ver, rel)
        elif name == "Cargo.toml":
            in_deps = False
            for line in text.splitlines():
                s = line.strip()
                if re.match(r"^\[.*dependencies.*\]", s):
                    in_deps = True
                    continue
                if s.startswith("["):
                    in_deps = False
                    continue
                if in_deps:
                    m = re.match(r"^([A-Za-z0-9_-]+)\s*=\s*(.+)$", s)
                    if m:
                        add_dep(m.group(1), m.group(2).strip().strip("'\""), rel)
        elif name == "go.mod":
            for m in re.finditer(r"^\s*([a-zA-Z0-9._-]+/[a-zA-Z0-9._/-]+)\s+(v\S+)", text, re.M):
                add_dep(m.group(1), m.group(2), rel)

    return deps, local_dart_pkgs


# ---------------------------------------------------------------------------
# Multi-Language Parsers (Python AST + optional tree-sitter + stdlib lexers)
# ---------------------------------------------------------------------------
def extract_duty_note(text: str) -> str:
    m = re.search(r"(?:#|//|--|<!--)\s*@duty:\s*(.+?)(?:-->)?$", text, re.M)
    return m.group(1).strip() if m else ""


def parse_python_ast(text: str) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    imports: list[str] = []
    calls: set[str] = set()
    complexity = 1
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {"symbols": [], "imports": [], "calls": [], "complexity": 1, "confidence": "INFERRED"}

    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.AsyncWith)):
            complexity += 1
        elif isinstance(node, ast.BoolOp):
            complexity += max(0, len(node.values) - 1)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * (node.level or 0)
            imports.append(f"{prefix}{node.module or ''}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                calls.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                calls.add(node.func.attr)

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [a.arg for a in node.args.args[:5]]
            sig = f"{'async ' if isinstance(node, ast.AsyncFunctionDef) else ''}def {node.name}({', '.join(args)})"
            symbols.append({
                "name": node.name, "kind": "func",
                "line": node.lineno, "end_line": getattr(node, "end_lineno", node.lineno),
                "signature": sig,
            })
        elif isinstance(node, ast.ClassDef):
            methods = [
                n.name for n in node.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("_")
            ][:6]
            sig = f"class {node.name}" + (f" [{', '.join(methods)}]" if methods else "")
            symbols.append({
                "name": node.name, "kind": "class",
                "line": node.lineno, "end_line": getattr(node, "end_lineno", node.lineno),
                "signature": sig,
            })
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and not sub.name.startswith("__"):
                    symbols.append({
                        "name": f"{node.name}.{sub.name}", "kind": "method",
                        "line": sub.lineno, "end_line": getattr(sub, "end_lineno", sub.lineno),
                        "signature": f"def {sub.name}()",
                    })

    return {"symbols": symbols, "imports": sorted(set(imports)), "calls": sorted(calls), "complexity": complexity, "confidence": "EXTRACTED"}


def parse_with_treesitter(lang: str, text: str) -> dict[str, Any] | None:
    if not TS_AVAILABLE or _TS_GET_PARSER is None or lang not in TS_LANG_MAP:
        return None
    try:
        parser = _TS_GET_PARSER(TS_LANG_MAP[lang])
        tree = parser.parse(text.encode("utf-8", errors="replace"))
    except Exception:
        return None

    symbols: list[dict[str, Any]] = []
    imports: list[str] = []
    calls: set[str] = set()
    complexity = 1
    src = text.encode("utf-8", errors="replace")

    def node_text(n: Any) -> str:
        return src[n.start_byte:n.end_byte].decode("utf-8", errors="replace")

    def walk(n: Any) -> None:
        nonlocal complexity
        t = n.type
        if t in ("if_statement", "for_statement", "while_statement", "switch_case", "catch_clause"):
            complexity += 1
        elif t in ("import_statement", "import_declaration", "use_declaration", "preproc_include"):
            raw = node_text(n).strip()
            for m in re.finditer(r'["\'<]([^"\'<>]+)["\'>]', raw):
                imports.append(m.group(1))
        elif t in (
            "function_declaration", "function_definition", "function_item",
            "class_declaration", "class_definition", "struct_item", "enum_item",
            "interface_declaration", "type_alias_declaration", "trait_item", "method_declaration",
        ):
            name_node = n.child_by_field_name("name")
            if name_node is not None:
                nm = node_text(name_node).strip()
                kind = "class" if any(k in t for k in ("class", "struct", "interface", "trait", "enum")) else "func"
                symbols.append({
                    "name": nm, "kind": kind,
                    "line": n.start_point[0] + 1, "end_line": n.end_point[0] + 1,
                    "signature": node_text(n).splitlines()[0][:80].strip(),
                })
        elif t == "call_expression":
            fn = n.child_by_field_name("function")
            if fn is not None:
                txt = node_text(fn).split(".")[-1].split("::")[-1].strip()
                if re.match(r"^[A-Za-z_]\w*$", txt):
                    calls.add(txt)
        for ch in n.children:
            walk(ch)

    walk(tree.root_node)
    return {"symbols": symbols, "imports": sorted(set(imports)), "calls": sorted(calls), "complexity": complexity, "confidence": "EXTRACTED"}


def parse_generic_code(lang: str, text: str) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    imports: list[str] = []
    calls: set[str] = set()
    lines = text.splitlines()
    complexity = 1

    if lang in ("JavaScript", "TypeScript"):
        for i, line in enumerate(lines, 1):
            s = line.strip()
            if re.search(r"\b(if|for|while|catch|case)\b", s):
                complexity += 1
            for m in re.finditer(r"""(?:from|import)\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)""", s):
                imports.append(m.group(1) or m.group(2))
            m = re.match(r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?(function|class|interface|type|enum)\s+([A-Za-z_$]\w*)", s)
            if m:
                symbols.append({"name": m.group(2), "kind": m.group(1), "line": i, "end_line": i, "signature": s[:80]})
            else:
                m2 = re.match(r"^(?:export\s+)?(?:const|let)\s+([A-Za-z_$]\w*)\s*=\s*(?:async\s*)?\(", s)
                if m2:
                    symbols.append({"name": m2.group(1), "kind": "func", "line": i, "end_line": i, "signature": s[:80]})
            for cm in re.finditer(r"\b([A-Za-z_$]\w*)\s*\(", s):
                calls.add(cm.group(1))
    elif lang == "Dart":
        for i, line in enumerate(lines, 1):
            s = line.strip()
            if re.search(r"\b(if|for|while|catch|case)\b", s):
                complexity += 1
            m_imp = re.match(r"""^(?:import|export|part)\s+['"]([^'"]+)['"]""", s)
            if m_imp:
                imports.append(m_imp.group(1))
            m_cls = re.match(r"^(?:abstract\s+|sealed\s+|base\s+|final\s+)?(class|mixin|enum|extension|typedef)\s+([A-Za-z_]\w*)", s)
            if m_cls:
                symbols.append({"name": m_cls.group(2), "kind": m_cls.group(1), "line": i, "end_line": i, "signature": s[:80]})
            elif not line.startswith((" ", "\t")):
                m_fn = re.match(r"^(?:Future<[^>]+>|Stream<[^>]+>|[A-Za-z_][\w<>?]*)\s+([a-zA-Z_]\w*)\s*\(", s)
                if m_fn and m_fn.group(1) not in {"if", "for", "while", "switch", "return"}:
                    symbols.append({"name": m_fn.group(1), "kind": "func", "line": i, "end_line": i, "signature": s[:80]})
            for cm in re.finditer(r"\b([A-Za-z_]\w*)\s*\(", s):
                calls.add(cm.group(1))
    elif lang == "Go":
        in_import = False
        for i, line in enumerate(lines, 1):
            s = line.strip()
            if s.startswith("import ("):
                in_import = True
                continue
            if in_import:
                if s == ")":
                    in_import = False
                    continue
                m = re.search(r'"([^"]+)"', s)
                if m:
                    imports.append(m.group(1))
            elif s.startswith("import "):
                m = re.search(r'"([^"]+)"', s)
                if m:
                    imports.append(m.group(1))
            m_fn = re.match(r"^func\s+(?:\([^)]+\)\s+)?([A-Za-z_]\w*)\s*\(", s)
            if m_fn:
                symbols.append({"name": m_fn.group(1), "kind": "func", "line": i, "end_line": i, "signature": s[:80]})
            m_ty = re.match(r"^type\s+([A-Za-z_]\w*)\s+(struct|interface)\b", s)
            if m_ty:
                symbols.append({"name": m_ty.group(1), "kind": m_ty.group(2), "line": i, "end_line": i, "signature": s[:80]})
            if re.search(r"\b(if|for|case|select)\b", s):
                complexity += 1
    elif lang == "Rust":
        for i, line in enumerate(lines, 1):
            s = line.strip()
            m_use = re.match(r"^(?:pub\s+)?(?:use|mod)\s+([A-Za-z0-9_:]+)", s)
            if m_use:
                imports.append(m_use.group(1))
            m_def = re.match(r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(fn|struct|enum|trait|type)\s+([A-Za-z_]\w*)", s)
            if m_def:
                symbols.append({"name": m_def.group(2), "kind": m_def.group(1), "line": i, "end_line": i, "signature": s[:80]})
            if re.search(r"\b(if|for|while|match)\b", s):
                complexity += 1
    elif lang in ("C/C++", "Java", "Kotlin", "Swift", "C#"):
        for i, line in enumerate(lines, 1):
            s = line.strip()
            m_inc = re.match(r'^#include\s+[<"]([^>"]+)[>"]', s)
            if m_inc:
                imports.append(m_inc.group(1))
            m_imp = re.match(r"^(?:import|using)\s+([A-Za-z0-9_.*]+)", s)
            if m_imp:
                imports.append(m_imp.group(1))
            m_cls = re.match(r"^(?:public|private|internal|open|final|abstract|data|sealed|static|\s)*(class|struct|interface|protocol|enum|object|fun|func)\s+([A-Za-z_]\w*)", s)
            if m_cls:
                symbols.append({"name": m_cls.group(2), "kind": m_cls.group(1), "line": i, "end_line": i, "signature": s[:80]})
            if re.search(r"\b(if|for|while|catch|case)\b", s):
                complexity += 1
    elif lang == "SQL":
        for i, line in enumerate(lines, 1):
            m = re.search(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP\s+)?(TABLE|VIEW|INDEX|FUNCTION|TRIGGER)\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z0-9_.\"`]+)", line, re.I)
            if m:
                nm = m.group(2).strip('"`')
                symbols.append({"name": nm, "kind": m.group(1).lower(), "line": i, "end_line": i, "signature": f"CREATE {m.group(1).upper()} {nm}"})
            for ref in re.finditer(r"\bREFERENCES\s+([A-Za-z0-9_.\"`]+)", line, re.I):
                imports.append(f"sql:{ref.group(1).strip('\"`')}")
    elif lang == "Markdown":
        for i, line in enumerate(lines, 1):
            m = re.match(r"^(#{1,3})\s+(.+)", line)
            if m:
                symbols.append({"name": m.group(2).strip()[:60], "kind": f"h{len(m.group(1))}", "line": i, "end_line": i, "signature": line[:80]})
            for lm in re.finditer(r"\[[^\]]+\]\(([^)#\s]+)\)", line):
                target = lm.group(1)
                if not target.startswith(("http://", "https://", "mailto:")):
                    imports.append(f"mdlink:{target}")
    elif lang == "HTML":
        for i, line in enumerate(lines, 1):
            for tag_m in re.finditer(r"""<(script|link|iframe)\b[^>]*\b(?:src|href)\s*=\s*['"]([^'"]+)['"]""", line, re.I):
                ref = tag_m.group(2).strip()
                if ref.startswith(("http://", "https://")):
                    host = urlparse(ref).netloc
                    if host:
                        imports.append(f"cdn:{host}")
                elif not ref.startswith(("data:", "#", "mailto:")):
                    imports.append(f"htmlref:{ref}")
    elif lang == "Shell":
        for i, line in enumerate(lines, 1):
            s = line.strip()
            m_src = re.match(r"^(?:source|\.)\s+([^\s]+)", s)
            if m_src:
                imports.append(m_src.group(1).strip("'\""))
            m_fn = re.match(r"^(?:function\s+)?([A-Za-z_]\w*)\s*\(\)", s)
            if m_fn:
                symbols.append({"name": m_fn.group(1), "kind": "func", "line": i, "end_line": i, "signature": s[:80]})
    elif lang == "Dockerfile":
        for i, line in enumerate(lines, 1):
            m = re.match(r"^FROM\s+(?:--\S+\s+)*(\S+)", line.strip(), re.I)
            if m:
                imports.append(f"docker:{m.group(1)}")
    elif lang == "Makefile":
        for i, line in enumerate(lines, 1):
            m = re.match(r"^([A-Za-z0-9_.-]+)\s*:", line)
            if m and not m.group(1).startswith("."):
                symbols.append({"name": m.group(1), "kind": "target", "line": i, "end_line": i, "signature": f"{m.group(1)}:"})
    elif lang == "YAML/TOML":
        for i, line in enumerate(lines, 1):
            m = re.match(r"^([A-Za-z0-9_.-]+)\s*:", line)
            if m and len(symbols) < 12:
                symbols.append({"name": m.group(1), "kind": "key", "line": i, "end_line": i, "signature": m.group(1)})

    return {
        "symbols": symbols, "imports": sorted(set(imports)), "calls": sorted(calls),
        "complexity": complexity,
        "confidence": "EXTRACTED" if lang in ("SQL", "Markdown", "HTML", "Dockerfile", "Makefile") else "INFERRED",
    }


def parse_file(rel_path: str, lang: str, text: str) -> dict[str, Any]:
    if lang == "Python":
        return parse_python_ast(text)
    ts_res = parse_with_treesitter(lang, text)
    return ts_res if ts_res is not None else parse_generic_code(lang, text)


# ---------------------------------------------------------------------------
# Import Classification & SQLite Cache
# ---------------------------------------------------------------------------
def classify_imports(
    rel_path: str,
    lang: str,
    raw_imports: list[str],
    all_files_set: set[str],
    stem_index: dict[str, list[str]],
    manifest_deps: dict[str, dict[str, Any]],
    local_dart_pkgs: dict[str, str],
    project_roots: list[str] | None = None,
) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    internal: list[tuple[str, str]] = []
    external: set[str] = set()
    unresolved: set[str] = set()
    cur_dir = Path(rel_path).parent
    cur_prefix = (cur_dir.as_posix() + "/") if cur_dir.as_posix() != "." else ""
    sub_root = rel_path.split("/")[0] if "/" in rel_path else ""
    pkg_roots = [pr for pr in (project_roots or []) if rel_path.startswith(pr)]
    search_bases = list(dict.fromkeys(([cur_prefix] if cur_prefix else []) + pkg_roots + ([sub_root + "/"] if sub_root else []) + [""]))

    def match_relative(target: str) -> str | None:
        raw_cands = [(cur_dir / target).as_posix()]
        if not target.startswith("."):
            clean = target.lstrip("/")
            raw_cands.append(clean)
            if sub_root:
                raw_cands.append(f"{sub_root}/{clean}")
        for raw in raw_cands:
            cand_norm = Path(os.path.normpath(raw)).as_posix()
            for suffix in (
                "", ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".dart", ".go", ".rs",
                ".h", ".hpp", ".md", ".html", ".css", "/index.ts", "/index.js", "/index.tsx", "/__init__.py",
            ):
                probe = cand_norm + suffix
                if probe in all_files_set and probe != rel_path:
                    return probe
        return None

    for imp in raw_imports:
        if not imp or imp.startswith(("#", "mailto:")):
            continue
        if imp.startswith(("cdn:", "docker:")):
            external.add(imp)
            continue
        if imp.startswith("sql:"):
            continue
        if imp.startswith(("mdlink:", "htmlref:")):
            clean = imp.split(":", 1)[1].split("?", 1)[0].split("#", 1)[0]
            if clean:
                matched = match_relative(clean)
                if matched:
                    internal.append((matched, "EXTRACTED"))
            continue
        if imp.startswith(("http://", "https://")):
            host = urlparse(imp).netloc
            if host:
                external.add(f"cdn:{host}")
            continue

        if lang == "Python":
            if imp.startswith("."):
                dots = len(imp) - len(imp.lstrip("."))
                rest = imp.lstrip(".").replace(".", "/")
                base = cur_dir
                for _ in range(dots - 1):
                    base = base.parent
                cand = (base / rest).as_posix() if rest else base.as_posix()
                matched = None
                for suffix in (".py", "/__init__.py"):
                    probe = Path(os.path.normpath(cand + suffix)).as_posix()
                    if probe in all_files_set and probe != rel_path:
                        matched = probe
                        break
                if matched:
                    internal.append((matched, "EXTRACTED"))
                else:
                    unresolved.add(imp)
                continue

            top = imp.split(".")[0]
            if top in PY_STDLIB:
                continue
            dotted = imp.replace(".", "/")
            found = False
            for base_prefix in search_bases:
                for suffix in (".py", "/__init__.py"):
                    probe = base_prefix + dotted + suffix
                    if probe in all_files_set and probe != rel_path:
                        internal.append((probe, "EXTRACTED"))
                        found = True
                        break
                if found:
                    break
            if not found:
                for base_prefix in search_bases:
                    pkg_dir = base_prefix + top + "/"
                    if any(f.startswith(pkg_dir) for f in all_files_set):
                        stem = imp.split(".")[-1]
                        for m in stem_index.get(stem, [])[:2]:
                            if m != rel_path and m.startswith(pkg_dir):
                                internal.append((m, "INFERRED"))
                                found = True
                        if not found:
                            found = True
                        break
            if not found:
                external.add(top)
            continue

        if lang == "Dart":
            if imp.startswith("dart:"):
                continue
            if imp.startswith("package:"):
                pkg_rest = imp[len("package:"):]
                pkg_name = pkg_rest.split("/")[0]
                rel_sub = pkg_rest.split("/", 1)[1] if "/" in pkg_rest else ""
                matched = None
                if pkg_name in local_dart_pkgs:
                    probe = local_dart_pkgs[pkg_name] + rel_sub
                    if probe in all_files_set and probe != rel_path:
                        matched = probe
                if not matched:
                    for base_prefix in search_bases:
                        for mid in ("lib/", f"packages/{pkg_name}/lib/"):
                            probe = base_prefix + mid + rel_sub
                            if probe in all_files_set and probe != rel_path:
                                matched = probe
                                break
                        if matched:
                            break
                if matched:
                    internal.append((matched, "EXTRACTED"))
                elif pkg_name not in local_dart_pkgs and pkg_name != "flutter":
                    external.add(pkg_name)
                continue
            matched = match_relative(imp)
            if matched:
                internal.append((matched, "EXTRACTED"))
            else:
                unresolved.add(imp)
            continue

        if lang in ("JavaScript", "TypeScript"):
            if imp.startswith((".", "/")):
                matched = match_relative(imp)
                if matched:
                    internal.append((matched, "EXTRACTED"))
                else:
                    unresolved.add(imp)
                continue
            bare = imp[5:] if imp.startswith("node:") else imp
            root_pkg = "/".join(bare.split("/")[:2]) if bare.startswith("@") else bare.split("/")[0]
            if root_pkg not in NODE_STDLIB:
                external.add(root_pkg)
            continue

        if lang == "Shell":
            if "$" in imp:
                continue
            matched = match_relative(imp)
            if matched:
                internal.append((matched, "EXTRACTED"))
            else:
                unresolved.add(imp)
            continue

        if imp.startswith(".") or "/" in imp:
            matched = match_relative(imp)
            if matched:
                internal.append((matched, "EXTRACTED"))
                continue

        if lang == "C/C++":
            low_imp = imp.lower()
            if imp in CPP_STDLIB or low_imp.startswith(SYS_HEADER_PREFIXES):
                continue
            if imp.endswith((".h", ".hpp", ".hh", ".hxx")):
                unresolved.add(imp)
            continue

        top = imp.split("/")[0].split("::")[0].split(".")[0]
        if top and top not in PLATFORM_SDKS and top not in CPP_STDLIB and not top.startswith("$"):
            external.add(top)

    best: dict[str, str] = {}
    for dst, conf in internal:
        if dst not in best or conf == "EXTRACTED":
            best[dst] = conf
    return sorted(best.items()), sorted(external), sorted(unresolved)


def classify_file_tag(rel_path: str, lang: str, text: str, external_deps: list[str]) -> str:
    if VENDOR_PATTERNS.search(rel_path):
        return "VENDORED"
    head = text[:400]
    if GENERATED_PATTERNS.search(rel_path) or "GENERATED CODE" in head or "DO NOT EDIT" in head:
        return "GENERATED"
    lines = text.splitlines()
    if lines and lang in ("JavaScript", "CSS") and (len(text) / max(1, len(lines))) > 220:
        return "VENDORED"
    return "HYBRID" if external_deps else "HAND-ROLLED"


def get_db_path(root: Path) -> Path:
    git_dir = root / ".git"
    return (git_dir / "repo-map.db") if git_dir.is_dir() else (root / ".repo-map.db")


def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        conn.executescript("DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS symbols; DROP TABLE IF EXISTS edges;")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY, mtime_ns INTEGER, size INTEGER, sha256 TEXT,
            lang TEXT, loc INTEGER, is_test INTEGER, tag TEXT, complexity INTEGER,
            raw_imports TEXT, external_deps TEXT, unresolved TEXT, calls TEXT, note TEXT
        );
        CREATE TABLE IF NOT EXISTS symbols (
            file TEXT, name TEXT, kind TEXT, line INTEGER, end_line INTEGER, signature TEXT
        );
        CREATE TABLE IF NOT EXISTS edges (src TEXT, dst TEXT, confidence TEXT);
        CREATE INDEX IF NOT EXISTS idx_sym_name ON symbols(name);
        CREATE INDEX IF NOT EXISTS idx_sym_file ON symbols(file);
        CREATE INDEX IF NOT EXISTS idx_edge_src ON edges(src);
        CREATE INDEX IF NOT EXISTS idx_edge_dst ON edges(dst);
        """
    )
    return conn


def sync_index(
    root: Path,
    exclude_paths: set[str] | None = None,
    db_path: Path | None = None,
) -> tuple[sqlite3.Connection, dict[str, Any]]:
    files = discover_files(root, exclude_paths=exclude_paths)
    files_set = set(files)
    manifest_deps, local_dart_pkgs = read_manifests(root, files)
    conn = init_db(db_path or get_db_path(root))

    cached = {row[0]: (row[1], row[2], row[3]) for row in conn.execute("SELECT path, mtime_ns, size, sha256 FROM files")}
    deleted = [p for p in cached if p not in files_set]
    if deleted:
        conn.executemany("DELETE FROM files WHERE path = ?", [(p,) for p in deleted])
        conn.executemany("DELETE FROM symbols WHERE file = ?", [(p,) for p in deleted])

    reparsed = 0
    for rel in files:
        full = root / rel
        try:
            st = full.stat()
        except OSError:
            continue
        prev = cached.get(rel)
        if prev and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
            continue
        raw_bytes = full.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()
        if prev and prev[2] == sha:
            conn.execute("UPDATE files SET mtime_ns = ?, size = ? WHERE path = ?", (st.st_mtime_ns, st.st_size, rel))
            continue

        text = raw_bytes.decode("utf-8", errors="replace")
        lang = detect_lang(rel)
        parsed = parse_file(rel, lang, text)
        conn.execute("DELETE FROM symbols WHERE file = ?", (rel,))
        conn.executemany(
            "INSERT INTO symbols(file, name, kind, line, end_line, signature) VALUES (?, ?, ?, ?, ?, ?)",
            [(rel, s["name"], s["kind"], s["line"], s["end_line"], s["signature"]) for s in parsed["symbols"]],
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO files
            (path, mtime_ns, size, sha256, lang, loc, is_test, tag, complexity, raw_imports, external_deps, unresolved, calls, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rel, st.st_mtime_ns, st.st_size, sha, lang, len(text.splitlines()),
                1 if is_test_file(rel) else 0, "HAND-ROLLED", parsed["complexity"],
                json.dumps(parsed["imports"]), "[]", "[]", json.dumps(parsed["calls"][:150]),
                extract_duty_note(text),
            ),
        )
        reparsed += 1

    if reparsed > 0 or deleted or conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0] == 0:
        stem_index: dict[str, list[str]] = collections.defaultdict(list)
        for f in files:
            stem_index[Path(f).stem].append(f)

        project_roots = detect_project_roots(files)
        conn.execute("DELETE FROM edges")
        edge_rows: list[tuple[str, str, str]] = []
        for path, lang, raw_imp_json in conn.execute("SELECT path, lang, raw_imports FROM files").fetchall():
            internal, ext_deps, unresolved = classify_imports(
                path, lang, json.loads(raw_imp_json or "[]"), files_set, stem_index, manifest_deps, local_dart_pkgs, project_roots
            )
            for dst, conf in internal:
                edge_rows.append((path, dst, conf))
            try:
                head_text = (root / path).read_text(encoding="utf-8", errors="replace")[:500]
            except OSError:
                head_text = ""
            tag = classify_file_tag(path, lang, head_text, ext_deps)
            conn.execute(
                "UPDATE files SET external_deps = ?, unresolved = ?, tag = ? WHERE path = ?",
                (json.dumps(ext_deps), json.dumps(unresolved), tag, path),
            )
        conn.executemany("INSERT INTO edges(src, dst, confidence) VALUES (?, ?, ?)", edge_rows)

    conn.commit()
    return conn, {"total_files": len(files), "reparsed": reparsed, "deleted": len(deleted), "manifest_deps": manifest_deps}


# ---------------------------------------------------------------------------
# Graph Analytics Primitives
# ---------------------------------------------------------------------------
def load_graph(conn: sqlite3.Connection) -> tuple[dict[str, dict[str, Any]], dict[str, list[tuple[str, str]]], dict[str, list[tuple[str, str]]]]:
    nodes: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT path, lang, loc, is_test, tag, complexity, external_deps, unresolved, calls, note FROM files"
    ):
        nodes[row[0]] = {
            "path": row[0], "lang": row[1], "loc": row[2], "is_test": bool(row[3]),
            "tag": row[4], "complexity": row[5],
            "external_deps": json.loads(row[6] or "[]"),
            "unresolved": json.loads(row[7] or "[]"),
            "calls": json.loads(row[8] or "[]"),
            "note": row[9] or "",
        }
    adj: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
    rev: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
    for src, dst, conf in conn.execute("SELECT src, dst, confidence FROM edges"):
        adj[src].append((dst, conf))
        rev[dst].append((src, conf))
    return nodes, adj, rev


def filter_graph_scope(
    nodes: dict[str, dict[str, Any]],
    adj: dict[str, list[tuple[str, str]]],
    rev: dict[str, list[tuple[str, str]]],
    scope: str | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[tuple[str, str]]], dict[str, list[tuple[str, str]]]]:
    if not scope:
        return nodes, adj, rev
    prefix = scope.replace("\\", "/").strip("/") + "/"
    scoped_nodes = {p: n for p, n in nodes.items() if p.startswith(prefix) or p == prefix[:-1]}
    scoped_adj = {p: [(d, c) for d, c in edges if d in scoped_nodes] for p, edges in adj.items() if p in scoped_nodes}
    scoped_rev = {p: [(s, c) for s, c in edges if s in scoped_nodes] for p, edges in rev.items() if p in scoped_nodes}
    return scoped_nodes, scoped_adj, scoped_rev


def compute_pagerank(nodes: dict[str, Any], adj: dict[str, list[tuple[str, str]]], iters: int = 25, d: float = 0.85) -> dict[str, float]:
    n = len(nodes)
    if n == 0:
        return {}
    pr = {u: 1.0 / n for u in nodes}
    for _ in range(iters):
        nxt = {u: (1.0 - d) / n for u in nodes}
        for u in nodes:
            outs = adj.get(u, [])
            if not outs:
                continue
            share = d * pr[u] / len(outs)
            for v, _ in outs:
                if v in nxt:
                    nxt[v] += share
        pr = nxt
    return pr


def detect_cycles(nodes: dict[str, Any], adj: dict[str, list[tuple[str, str]]], max_cycles: int = 10) -> list[list[str]]:
    code_nodes = {p for p, n in nodes.items() if n["lang"] not in NON_CODE_LANGS}
    visited: set[str] = set()
    stack: list[str] = []
    in_stack: set[str] = set()
    cycles: list[list[str]] = []

    def dfs(u: str) -> None:
        if len(cycles) >= max_cycles:
            return
        visited.add(u)
        stack.append(u)
        in_stack.add(u)
        for v, _ in adj.get(u, []):
            if v not in code_nodes:
                continue
            if v in in_stack:
                idx = stack.index(v)
                cyc = stack[idx:] + [v]
                if len(cyc) <= 6:
                    cycles.append(cyc)
            elif v not in visited:
                dfs(v)
        stack.pop()
        in_stack.remove(u)

    for u in sorted(code_nodes):
        if u not in visited and len(cycles) < max_cycles:
            dfs(u)
    return cycles


def compute_git_churn(root: Path, commits: int = 200) -> dict[str, int]:
    churn: dict[str, int] = collections.Counter()
    child_repos = detect_child_git_repos(root)
    if child_repos:
        for repo in child_repos:
            prefix = repo.name + "/"
            out = run_git(repo, ["log", f"-n{commits}", "--name-only", "--pretty=format:"])
            if out:
                for line in out.splitlines():
                    s = line.strip()
                    if s:
                        churn[prefix + s] += 1
        return churn
    out = run_git(root, ["log", f"-n{commits}", "--name-only", "--pretty=format:"])
    if out:
        for line in out.splitlines():
            s = line.strip()
            if s:
                churn[s] += 1
    return churn


def compute_blast(
    target: str,
    nodes: dict[str, Any],
    rev: dict[str, list[tuple[str, str]]],
    conn: sqlite3.Connection,
    max_depth: int = 6,
) -> tuple[list[str], dict[str, int], list[str]]:
    norm = target.replace("\\", "/")
    if norm in nodes:
        seeds = [norm]
    else:
        path_matches = [p for p in nodes if p.endswith(norm) or norm in p]
        sym_files = [r[0] for r in conn.execute("SELECT DISTINCT file FROM symbols WHERE name = ? OR name LIKE ?", (target, f"%.{target}"))]
        seeds = sorted(set(sym_files or path_matches[:5]))

    visited: dict[str, int] = {s: 0 for s in seeds}
    q = collections.deque((s, 0) for s in seeds)
    while q:
        cur, depth = q.popleft()
        if depth >= max_depth:
            continue
        for caller, _ in rev.get(cur, []):
            if caller not in visited:
                visited[caller] = depth + 1
                q.append((caller, depth + 1))

    prod: dict[str, int] = {}
    tests: list[str] = []
    for f, d in sorted(visited.items(), key=lambda kv: (kv[1], kv[0])):
        if f in seeds:
            continue
        if nodes.get(f, {}).get("is_test"):
            tests.append(f)
        else:
            prod[f] = d
    return seeds, prod, sorted(tests)
