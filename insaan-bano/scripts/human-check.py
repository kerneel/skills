#!/usr/bin/env python3
"""Human-prose grader: zero-dep AI-tell, STE-80, burstiness, rubric, and fidelity checker."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

Severity = Literal["error", "warn"]
Mode = Literal["default", "strict"]

# Union of measured 69-term LLM-tell lexicon (slop.tsv) + canonical humanizer/STE swaps.
SLOP_SWAPS: dict[str, str] = {
    "delve": "examine", "pivotal": "important", "tapestry": "(delete)",
    "vibrant": "(delete)", "robust": "(give measurable property)", "intricate": "complex",
    "crucial": "important", "realm": "area", "groundbreaking": "new",
    "seamless": "(delete)", "seamlessly": "(delete)", "transformative": "(delete)",
    "testament": "(delete)", "leverage": "use", "utilize": "use", "utilise": "use",
    "cutting-edge": "new", "in conclusion": "(delete)", "showcase": "show",
    "foster": "help", "furthermore": "also", "underscore": "show",
    "synergy": "(delete)", "interplay": "interaction", "harness": "use",
    "enhance": "improve", "elevate": "increase", "moreover": "also",
    "additionally": "also", "streamline": "simplify", "profound": "large",
    "multifaceted": "(name parts)", "landscape": "area", "game-changer": "(delete)",
    "unleash": "release", "paramount": "most important", "nuanced": "(delete)",
    "meticulous": "careful", "meticulously": "carefully", "in order to": "to",
    "holistic": "full", "revolutionize": "change", "empower": "let",
    "embark": "start", "consequently": "as a result", "unprecedented": "new",
    "paradigm": "model", "innovative": "new", "enduring": "permanent",
    "valuable": "useful", "unparalleled": "(delete)", "remarkable": "(delete)",
    "emphasize": "show", "commendable": "good", "bustling": "busy",
    "at the end of the day": "(delete)", "in summary": "(delete)",
    "due to the fact that": "because", "state-of-the-art": "new", "renowned": "known",
    "nestled": "in", "endeavor": "try", "elucidate": "explain",
    "bolster": "support", "let's dive in": "(delete)", "notably": "(delete)",
    "navigate": "go through", "load-bearing": "important", "in the heart of": "in",
    "ever-evolving": "(delete)", "boasts": "has", "boast": "have",
    "that being said": "but", "notwithstanding": "but", "i hope this helps": "(delete)",
    "comprehensive": "full", "facilitate": "help", "effortlessly": "(delete)",
    "blazingly": "(delete)", "performant": "fast", "plethora": "many",
    "myriad": "many", "serves as": "is", "stands as": "is",
    "prior to": "before", "in the event that": "if",
    "it is important to note": "(delete)", "it's important to note": "(delete)",
    "it is worth noting": "(delete)", "it's worth noting": "(delete)",
    "stunning": "(delete)", "breathtaking": "(delete)", "world-class": "(delete)",
    "best-in-class": "(delete)", "garner": "get", "unlock": "open",
}

TELL_PATTERNS: list[tuple[re.Pattern[str], str, str, str]] = [
    (re.compile(r"\b(?:it'?s|it is|this is|that'?s|is)\s+not\s+(?:just|only|merely|simply|about)\b", re.I), "AI-NOT-X-BUT-Y", "D", "'not X, but Y' staging; state the claim directly"),
    (re.compile(r"\bnot\s+(?:just|only|merely)\b[^.\n]{0,80}\bbut\b", re.I), "AI-NOT-X-BUT-Y", "D", "'not just X but Y' framing; state what it is"),
    (re.compile(r"\bisn'?t\s+(?:just\s+)?about\b", re.I), "AI-NOT-X-BUT-Y", "D", "'isn't about X' pivot; state the point directly"),
    (re.compile(r"^\s*(?:great question|certainly|of course|sure|absolutely)[!,.]", re.I), "AI-CHATBOT", "H", "chatbot opener; delete wrapper"),
    (re.compile(r"\b(?:let me know if|would you like me to|feel free to reach out|happy to jump on a call|happy to help)\b", re.I), "AI-CHATBOT", "H", "chatbot/templated closer; end on last concrete fact"),
    (re.compile(r"\blet'?s\s+(?:dive|delve|break\s+(?:this|it)\s+down|explore|unpack)\b|\bhere'?s\s+(?:the thing|what you need to know)\b|\bwithout further ado\b", re.I), "AI-RUNUP", "D", "staged run-up; start with the point"),
    (re.compile(r"\b(?:at its core|the real question is|what really matters|fundamentally|the heart of the matter|the deeper issue)\b", re.I), "AI-FAKE-DEPTH", "I", "fake-depth saying; state the concrete claim"),
    (re.compile(r"\b(?:let that sink in|and that changes everything|that'?s the real (?:win|story|cost)|read that again)\b", re.I), "AI-CLOSER", "I", "dramatic one-line closer; cut or add a fact"),
    (re.compile(r"\b(?:don'?t get me wrong|to be clear|one might be tempted|a tempting approach would be|i'?m not saying)\b", re.I), "AI-STRAWMAN", "D", "arguing with no one; remove unprompted defense"),
    (re.compile(r"\b(?:as of my (?:last|latest) (?:update|training)|based on (?:the )?available information)\b", re.I), "AI-CUTOFF", "H", "knowledge-limit disclaimer; cut or state exact gap"),
    (re.compile(r"\bin this (?:guide|article|section|post),?\s+(?:we|i)(?:'ll| will)\b|\bthe table below compares\b", re.I), "AI-META-DOC", "D", "writing about the document; write about the subject"),
    (re.compile(r"\b(?:could|may|might)\s+(?:potentially|possibly|arguably)\b|\bgenerally speaking\b|\bin many cases\b|\bit can be argued\b", re.I), "AI-HEDGE", "C", "reflexive/stacked hedge; assert directly or name condition"),
    (re.compile(r"\b(?:experts|studies|observers|critics|industry reports)\s+(?:say|agree|show|believe|suggest|argue|note|have cited)\b", re.I), "AI-AUTHORITY", "E", "unnamed borrowed authority; name source or cut"),
    (re.compile(r",\s*(?:highlighting|underscoring|emphasizing|ensuring|reflecting|showcasing|fostering|cultivating|contributing to|encompassing)\b", re.I), "AI-ING-RIDER", "I", "shallow '-ing' rider; cut or make a direct sentence"),
    (re.compile(r"\b(?:plays?|played)\s+a\s+(?:pivotal|crucial|key|vital)\s+role\b|\bmarks?\s+a\s+(?:pivotal|significant|major)\s+(?:moment|milestone)\b|\bthe future looks bright\b", re.I), "AI-INFLATION", "A", "significance inflation; state what actually happened"),
    (re.compile(r"\b(?:is|are|was|were)\s+associated with\b|\b(?:in connection with|linked to|tied to)\b", re.I), "AI-VAGUE-LINK", "E", "vague association; name the exact relationship"),
    (re.compile(r"\b(?:it\s+)?turns out(?:\s+that)?\b", re.I), "AI-TURNS-OUT", "F", "'turns out' reveal pivot; state the fact directly"),
    (re.compile(r"^\s*what\s+(?:i|we|they|it)\s+\w+(?:\s+\w+){0,3}\s+was\b", re.I), "AI-SETUP", "I", "'What X was Y' setup sentence; lead with Y"),
    (re.compile(r"\b(?:is|are|was|were|be)\s+(?:high-quality|well-known|well-documented|long-term|real-time|well-tested|client-facing)\b", re.I), "AI-HYPHEN-PAIR", "G", "drop hyphen on post-noun modifier"),
    (re.compile(r"\b(?:it is clear that|this highlights the importance|as previously mentioned|it goes without saying|needless to say)\b", re.I), "AI-TRANSITION", "F", "AI transition filler; delete and let next claim follow"),
]

RE_IGNORE = re.compile(r"<!--\s*human-check:\s*ignore\s+([A-Z0-9_,-]+)\s*-->", re.I)
RE_DASH = re.compile(r"—|(?<!\d)–(?!\d)|(?<= )--(?= )|(?<=[^\s\d]{2}) - (?=[^\s\d]{2})")
RE_CURLY = re.compile(r"[“”‘’]")
RE_BOLD_LABEL = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+\*\*[^*\n]{2,45}:\*\*")
RE_ARROW = re.compile(r"→")
RE_PASSIVE = re.compile(r"\b(?:am|is|are|was|were|be|been|being)\s+(?:\w+ly\s+)?(\w+(?:ed|en|wn|lt|nt|pt|ung|ade|one|ept|ought))\b", re.I)
RE_PERFECT = re.compile(r"\b(?:has|have|had)\s+(?:not\s+)?(?:been|\w+ed|\w+en|done|made|gone|seen)\b", re.I)
RE_CONTRACTION = re.compile(r"\b\w+(?:n't|'re|'ve|'ll|'d|'m)\b|\b(?:it|that|there|what|here)'s\b", re.I)
RE_STRICT_MODAL = re.compile(r"\b(?:should|would|may|might|could)\b", re.I)
RE_LATIN = re.compile(r"\b(?:e\.g\.|i\.e\.|etc\.?)(?=[\s,)]|$)", re.I)
RE_TRAILING_COND = re.compile(r"\s(?:if|when)\s", re.I)
RE_WORD = re.compile(r"[A-Za-z][A-Za-z'\-]*|\d[\w.,:/%-]*")
RE_INLINE_CODE = re.compile(r"`([^`\n]+)`")
RE_MD_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+[^)]*)?\)")
RE_URL = re.compile(r"https?://[^\s)>\]\"']+")
RE_NUMBER = re.compile(r"(?<![A-Za-z0-9_])v?\d+(?:[.,]\d+)*(?:\+|%|[A-Za-z]{1,5})?(?![A-Za-z0-9_])", re.I)
RE_CLI_FLAG = re.compile(r"(?<![\w-])--[A-Za-z][\w-]*")
RE_QUOTE = re.compile(r"\"([^\"\n]{4,})\"|“([^”\n]{4,})”")
RE_HEDGE_SRC = re.compile(r"\b(?:may|might|could|probably|possibly|perhaps|likely|sometimes|usually|in most cases|tends?\s+to)\b", re.I)
RE_HEDGE_OK = re.compile(r"\b(?:may|might|could|can|probably|possibly|perhaps|likely|sometimes|usually|in most cases|tends?\s+to)\b", re.I)

NOT_PARTICIPLE = frozenset({
    "different", "present", "absent", "current", "recent", "frequent", "silent", "independent",
    "efficient", "sufficient", "apparent", "consistent", "important", "relevant", "urgent",
    "evident", "excellent", "competent", "dependent", "transparent", "open", "even", "often",
    "hidden", "sudden", "own", "down", "shown", "known", "unknown", "built", "content",
    "intent", "event", "agent", "client", "point", "front", "want", "difficult",
})
IMPERATIVE_STARTERS = frozenset({
    "add", "apply", "build", "check", "click", "close", "configure", "connect", "copy", "create",
    "delete", "do", "download", "edit", "enter", "find", "get", "give", "install", "keep", "let",
    "make", "measure", "monitor", "move", "open", "push", "pull", "put", "read", "remove",
    "replace", "restart", "run", "select", "send", "set", "start", "stop", "test", "turn",
    "update", "upload", "use", "write", "if", "when", "before", "after",
})
ROTATION_GROUPS = [
    ("check-verify", re.compile(r"\b(check|verify|confirm|validate|ensure)\w*\b", re.I)),
    ("config-settings", re.compile(r"\b(config|configuration|settings)\b", re.I)),
]


@dataclass(frozen=True, slots=True)
class Finding:
    line: int
    rule: str
    category: str
    severity: Severity
    message: str
    excerpt: str


@dataclass(frozen=True, slots=True)
class Config:
    files: tuple[str, ...]
    mode: Mode = "default"
    compare: tuple[str, str] | None = None
    max_score: int = 8
    as_json: bool = False


def _ignored_on_line(raw: str) -> set[str]:
    m = RE_IGNORE.search(raw)
    if not m:
        return set()
    return {t.strip().upper() for t in m.group(1).split(",") if t.strip()}


def _is_ignored(rule: str, line_no: int, raw_lines: list[str]) -> bool:
    if raw_lines and ({"ALL", rule.upper()} & _ignored_on_line(raw_lines[0])):
        return True
    if 1 <= line_no <= len(raw_lines):
        if {"ALL", rule.upper()} & _ignored_on_line(raw_lines[line_no - 1]):
            return True
    if 2 <= line_no <= len(raw_lines):
        if {"ALL", rule.upper()} & _ignored_on_line(raw_lines[line_no - 2]):
            return True
    return False


def scan_markdown(text: str) -> tuple[list[tuple[int, str, str]], list[tuple[int, str]]]:
    """Return ([(line_no, raw_line, clean_prose)], [(fence_line, fenced_code)]) skipping frontmatter/code."""
    prose: list[tuple[int, str, str]] = []
    fenced: list[tuple[int, str]] = []
    in_front = False
    in_code = False
    fence_start = 0
    fence_buf: list[str] = []

    for idx, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if idx == 1 and line.strip() == "---":
            in_front = True
            continue
        if in_front:
            if line.strip() == "---":
                in_front = False
            continue
        if line.lstrip().startswith(("```", "~~~")):
            if not in_code:
                in_code, fence_start, fence_buf = True, idx, []
            else:
                in_code = False
                fenced.append((fence_start, "\n".join(fence_buf).strip()))
            continue
        if in_code:
            fence_buf.append(line)
            continue
        if line.lstrip().startswith("|") or line.startswith("    "):
            prose.append((idx, raw, ""))
            continue
        clean = RE_INLINE_CODE.sub(" CODESPAN ", line)
        clean = RE_IGNORE.sub("", clean)
        clean = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", clean)
        clean = RE_URL.sub(" URL ", clean)
        clean = re.sub(r"^\s*>\s?", "", clean)
        clean = re.sub(r"^#+\s+", "", clean)
        clean = re.sub(r"\*\*|__|\*|_", "", clean)
        prose.append((idx, raw, clean))
    return prose, fenced


def extract_paragraphs(prose_rows: list[tuple[int, str, str]]) -> list[tuple[int, str]]:
    paras: list[tuple[int, str]] = []
    buf: list[str] = []
    start: int | None = None
    for no, raw, clean in prose_rows:
        stripped = clean.strip()
        is_list = bool(re.match(r"^\s*(?:[-*+]|\d+[.)])\s+", raw))
        is_heading = raw.lstrip().startswith("#")
        if is_heading or not stripped:
            if buf and start is not None:
                paras.append((start, " ".join(buf)))
                buf, start = [], None
            continue
        if is_list:
            if buf and start is not None:
                paras.append((start, " ".join(buf)))
                buf, start = [], None
            item = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", stripped)
            paras.append((no, item))
            continue
        if start is None:
            start = no
        buf.append(stripped)
    if buf and start is not None:
        paras.append((start, " ".join(buf)))
    return paras


def split_sentences(paragraph: str) -> list[str]:
    protected = re.sub(r"\b(e\.g|i\.e|etc|vs|Dr|Mr|Ms|No)\.", lambda m: m.group(0).replace(".", "§"), paragraph)
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", protected)
    return [p.replace("§", ".").strip() for p in parts if len(RE_WORD.findall(p)) >= 2]


def count_words(sentence: str) -> int:
    s = re.sub(r"\([^)]*\)", " PAREN ", sentence)
    s = re.sub(r"\"[^\"]*\"|“[^”]*”", " QUOTE ", s)
    s = re.sub(r"\b(\d[\d.,]*)\s*(%|ms|s|kb|mb|gb|tb|px)\b", r"\1", s, flags=re.I)
    return len(RE_WORD.findall(s))


def _check_burstiness(sent_lengths: list[int], total_words: int) -> tuple[dict, list[Finding]]:
    if not sent_lengths:
        return {"sentences": 0, "words": total_words, "mean": 0.0, "stdev": 0.0, "range": 0, "mid_band_pct": 0.0}, []
    mean_len = sum(sent_lengths) / len(sent_lengths)
    stdev = math.sqrt(sum((n - mean_len) ** 2 for n in sent_lengths) / len(sent_lengths))
    spread = max(sent_lengths) - min(sent_lengths)
    mid_pct = 100.0 * sum(1 for n in sent_lengths if 10 <= n <= 20) / len(sent_lengths)
    stats = {
        "sentences": len(sent_lengths), "words": total_words,
        "mean": round(mean_len, 1), "stdev": round(stdev, 1),
        "range": spread, "mid_band_pct": round(mid_pct, 1),
    }
    findings: list[Finding] = []
    if total_words < 80 or len(sent_lengths) < 4:
        return stats, findings
    if spread < 20:
        findings.append(Finding(1, "BURSTINESS-RANGE", "B", "warn", f"Sentence length spread {spread} < 20 words (min {min(sent_lengths)}, max {max(sent_lengths)})", str(sent_lengths[:12])))
    if mid_pct >= 50.0:
        findings.append(Finding(1, "BURSTINESS-MIDBAND", "B", "warn", f"{mid_pct:.0f}% of sentences sit in 10-20 word band (target <50%)", str(sent_lengths[:12])))
    for i in range(len(sent_lengths) - 2):
        window = sent_lengths[i:i + 3]
        if max(window) - min(window) <= 5 and min(window) >= 8:
            findings.append(Finding(1, "BURSTINESS-UNIFORM", "B", "warn", f"3+ consecutive sentences within 5 words ({window})", str(window)))
            break
    for i in range(len(sent_lengths) - 2):
        window = sent_lengths[i:i + 3]
        if max(window) < 7:
            findings.append(Finding(1, "BURSTINESS-CHOPPY", "I", "warn", f"3+ consecutive tiny fragments ({window}); add a longer counterweight", str(window)))
            break
    return stats, findings


def _check_line_patterns(no: int, raw: str, clean: str, mode: Mode) -> list[Finding]:
    out: list[Finding] = []
    low = clean.lower()
    excerpt = clean.strip()[:90]
    if RE_DASH.search(clean):
        out.append(Finding(no, "PUNCT-DASH", "G", "warn", "Em/en dash or spaced '--'; use period, comma, or colon", excerpt))
    if ";" in clean:
        out.append(Finding(no, "PUNCT-SEMICOLON", "G", "warn", "Semicolon; split into two sentences unless comma-heavy list", excerpt))
    if RE_CURLY.search(clean):
        out.append(Finding(no, "PUNCT-CURLY", "G", "warn", "Curly quotes/apostrophes; use straight ASCII quotes", excerpt))
    if RE_BOLD_LABEL.match(raw):
        out.append(Finding(no, "FMT-BOLD-LABEL", "D", "warn", "Bold lead-in list label; use prose or plain list", raw.strip()[:90]))
    if RE_ARROW.search(clean):
        out.append(Finding(no, "FMT-ARROW", "D", "warn", "Decorative '→' arrow in prose", excerpt))
    for rx, rule, cat, msg in TELL_PATTERNS:
        if rx.search(clean):
            out.append(Finding(no, rule, cat, "warn", msg, excerpt))
    for term, swap in SLOP_SWAPS.items():
        if re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", low):
            out.append(Finding(no, "SLOP-WORD", "A", "warn", f"Stock AI term '{term}' -> {swap}", excerpt))
    for m in RE_PASSIVE.finditer(clean):
        if m.group(1).lower() not in NOT_PARTICIPLE:
            out.append(Finding(no, "STE-PASSIVE", "E", "warn", f"Possible passive voice '{m.group(0)}'; name the actor", excerpt))
    if RE_PERFECT.search(clean):
        out.append(Finding(no, "STE-PERFECT", "E", "warn", "Perfect tense; prefer simple past/present", excerpt))
    if RE_LATIN.search(clean):
        out.append(Finding(no, "STE-LATIN", "A", "warn", "Latin abbreviation (e.g./i.e./etc.); use plain English", excerpt))
    if mode == "strict":
        if RE_CONTRACTION.search(clean):
            out.append(Finding(no, "STE-CONTRACTION", "H", "warn", "Contraction not allowed in strict mode", excerpt))
        if RE_STRICT_MODAL.search(clean):
            out.append(Finding(no, "STE-MODAL", "C", "warn", "Strict mode allows only can/will/must", excerpt))
    return out


def compute_rubric(findings: list[Finding]) -> dict:
    cats = ("A", "B", "C", "D", "E", "F", "G", "H", "I")
    by_cat: dict[str, int] = {c: 0 for c in cats}
    for f in findings:
        if f.category in by_cat:
            by_cat[f.category] += 1
    scores = {c: (0 if n == 0 else 1 if n == 1 else 2 if n <= 3 else 3) for c, n in by_cat.items()}
    total = sum(scores.values())
    verdict = (
        "Human" if total <= 4 else
        "Likely Human" if total <= 8 else
        "Uncertain" if total <= 13 else
        "Likely AI" if total <= 19 else "AI"
    )
    return {"total": total, "max": 27, "verdict": verdict, "categories": scores}


def analyze_text(text: str, mode: Mode) -> dict:
    raw_lines = text.splitlines()
    prose_rows, _ = scan_markdown(text)
    paras = extract_paragraphs(prose_rows)
    findings: list[Finding] = []
    sent_lengths: list[int] = []
    slack = 0 if mode == "strict" else 3

    for start, para in paras:
        sents = split_sentences(para)
        if len(sents) > 6:
            findings.append(Finding(start, "STE-PARA-LEN", "D", "warn", f"{len(sents)} sentences in paragraph (max 6)", para[:90]))
        for s in sents:
            wc = count_words(s)
            sent_lengths.append(wc)
            first = (RE_WORD.findall(s) or [""])[0].lower()
            limit = 20 if first in IMPERATIVE_STARTERS else 25
            if wc > limit + slack:
                findings.append(Finding(start, "STE-SENT-LEN", "D", "warn", f"{wc} words (max {limit})", s[:90]))
            m = RE_TRAILING_COND.search(s)
            if m and m.start() >= 4 and not re.match(r"^(?:if|when)\b", s, re.I):
                findings.append(Finding(start, "STE-TRAILING-COND", "D", "warn", "Put condition ('if'/'when') before command", s[:90]))

    for no, raw, clean in prose_rows:
        if clean.strip():
            findings.extend(_check_line_patterns(no, raw, clean, mode))

    all_clean = "\n".join(c for _, _, c in prose_rows if c.strip())
    for group_name, rx in ROTATION_GROUPS:
        stems = {m.group(1).lower().rstrip("s") for m in rx.finditer(all_clean)}
        if len(stems) > 1:
            findings.append(Finding(1, "STE-SYNONYM-ROTATION", "A", "warn", f"Synonym rotation ({group_name}): {', '.join(sorted(stems))}", group_name))

    total_words = len(RE_WORD.findall(all_clean))
    stats, burst_findings = _check_burstiness(sent_lengths, total_words)
    findings.extend(burst_findings)

    filtered = [f for f in findings if not _is_ignored(f.rule, f.line, raw_lines)]
    filtered.sort(key=lambda f: (f.line, f.rule))
    return {"stats": stats, "rubric": compute_rubric(filtered), "findings": filtered}


def _extract_anchors(text: str) -> dict:
    prose_rows, fenced = scan_markdown(text)
    inline_code: list[tuple[int, str]] = []
    urls: list[tuple[int, str]] = []
    numbers: list[tuple[int, str]] = []
    quotes: list[tuple[int, str]] = []
    hedges_src: list[tuple[int, str]] = []
    hedges_ok: list[str] = []
    prose_words: list[str] = []

    for no, raw, _ in prose_rows:
        for m in RE_INLINE_CODE.finditer(raw):
            inline_code.append((no, m.group(1)))
        no_code = RE_INLINE_CODE.sub(" ", raw)
        for m in RE_CLI_FLAG.finditer(no_code):
            inline_code.append((no, m.group(0)))
        no_code = RE_CLI_FLAG.sub(" ", no_code)
        for m in RE_MD_LINK.finditer(no_code):
            urls.append((no, m.group(1).strip()))
        no_links = RE_MD_LINK.sub(" ", no_code)
        for m in RE_URL.finditer(no_links):
            urls.append((no, m.group(0).rstrip(".,;:!?")))
        clean = RE_URL.sub(" ", no_links)
        for m in RE_QUOTE.finditer(clean):
            quotes.append((no, (m.group(1) or m.group(2) or "").strip()))
        no_quotes = RE_QUOTE.sub(" ", clean)
        num_line = re.sub(r"^\s*(?:>\s*)*(?:\d+[.)])\s+", "", clean)
        for m in RE_NUMBER.finditer(num_line):
            numbers.append((no, m.group(0).lower()))
        for m in RE_HEDGE_SRC.finditer(clean):
            hedges_src.append((no, m.group(0).lower()))
        for m in RE_HEDGE_OK.finditer(clean):
            hedges_ok.append(m.group(0).lower())
        prose_words.extend(w.lower() for w in RE_WORD.findall(no_quotes))

    return {
        "fenced": fenced, "inline_code": inline_code, "urls": urls, "numbers": numbers,
        "quotes": quotes, "hedges_src": hedges_src, "hedges_ok": hedges_ok, "words": prose_words,
    }


def compare_texts(original: str, rewrite: str) -> tuple[list[Finding], dict]:
    """Check fact/code fidelity (ste80) + 5-gram Jaccard / 8-word verbatim overlap (Turnitout)."""
    orig, rew = _extract_anchors(original), _extract_anchors(rewrite)
    findings: list[Finding] = []

    def check_bag(key: str, rule: str, label: str) -> None:
        pool = Counter(val for _, val in rew[key] if val)
        for line, val in orig[key]:
            if not val:
                continue
            if pool[val] > 0:
                pool[val] -= 1
            else:
                findings.append(Finding(line, rule, "E", "error", f"{label} '{val[:60]}' dropped or altered", val[:80]))

    check_bag("fenced", "FIDELITY-CODE", "fenced code block")
    check_bag("inline_code", "FIDELITY-CODE", "inline code/flag")
    check_bag("urls", "FIDELITY-URL", "URL/link")
    check_bag("numbers", "FIDELITY-NUMBER", "number/unit")
    check_bag("quotes", "FIDELITY-QUOTE", "quoted text")
    if orig["hedges_src"] and not rew["hedges_ok"]:
        ln, tok = orig["hedges_src"][0]
        findings.append(Finding(ln, "FIDELITY-CERTAINTY", "C", "error", f"uncertainty hedge '{tok}' dropped without qualifier", tok))

    orig_5 = {tuple(orig["words"][i:i + 5]) for i in range(max(0, len(orig["words"]) - 4))}
    rew_5 = {tuple(rew["words"][i:i + 5]) for i in range(max(0, len(rew["words"]) - 4))}
    jaccard = round(len(orig_5 & rew_5) / max(1, len(orig_5 | rew_5)), 3) if (orig_5 or rew_5) else 0.0

    orig_8 = {tuple(orig["words"][i:i + 8]) for i in range(max(0, len(orig["words"]) - 7))}
    rew_8 = [tuple(rew["words"][i:i + 8]) for i in range(max(0, len(rew["words"]) - 7))]
    hits_8 = [span for span in rew_8 if span in orig_8]
    if hits_8:
        sample = " ".join(hits_8[0])
        findings.append(Finding(1, "OVERLAP-8GRAM", "D", "warn", f"{len(hits_8)} verbatim >=8-word prose span(s) copied from original", sample))

    findings.sort(key=lambda f: (f.line, f.rule))
    return findings, {"jaccard_5gram": jaccard, "verbatim_8gram_hits": len(hits_8)}


def parse_args(argv: list[str]) -> Config:
    ap = argparse.ArgumentParser(description="Human-prose grader (AI tells, STE-80, burstiness, 0-27 rubric, fidelity).")
    ap.add_argument("files", nargs="*", help="Markdown/text files to check, or '-' for stdin")
    ap.add_argument("--strict", action="store_true", help="Strict STE limits (no slack, no contractions, can/will/must only)")
    ap.add_argument("--compare", nargs=2, metavar=("ORIGINAL", "REWRITE"), help="Check fidelity + n-gram overlap between original and rewrite")
    ap.add_argument("--max-score", type=int, default=8, help="Max allowed rubric score before exit 1 (default: 8 = Likely Human)")
    ap.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    ns = ap.parse_args(argv)
    if ns.compare and ns.files:
        ap.error("--compare cannot be combined with positional files")
    if not ns.compare and not ns.files:
        ap.error("provide at least one file (or '-') or --compare ORIGINAL REWRITE")
    return Config(
        files=tuple(ns.files), mode="strict" if ns.strict else "default",
        compare=tuple(ns.compare) if ns.compare else None, max_score=ns.max_score, as_json=ns.as_json,
    )


def _read_text(path: str) -> str:
    return sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    cfg = parse_args(sys.argv[1:] if argv is None else argv)

    if cfg.compare:
        orig_p, rew_p = cfg.compare
        findings, overlap = compare_texts(_read_text(orig_p), _read_text(rew_p))
        if cfg.as_json:
            print(json.dumps({"original": orig_p, "rewrite": rew_p, "overlap": overlap, "findings": [asdict(f) for f in findings]}, indent=2))
        else:
            print(f"Compare {orig_p} -> {rew_p} | 5-gram Jaccard: {overlap['jaccard_5gram']} | 8-word hits: {overlap['verbatim_8gram_hits']} | Findings: {len(findings)}")
            for f in findings:
                print(f"  {f.severity.upper():5} L{f.line:<4} [{f.rule}] {f.message}")
        return 1 if any(f.severity == "error" for f in findings) else 0

    exit_code = 0
    json_reports: list[dict] = []
    for path in cfg.files:
        res = analyze_text(_read_text(path), cfg.mode)
        rubric = res["rubric"]
        if rubric["total"] > cfg.max_score:
            exit_code = 1
        if cfg.as_json:
            json_reports.append({"file": path, "stats": res["stats"], "rubric": rubric, "findings": [asdict(f) for f in res["findings"]]})
            continue
        st = res["stats"]
        print(f"{path}: {rubric['total']}/27 ({rubric['verdict']}) | {st['words']}w, {st['sentences']} sents, avg {st['mean']}w, stdev {st['stdev']}, range {st['range']}, mid {st['mid_band_pct']}%")
        for f in res["findings"]:
            print(f"  L{f.line:<4} [{f.category}:{f.rule}] {f.message}")

    if cfg.as_json:
        print(json.dumps(json_reports, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
