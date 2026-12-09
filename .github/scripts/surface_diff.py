#!/usr/bin/env python3
"""Dolos 3-Bucket Public Surface Diff Tool.

Compares two git revisions (or a working tree against a base ref) and reports
additions, modifications, and removals across the three surface buckets that
matter most for reviewing PRs (especially pre-mainnet Dijkstra / Leios work):

  1. user_surface   - CLI flags/subcommands, dolos.toml config, HTTP/RPC/gRPC/Ouroboros APIs
  2. core_contracts - dolos-core & stelae `pub` APIs, Cargo features, non-dev dependencies
  3. storage_schema - Cardano ledger model CBOR/entities, redb3/fjall schemas, Stelae wire format

Zero external dependencies (Python 3.11+ stdlib only, using `tomllib`).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------

def git(*args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def git_changed_files(base: str, head: str) -> list[str]:
    if head == "WORKTREE":
        out = git("diff", "--name-only", base)
        untracked = git("ls-files", "--others", "--exclude-standard")
        files = set(out.splitlines()) | set(untracked.splitlines())
        return sorted(f for f in files if f)
    out = git("diff", "--name-only", base, head)
    return sorted(f for f in out.splitlines() if f)


def git_ls_tree(rev: str, prefixes: tuple[str, ...]) -> list[str]:
    if rev == "WORKTREE":
        results: list[str] = []
        root = Path(".")
        for prefix in prefixes:
            p = root / prefix
            if p.is_file():
                results.append(prefix)
            elif p.is_dir():
                for child in sorted(p.rglob("*")):
                    if child.is_file():
                        results.append(child.as_posix())
        return sorted(set(results))

    out = git("ls-tree", "-r", "--name-only", rev, "--", *prefixes, check=False)
    return sorted(f for f in out.splitlines() if f)


def git_read_file(rev: str, path: str) -> str | None:
    if rev == "WORKTREE":
        p = Path(path)
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8", errors="replace")
    proc = subprocess.run(
        ["git", "show", f"{rev}:{path}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


# ---------------------------------------------------------------------------
# Lightweight Rust lexical / structural helpers
# ---------------------------------------------------------------------------

def strip_rust_comments(src: str) -> str:
    """Strip // and nested /* */ comments while preserving string/char literals."""
    out: list[str] = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        # Line comment
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                i += 1
            continue
        # Block comment (supports nesting)
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if src[i] == "/" and i + 1 < n and src[i + 1] == "*":
                    depth += 1
                    i += 2
                elif src[i] == "*" and i + 1 < n and src[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    if src[i] == "\n":
                        out.append("\n")
                    i += 1
            out.append(" ")
            continue
        # Raw string r#"..."# or br#"..."#
        if (ch == "r" or (ch == "b" and i + 1 < n and src[i + 1] == "r")) and i + 1 < n:
            j = i + (2 if ch == "b" else 1)
            hashes = 0
            while j < n and src[j] == "#":
                hashes += 1
                j += 1
            if j < n and src[j] == '"':
                start = i
                j += 1
                end_seq = '"' + "#" * hashes
                end_idx = src.find(end_seq, j)
                if end_idx == -1:
                    out.append(src[start:])
                    break
                end_idx += len(end_seq)
                out.append(src[start:end_idx])
                i = end_idx
                continue
        # Char literal like '"' or '\''
        if ch == "'" and i + 2 < n:
            if src[i + 1] == "\\" and i + 3 < n and src[i + 3] == "'":
                out.append(src[i : i + 4])
                i += 4
                continue
            if src[i + 1] != "\\" and src[i + 1] != "'" and src[i + 2] == "'":
                out.append(src[i : i + 3])
                i += 3
                continue
        # Normal string literal
        if ch == '"':
            start = i
            i += 1
            while i < n:
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == '"':
                    i += 1
                    break
                i += 1
            out.append(src[start:i])
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def find_matching_delim(src: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    """Return index of matching closing delimiter, respecting strings."""
    depth = 0
    i = open_idx
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == "'" and i + 2 < n:
            if src[i + 1] == "\\" and i + 3 < n and src[i + 3] == "'":
                i += 4
                continue
            if src[i + 1] != "\\" and src[i + 1] != "'" and src[i + 2] == "'":
                i += 3
                continue
        if ch == '"':
            i += 1
            while i < n:
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n - 1


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def parse_attributes_before(src: str, item_start: int) -> list[str]:
    """Scan backwards from item_start to collect contiguous #[...] attributes."""
    attrs: list[str] = []
    pos = item_start
    while pos > 0:
        pos -= 1
        while pos >= 0 and src[pos] in " \t\r\n":
            pos -= 1
        if pos < 0 or src[pos] != "]":
            break
        # Find matching '[' scanning backward
        depth = 0
        j = pos
        while j >= 0:
            if src[j] == "]":
                depth += 1
            elif src[j] == "[":
                depth -= 1
                if depth == 0:
                    break
            j -= 1
        if j <= 0 or src[j - 1] != "#":
            break
        # Ignore inner attributes `#![...]`
        if j >= 2 and src[j - 1] == "!" and src[j - 2] == "#":
            break
        attrs.append(normalize_ws(src[j - 1 : pos + 1]))
        pos = j - 1
    attrs.reverse()
    return attrs


def extract_feature_cfg(attrs: list[str]) -> list[str]:
    feats: list[str] = []
    for attr in attrs:
        if attr.startswith("#[cfg("):
            for m in re.finditer(r'feature\s*=\s*"([^"]+)"', attr):
                feats.append(m.group(1))
    return sorted(set(feats))


def is_cfg_test(attrs: list[str]) -> bool:
    return any(re.search(r"#\[cfg\([^)]*\btest\b", a) for a in attrs)


def strip_cfg_test_blocks(src: str) -> str:
    """Remove #[cfg(test)] items (modules, fns, impls) from comment-stripped Rust."""
    cleaned = strip_rust_comments(src)
    out: list[str] = []
    i = 0
    n = len(cleaned)
    pattern = re.compile(r"#\[cfg\([^)]*\btest\b[^)]*\)\]")
    while i < n:
        m = pattern.search(cleaned, i)
        if not m:
            out.append(cleaned[i:])
            break
        out.append(cleaned[i : m.start()])
        # Skip past chained attributes, then skip the attached item body
        j = m.end()
        while j < n:
            while j < n and cleaned[j] in " \t\r\n":
                j += 1
            if j + 1 < n and cleaned[j] == "#" and cleaned[j + 1] == "[":
                end_attr = find_matching_delim(cleaned, j + 1, "[", "]")
                j = end_attr + 1
                continue
            break
        # Now skip until ';' or matching '{...}'
        while j < n:
            if cleaned[j] == "{":
                j = find_matching_delim(cleaned, j, "{", "}") + 1
                break
            if cleaned[j] == ";":
                j += 1
                break
            j += 1
        i = j
    return "".join(out)


def split_top_level_commas(body: str) -> list[str]:
    """Split a struct/enum body on top-level commas, respecting (), [], {}, <> and strings."""
    parts: list[str] = []
    cur: list[str] = []
    depth_paren = depth_brack = depth_brace = depth_angle = 0
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == '"':
            start = i
            i += 1
            while i < n:
                if body[i] == "\\":
                    i += 2
                    continue
                if body[i] == '"':
                    i += 1
                    break
                i += 1
            cur.append(body[start:i])
            continue
        if ch == "(":
            depth_paren += 1
        elif ch == ")":
            depth_paren = max(0, depth_paren - 1)
        elif ch == "[":
            depth_brack += 1
        elif ch == "]":
            depth_brack = max(0, depth_brack - 1)
        elif ch == "{":
            depth_brace += 1
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
        elif ch == "<":
            depth_angle += 1
        elif ch == ">" and (i == 0 or body[i - 1] != "-"):
            depth_angle = max(0, depth_angle - 1)
        elif (
            ch == ","
            and depth_paren == 0
            and depth_brack == 0
            and depth_brace == 0
            and depth_angle == 0
        ):
            item = "".join(cur).strip()
            if item:
                parts.append(item)
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def parse_item_attrs_and_rest(entry: str) -> tuple[list[str], str]:
    """Split leading #[...] attributes from a field or enum variant entry."""
    attrs: list[str] = []
    i = 0
    n = len(entry)
    while i < n:
        while i < n and entry[i] in " \t\r\n":
            i += 1
        if i + 1 < n and entry[i] == "#" and entry[i + 1] == "[":
            end = find_matching_delim(entry, i + 1, "[", "]")
            attrs.append(normalize_ws(entry[i : end + 1]))
            i = end + 1
            continue
        break
    return attrs, normalize_ws(entry[i:])


def filter_attrs(attrs: list[str], prefixes: tuple[str, ...]) -> list[str]:
    return [a for a in attrs if any(a.startswith(p) for p in prefixes)]


def iter_top_level_items(src: str) -> list[tuple[int, str]]:
    """Yield (start_index, brace_depth_0_chunk) is overkill; instead track brace depth."""
    # Helper returning list of (pos_of_keyword, visibility, kind, name, header, body, attrs)
    items: list[dict[str, Any]] = []
    # Walk at brace depth 0 (and also inside `pub mod foo { ... }`? Keep depth 0 + inline pub mods)
    i = 0
    n = len(src)
    depth = 0
    mod_stack: list[tuple[int, str, list[str]]] = []

    item_re = re.compile(
        r"\b(?P<vis>pub(?:\s*\([^)]*\))?\s+)?"
        r"(?P<quals>(?:async\s+|unsafe\s+|const\s+)*)"
        r"(?P<kind>struct|enum|trait|fn|type|const|mod|use|impl)\b"
    )

    while i < n:
        ch = src[i]
        if ch == "'" and i + 2 < n:
            if src[i + 1] == "\\" and i + 3 < n and src[i + 3] == "'":
                i += 4
                continue
            if src[i + 1] != "\\" and src[i + 1] != "'" and src[i + 2] == "'":
                i += 3
                continue
        if ch == '"':
            i += 1
            while i < n:
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "{":
            depth += 1
            i += 1
            continue
        if ch == "}":
            if mod_stack and mod_stack[-1][0] == depth:
                mod_stack.pop()
            depth = max(0, depth - 1)
            i += 1
            continue

        # Only parse items at top-level or directly inside an inline mod block
        expected_depth = mod_stack[-1][0] if mod_stack else 0
        if depth == expected_depth:
            m = item_re.match(src, i)
            if m:
                vis_raw = (m.group("vis") or "").strip()
                quals = normalize_ws(m.group("quals") or "")
                kind = m.group("kind")
                attrs = parse_attributes_before(src, m.start())
                if is_cfg_test(attrs):
                    # Skip entire item
                    j = m.end()
                    while j < n and src[j] not in "{;":
                        j += 1
                    if j < n and src[j] == "{":
                        i = find_matching_delim(src, j, "{", "}") + 1
                    else:
                        i = j + 1
                    continue

                is_pub = vis_raw == "pub"
                feats = sorted(
                    set(extract_feature_cfg(attrs))
                    | {f for _, _, mf in mod_stack for f in mf}
                )
                mod_prefix = "::".join(name for _, name, _ in mod_stack)

                # Extract rest of item header/body
                j = m.end()
                if kind == "use":
                    semi = src.find(";", j)
                    if semi == -1:
                        break
                    use_text = normalize_ws(src[j:semi])
                    if is_pub:
                        items.append(
                            {
                                "vis": vis_raw,
                                "is_pub": True,
                                "kind": "use",
                                "name": use_text,
                                "mod_prefix": mod_prefix,
                                "header": f"pub use {use_text}",
                                "body": "",
                                "attrs": attrs,
                                "features": feats,
                            }
                        )
                    i = semi + 1
                    continue

                if kind == "impl":
                    # Find opening '{' for impl block
                    p_depth = b_depth = a_depth = 0
                    body_open = -1
                    while j < n:
                        c = src[j]
                        if c == '"':
                            j += 1
                            while j < n:
                                if src[j] == "\\":
                                    j += 2
                                    continue
                                if src[j] == '"':
                                    j += 1
                                    break
                                j += 1
                            continue
                        if c == "(":
                            p_depth += 1
                        elif c == ")":
                            p_depth = max(0, p_depth - 1)
                        elif c == "[":
                            b_depth += 1
                        elif c == "]":
                            b_depth = max(0, b_depth - 1)
                        elif c == "<":
                            a_depth += 1
                        elif c == ">" and (j == 0 or src[j - 1] != "-"):
                            a_depth = max(0, a_depth - 1)
                        elif p_depth == 0 and b_depth == 0 and a_depth == 0 and c == "{":
                            body_open = j
                            break
                        j += 1
                    if body_open == -1:
                        i = j + 1
                        continue
                    body_close = find_matching_delim(src, body_open, "{", "}")
                    impl_header = normalize_ws(src[m.start() : body_open])
                    impl_body = src[body_open + 1 : body_close]
                    # Inherent impls have no top-level ` for ` before `where`
                    header_pre_where = re.split(r"\bwhere\b", impl_header, maxsplit=1)[0]
                    if not re.search(r"\bfor\b", header_pre_where):
                        # Extract target type name (strip leading `unsafe? impl(<...>)?`)
                        target = re.sub(r"^(?:unsafe\s+)?impl\s*", "", header_pre_where)
                        if target.startswith("<"):
                            end_g = find_matching_delim(target, 0, "<", ">")
                            target = target[end_g + 1 :].strip()
                        target_name = re.sub(r"<.*$", "", target).strip()
                        if target_name:
                            items.append(
                                {
                                    "vis": "",
                                    "is_pub": True,
                                    "quals": quals,
                                    "kind": "impl",
                                    "name": target_name,
                                    "mod_prefix": mod_prefix,
                                    "header": impl_header,
                                    "body": impl_body,
                                    "attrs": attrs,
                                    "features": feats,
                                }
                            )
                    i = body_close + 1
                    continue

                # Skip whitespace after keyword before identifier
                while j < n and src[j] in " \t\r\n":
                    j += 1
                name_m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)", src[j:])
                if not name_m:
                    i = m.end()
                    continue
                name = name_m.group(1)
                j += name_m.end()

                # Find '{' or ';' (respecting generics, parens, strings, where clauses)
                p_depth = b_depth = a_depth = 0
                body = ""
                body_open = -1
                while j < n:
                    c = src[j]
                    if c == '"':
                        j += 1
                        while j < n:
                            if src[j] == "\\":
                                j += 2
                                continue
                            if src[j] == '"':
                                j += 1
                                break
                            j += 1
                        continue
                    if c == "(":
                        p_depth += 1
                    elif c == ")":
                        p_depth = max(0, p_depth - 1)
                    elif c == "[":
                        b_depth += 1
                    elif c == "]":
                        b_depth = max(0, b_depth - 1)
                    elif c == "<":
                        a_depth += 1
                    elif c == ">" and (j == 0 or src[j - 1] != "-"):
                        a_depth = max(0, a_depth - 1)
                    elif p_depth == 0 and b_depth == 0 and a_depth == 0 and c in "{;":
                        if c == "{":
                            body_open = j
                        break
                    j += 1

                header = normalize_ws(src[m.start() : j])

                if kind == "mod" and body_open != -1:
                    if is_pub:
                        items.append(
                            {
                                "vis": vis_raw,
                                "is_pub": True,
                                "kind": "mod",
                                "name": name,
                                "mod_prefix": mod_prefix,
                                "header": f"pub mod {name}",
                                "body": "",
                                "attrs": attrs,
                                "features": feats,
                            }
                        )
                    # Descend into inline mod
                    depth += 1
                    mod_stack.append((depth, name, feats))
                    i = body_open + 1
                    continue

                if body_open != -1:
                    body_close = find_matching_delim(src, body_open, "{", "}")
                    body = src[body_open + 1 : body_close]
                    next_i = body_close + 1
                else:
                    next_i = min(j + 1, n)

                items.append(
                    {
                        "vis": vis_raw,
                        "is_pub": is_pub,
                        "quals": quals,
                        "kind": kind,
                        "name": name,
                        "mod_prefix": mod_prefix,
                        "header": header,
                        "body": body,
                        "attrs": attrs,
                        "features": feats,
                    }
                )
                i = next_i
                continue
        i += 1
    return items


def extract_trait_members(body: str) -> list[str]:
    """Extract normalized method & associated type/const signatures from a trait body."""
    members: list[str] = []
    i = 0
    n = len(body)
    member_re = re.compile(r"\b(?:async\s+|unsafe\s+)?(?:fn|type|const)\s+[A-Za-z_][A-Za-z0-9_]*")
    while i < n:
        m = member_re.search(body, i)
        if not m:
            break
        start = m.start()
        j = m.end()
        p_depth = b_depth = a_depth = 0
        while j < n:
            c = body[j]
            if c == "(":
                p_depth += 1
            elif c == ")":
                p_depth = max(0, p_depth - 1)
            elif c == "[":
                b_depth += 1
            elif c == "]":
                b_depth = max(0, b_depth - 1)
            elif c == "<":
                a_depth += 1
            elif c == ">" and (j == 0 or body[j - 1] != "-"):
                a_depth = max(0, a_depth - 1)
            elif p_depth == 0 and b_depth == 0 and a_depth == 0 and c in "{;":
                sig = normalize_ws(body[start:j])
                if c == "{":
                    sig += " { ... }"
                    j = find_matching_delim(body, j, "{", "}") + 1
                else:
                    sig += ";"
                    j += 1
                members.append(sig)
                break
            j += 1
        i = max(j, m.end())
    return members


def extract_impl_pub_members(body: str) -> list[tuple[str, str, list[str]]]:
    """Extract truly `pub` fn/const/type signatures from an inherent impl block."""
    members: list[tuple[str, str, list[str]]] = []
    i = 0
    n = len(body)
    depth = 0
    member_re = re.compile(
        r"\b(?P<vis>pub(?:\s*\([^)]*\))?\s+)"
        r"(?:(?:async|unsafe|const|extern\s+\"[^\"]+\")\s+)*"
        r"(?P<kind>fn|const|type)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    )
    while i < n:
        ch = body[i]
        if ch == '"':
            i += 1
            while i < n:
                if body[i] == "\\":
                    i += 2
                    continue
                if body[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "{":
            depth += 1
            i += 1
            continue
        if ch == "}":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0:
            m = member_re.match(body, i)
            if m:
                vis = m.group("vis").strip()
                attrs = parse_attributes_before(body, m.start())
                if is_cfg_test(attrs):
                    j = m.end()
                    while j < n and body[j] not in "{;":
                        j += 1
                    if j < n and body[j] == "{":
                        i = find_matching_delim(body, j, "{", "}") + 1
                    else:
                        i = j + 1
                    continue
                j = m.end()
                p_depth = b_depth = a_depth = 0
                while j < n:
                    c = body[j]
                    if c == '"':
                        j += 1
                        while j < n:
                            if body[j] == "\\":
                                j += 2
                                continue
                            if body[j] == '"':
                                j += 1
                                break
                            j += 1
                        continue
                    if c == "(":
                        p_depth += 1
                    elif c == ")":
                        p_depth = max(0, p_depth - 1)
                    elif c == "[":
                        b_depth += 1
                    elif c == "]":
                        b_depth = max(0, b_depth - 1)
                    elif c == "<":
                        a_depth += 1
                    elif c == ">" and (j == 0 or body[j - 1] != "-"):
                        a_depth = max(0, a_depth - 1)
                    elif p_depth == 0 and b_depth == 0 and a_depth == 0 and c in "{;":
                        if vis == "pub":
                            sig = normalize_ws(body[m.start() : j])
                            feats = extract_feature_cfg(attrs)
                            members.append((m.group("name"), sig, feats))
                        if c == "{":
                            j = find_matching_delim(body, j, "{", "}") + 1
                        else:
                            j += 1
                        break
                    j += 1
                i = max(j, m.end())
                continue
        i += 1
    return members


def module_path_from_file(path: str, crate_root: str) -> str:
    rel = path[len(crate_root) :].lstrip("/")
    if rel.endswith("/mod.rs"):
        rel = rel[: -len("/mod.rs")]
    elif rel == "lib.rs":
        rel = ""
    elif rel.endswith(".rs"):
        rel = rel[: -len(".rs")]
    return rel.replace("/", "::")


def format_features_tag(features: list[str]) -> str:
    return f" [cfg(feature: {', '.join(features)})]" if features else ""


def filter_paths(files: list[str], only_files: set[str] | None) -> list[str]:
    if only_files is None:
        return files
    return [f for f in files if f in only_files]


# ---------------------------------------------------------------------------
# Bucket 1: User-Facing Surface Extractors
# ---------------------------------------------------------------------------

def extract_cli_surface(rev: str, only_files: set[str] | None = None) -> dict[str, str]:
    """Extract clap Parser / Subcommand / Args definitions from src/bin/dolos."""
    surface: dict[str, str] = {}
    files = filter_paths(
        [f for f in git_ls_tree(rev, ("src/bin/dolos",)) if f.endswith(".rs")],
        only_files,
    )
    for path in files:
        raw = git_read_file(rev, path)
        if not raw:
            continue
        src = strip_cfg_test_blocks(raw)
        mod = module_path_from_file(path, "src/bin/dolos") or "main"
        for item in iter_top_level_items(src):
            if item["kind"] not in ("struct", "enum"):
                continue
            derives = " ".join(a for a in item["attrs"] if "derive(" in a)
            if not re.search(r"\b(Parser|Subcommand|Args|ValueEnum)\b", derives):
                continue
            clap_attrs = filter_attrs(item["attrs"], ("#[command(", "#[clap(", "#[cfg("))
            prefix = f"{mod}::{item['name']}"
            if item["mod_prefix"]:
                prefix = f"{mod}::{item['mod_prefix']}::{item['name']}"
            feat_tag = format_features_tag(item["features"])
            surface[f"cli:{prefix}"] = (
                f"{item['kind']} {item['name']}"
                + (f" {' '.join(clap_attrs)}" if clap_attrs else "")
                + feat_tag
            )
            if item["body"]:
                for entry in split_top_level_commas(item["body"]):
                    e_attrs, rest = parse_item_attrs_and_rest(entry)
                    if is_cfg_test(e_attrs) or not rest:
                        continue
                    e_clap = filter_attrs(
                        e_attrs, ("#[arg(", "#[command(", "#[clap(", "#[value(", "#[cfg(")
                    )
                    e_feats = extract_feature_cfg(e_attrs)
                    e_tag = format_features_tag(sorted(set(item["features"]) | set(e_feats)))
                    # Key by field or variant name
                    m = re.match(r"(?:pub(?:\([^)]*\))?\s+)?([A-Za-z_][A-Za-z0-9_]*)", rest)
                    member_name = m.group(1) if m else rest[:40]
                    surface[f"cli:{prefix}.{member_name}"] = (
                        (f"{' '.join(e_clap)} " if e_clap else "") + rest + e_tag
                    )
    return surface


def extract_config_surface(rev: str) -> dict[str, str]:
    """Extract dolos.toml schema from crates/core/src/config.rs."""
    surface: dict[str, str] = {}
    path = "crates/core/src/config.rs"
    raw = git_read_file(rev, path)
    if not raw:
        return surface
    src = strip_cfg_test_blocks(raw)
    for item in iter_top_level_items(src):
        if not item["is_pub"] or item["kind"] not in ("struct", "enum"):
            continue
        serde_attrs = filter_attrs(item["attrs"], ("#[serde(", "#[cfg("))
        name = f"{item['mod_prefix']}::{item['name']}" if item["mod_prefix"] else item["name"]
        feat_tag = format_features_tag(item["features"])
        surface[f"config:{name}"] = (
            f"{item['header']}"
            + (f" {' '.join(serde_attrs)}" if serde_attrs else "")
            + feat_tag
        )
        if item["body"]:
            for entry in split_top_level_commas(item["body"]):
                e_attrs, rest = parse_item_attrs_and_rest(entry)
                if is_cfg_test(e_attrs) or not rest:
                    continue
                if item["kind"] == "struct" and not re.match(r"^pub\s+", rest):
                    # Still track private serde fields if deserialized, unless #[serde(skip)] / skip_deserializing
                    if any(re.search(r"\bskip\b|\bskip_deserializing\b", a) for a in e_attrs):
                        continue
                e_serde = filter_attrs(e_attrs, ("#[serde(", "#[cfg("))
                m = re.match(r"(?:pub(?:\([^)]*\))?\s+)?([A-Za-z_][A-Za-z0-9_]*)", rest)
                member_name = m.group(1) if m else rest[:40]
                surface[f"config:{name}.{member_name}"] = (
                    (f"{' '.join(e_serde)} " if e_serde else "") + rest
                )
    return surface


def extract_network_apis(rev: str, only_files: set[str] | None = None) -> dict[str, str]:
    """Extract minibf routes, minikupo routes, TRP RPC methods, gRPC services & RPCs, Ouroboros."""
    surface: dict[str, str] = {}

    # 1. minibf & minikupo HTTP routes
    for service, path in (
        ("minibf", "crates/minibf/src/lib.rs"),
        ("minikupo", "crates/minikupo/src/lib.rs"),
    ):
        if only_files is not None and path not in only_files:
            continue
        raw = git_read_file(rev, path)
        if not raw:
            continue
        src = strip_cfg_test_blocks(raw)
        for m in re.finditer(
            r'\.route\(\s*"([^"]+)"\s*,\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\(([^)]*)\)',
            src,
            re.DOTALL,
        ):
            route_path = m.group(1)
            method = m.group(2).upper()
            handler = normalize_ws(m.group(3))
            surface[f"http:{service}:{method} {route_path}"] = f"{method} {route_path} -> {handler}"

    # 2. TRP JSON-RPC methods
    if only_files is None or "crates/trp/src/lib.rs" in only_files:
        trp_raw = git_read_file(rev, "crates/trp/src/lib.rs")
        if trp_raw:
            src = strip_cfg_test_blocks(trp_raw)
            for m in re.finditer(
                r'(?:\.register_(?:async_)?method\(\s*|\bregister\(\s*&mut\s+\w+\s*,\s*)"([^"]+)"',
                src,
            ):
                method_name = m.group(1)
                surface[f"trp:{method_name}"] = f"jsonrpc {method_name}"

    # 3. gRPC services & RPC methods
    if only_files is None or "src/serve/grpc/mod.rs" in only_files:
        grpc_mod = git_read_file(rev, "src/serve/grpc/mod.rs")
        if grpc_mod:
            src = strip_cfg_test_blocks(grpc_mod)
            for m in re.finditer(r"\.add_service\(", src):
                open_paren = m.end() - 1
                close_paren = find_matching_delim(src, open_paren, "(", ")")
                svc = normalize_ws(src[open_paren + 1 : close_paren])
                surface[f"grpc:service:{svc}"] = f"add_service({svc})"

    grpc_files = filter_paths(
        [
            f
            for f in git_ls_tree(rev, ("src/serve/grpc",))
            if f.endswith(".rs") and ("/v1" in f)
        ],
        only_files,
    )
    for path in grpc_files:
        raw = git_read_file(rev, path)
        if not raw:
            continue
        src = strip_cfg_test_blocks(raw)
        mod = module_path_from_file(path, "src/serve/grpc")
        for m in re.finditer(
            r"async\s+fn\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(\s*&self\s*,\s*request\s*:\s*Request<([^>]+)>",
            src,
        ):
            fn_name = m.group(1)
            req_ty = normalize_ws(m.group(2))
            surface[f"grpc:{mod}::{fn_name}"] = f"rpc {fn_name}(Request<{req_ty}>)"

    # 4. Ouroboros local state query arms
    for path in filter_paths(git_ls_tree(rev, ("src/serve/o7s_unix", "src/serve/o7s_win")), only_files):
        if not path.endswith("statequery.rs"):
            continue
        raw = git_read_file(rev, path)
        if not raw:
            continue
        src = strip_cfg_test_blocks(raw)
        for m in re.finditer(r"\b(?:BlockQuery|QueryV16|Request)::([A-Za-z0-9_]+)", src):
            q = m.group(0)
            surface[f"ouroboros:{q}"] = q

    return surface


# ---------------------------------------------------------------------------
# Bucket 2: Core & Cross-Crate Contracts Extractors
# ---------------------------------------------------------------------------

def extract_crate_pub_api(
    rev: str,
    crate_dir: str,
    crate_label: str,
    exclude_files: set[str] | None = None,
    only_files: set[str] | None = None,
) -> dict[str, str]:
    """Extract truly `pub` items from a crate's src/ tree."""
    surface: dict[str, str] = {}
    exclude_files = exclude_files or set()
    src_root = f"{crate_dir}/src"
    files = filter_paths(
        [
            f
            for f in git_ls_tree(rev, (src_root,))
            if f.endswith(".rs") and f not in exclude_files
        ],
        only_files,
    )
    for path in files:
        raw = git_read_file(rev, path)
        if not raw:
            continue
        src = strip_cfg_test_blocks(raw)
        mod = module_path_from_file(path, src_root)
        for item in iter_top_level_items(src):
            if not item["is_pub"]:
                continue
            parts = [p for p in (crate_label, mod, item["mod_prefix"], item["name"]) if p]
            fq = "::".join(parts)
            feat_tag = format_features_tag(item["features"])
            kind = item["kind"]

            if kind == "trait":
                surface[f"api:{fq}"] = f"{item['header']}{feat_tag}"
                for sig in extract_trait_members(item["body"]):
                    m_name = re.search(r"\b(?:fn|type|const)\s+([A-Za-z_][A-Za-z0-9_]*)", sig)
                    key_name = m_name.group(1) if m_name else sig[:40]
                    surface[f"api:{fq}::{key_name}"] = f"{sig}{feat_tag}"
            elif kind in ("struct", "enum"):
                surface[f"api:{fq}"] = f"{item['header']}{feat_tag}"
                if item["body"]:
                    for entry in split_top_level_commas(item["body"]):
                        e_attrs, rest = parse_item_attrs_and_rest(entry)
                        if is_cfg_test(e_attrs) or not rest:
                            continue
                        if kind == "struct" and not re.match(r"^pub\s+", rest):
                            continue
                        m_name = re.match(
                            r"(?:pub\s+)?([A-Za-z_][A-Za-z0-9_]*)", rest
                        )
                        member = m_name.group(1) if m_name else rest[:40]
                        surface[f"api:{fq}.{member}"] = f"{rest}{feat_tag}"
            elif kind == "impl":
                for m_name, sig, m_feats in extract_impl_pub_members(item["body"]):
                    all_feats = sorted(set(item["features"]) | set(m_feats))
                    m_tag = format_features_tag(all_feats)
                    surface[f"api:{fq}::{m_name}"] = f"{sig}{m_tag}"
            elif kind in ("fn", "type", "const", "mod"):
                surface[f"api:{fq}"] = f"{item['header']}{feat_tag}"
            elif kind == "use":
                use_mod = "::".join(p for p in (crate_label, mod, item["mod_prefix"]) if p)
                surface[f"api:{use_mod}::use({item['name']})"] = f"{item['header']}{feat_tag}"
    return surface


def format_dep_spec(spec: Any) -> str:
    if isinstance(spec, str):
        return spec
    if isinstance(spec, dict):
        pieces: list[str] = []
        for k in ("version", "git", "branch", "rev", "tag", "path", "workspace", "optional", "default-features", "features"):
            if k in spec:
                pieces.append(f"{k}={spec[k]!r}")
        return "{ " + ", ".join(pieces) + " }"
    return repr(spec)


def extract_cargo_contracts(rev: str, only_files: set[str] | None = None) -> dict[str, str]:
    """Extract Cargo features and non-dev dependencies across workspace Cargo.toml files."""
    surface: dict[str, str] = {}
    toml_files = filter_paths(
        ["Cargo.toml"]
        + [
            f
            for f in git_ls_tree(rev, ("crates",))
            if f.endswith("/Cargo.toml") and f.count("/") == 2
        ],
        only_files,
    )
    for path in toml_files:
        raw = git_read_file(rev, path)
        if not raw:
            continue
        try:
            data = tomllib.loads(raw)
        except tomllib.TOMLDecodeError:
            continue
        pkg_name = data.get("package", {}).get("name", path)
        for feat, val in sorted(data.get("features", {}).items()):
            surface[f"feature:{pkg_name}:{feat}"] = f"{feat} = {val!r}"
        for dep, spec in sorted(data.get("dependencies", {}).items()):
            # Skip internal path deps unless features/optional changed
            surface[f"dep:{pkg_name}:{dep}"] = f"{dep} = {format_dep_spec(spec)}"
        if path == "Cargo.toml":
            ws_deps = data.get("workspace", {}).get("dependencies", {})
            for dep, spec in sorted(ws_deps.items()):
                surface[f"dep:workspace:{dep}"] = f"{dep} = {format_dep_spec(spec)}"
    return surface


# ---------------------------------------------------------------------------
# Bucket 3: Persisted Storage & Wire-Format Schemas Extractors
# ---------------------------------------------------------------------------

def extract_storage_schemas(rev: str, only_files: set[str] | None = None) -> dict[str, str]:
    """Extract Cardano entity CBOR models, storage tables/keyspaces, and Stelae wire format."""
    surface: dict[str, str] = {}

    # 1. Cardano ledger entity & protocol-param models (CBOR tags, fields, variants, namespaces)
    model_files = filter_paths(
        [
            f
            for f in git_ls_tree(rev, ("crates/cardano/src/model",))
            if f.endswith(".rs") and not f.endswith("/testing.rs")
        ]
        + ["crates/cardano/src/eras.rs", "crates/cardano/src/migrate.rs"],
        only_files,
    )
    for path in model_files:
        raw = git_read_file(rev, path)
        if not raw:
            continue
        src = strip_cfg_test_blocks(raw)
        mod = module_path_from_file(path, "crates/cardano/src")
        for item in iter_top_level_items(src):
            if item["kind"] not in ("struct", "enum", "const"):
                continue
            if item["kind"] == "const" and "NAMESPACE" not in item["name"]:
                continue
            if not item["is_pub"] and item["kind"] != "const":
                continue
            cbor_attrs = filter_attrs(item["attrs"], ("#[cbor(", "#[n(", "#[b(", "#[serde("))
            fq = f"{mod}::{item['name']}"
            if item["kind"] == "const":
                surface[f"schema:cardano:{fq}"] = item["header"]
                continue
            surface[f"schema:cardano:{fq}"] = (
                f"{item['header']}" + (f" {' '.join(cbor_attrs)}" if cbor_attrs else "")
            )
            if item["body"]:
                for entry in split_top_level_commas(item["body"]):
                    e_attrs, rest = parse_item_attrs_and_rest(entry)
                    if is_cfg_test(e_attrs) or not rest:
                        continue
                    e_cbor = filter_attrs(e_attrs, ("#[n(", "#[b(", "#[cbor(", "#[serde("))
                    m_name = re.match(
                        r"(?:pub(?:\([^)]*\))?\s+)?([A-Za-z_][A-Za-z0-9_]*)", rest
                    )
                    member = m_name.group(1) if m_name else rest[:40]
                    surface[f"schema:cardano:{fq}.{member}"] = (
                        (f"{' '.join(e_cbor)} " if e_cbor else "") + rest
                    )

    # 2. redb3 table definitions
    for path in filter_paths(git_ls_tree(rev, ("crates/redb3/src",)), only_files):
        if not path.endswith(".rs"):
            continue
        raw = git_read_file(rev, path)
        if not raw:
            continue
        src = strip_cfg_test_blocks(raw)
        for m in re.finditer(
            r"(?:const|pub\s+const)\s+([A-Z0-9_]+)\s*:\s*((?:Multimap)?TableDefinition<[^>]+>)\s*=\s*(?:Multimap)?TableDefinition::new\(\s*\"([^\"]+)\"\s*\)",
            src,
            re.DOTALL,
        ):
            table_name = m.group(3)
            table_type = normalize_ws(m.group(2))
            surface[f"schema:redb3:{table_name}"] = f'"{table_name}": {table_type}'

    # 3. fjall keyspaces & key encodings
    for path in filter_paths(git_ls_tree(rev, ("crates/fjall/src",)), only_files):
        if not path.endswith(".rs"):
            continue
        raw = git_read_file(rev, path)
        if not raw:
            continue
        src = strip_cfg_test_blocks(raw)
        if path.endswith("/keys.rs"):
            for item in iter_top_level_items(src):
                if item["is_pub"] and item["kind"] in ("struct", "enum", "fn", "const", "type"):
                    surface[f"schema:fjall:keys::{item['name']}"] = item["header"]
        for m in re.finditer(r'pub\s+const\s+([A-Z0-9_]+)\s*:\s*&str\s*=\s*"([^"]+)"', src):
            mod = module_path_from_file(path, "crates/fjall/src")
            surface[f"schema:fjall:{mod}::{m.group(1)}"] = f'"{m.group(2)}"'

    # 4. Stelae / snapshot wire formats & media types
    stelae_wire_files = filter_paths(
        [
            "crates/stelae/src/inscription.rs",
            "crates/stelae/src/frame.rs",
            "crates/stelae/src/layer.rs",
            "crates/stelae/src/oci.rs",
            "crates/stelae/src/profile.rs",
            "crates/snapshot/src/namespaces.rs",
        ],
        only_files,
    )
    for path in stelae_wire_files:
        raw = git_read_file(rev, path)
        if not raw:
            continue
        src = strip_cfg_test_blocks(raw)
        label = path.replace("crates/", "").replace("/src/", "::").removesuffix(".rs")
        for m in re.finditer(
            r'pub\s+const\s+([A-Z0-9_]*(?:MEDIA_TYPE|VERSION|MAGIC|FORMAT|SCHEMA)[A-Z0-9_]*)\s*:\s*[^=]+=\s*([^;]+);',
            src,
        ):
            surface[f"schema:stelae:{label}::{m.group(1)}"] = normalize_ws(m.group(2))
        for item in iter_top_level_items(src):
            if not item["is_pub"] or item["kind"] not in ("struct", "enum"):
                continue
            wire_attrs = filter_attrs(item["attrs"], ("#[serde(", "#[cbor(", "#[n(", "#[b("))
            if not wire_attrs and "Serialize" not in " ".join(item["attrs"]) and "Encode" not in " ".join(item["attrs"]):
                continue
            fq = f"{label}::{item['name']}"
            surface[f"schema:stelae:{fq}"] = (
                f"{item['header']}" + (f" {' '.join(wire_attrs)}" if wire_attrs else "")
            )
            if item["body"]:
                for entry in split_top_level_commas(item["body"]):
                    e_attrs, rest = parse_item_attrs_and_rest(entry)
                    if is_cfg_test(e_attrs) or not rest:
                        continue
                    e_wire = filter_attrs(e_attrs, ("#[serde(", "#[cbor(", "#[n(", "#[b("))
                    m_name = re.match(
                        r"(?:pub(?:\([^)]*\))?\s+)?([A-Za-z_][A-Za-z0-9_]*)", rest
                    )
                    member = m_name.group(1) if m_name else rest[:40]
                    surface[f"schema:stelae:{fq}.{member}"] = (
                        (f"{' '.join(e_wire)} " if e_wire else "") + rest
                    )

    return surface


# ---------------------------------------------------------------------------
# Diff computation
# ---------------------------------------------------------------------------

@dataclass
class SurfaceDiff:
    added: dict[str, str] = field(default_factory=dict)
    removed: dict[str, str] = field(default_factory=dict)
    modified: dict[str, tuple[str, str]] = field(default_factory=dict)

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.removed or self.modified)

    @property
    def total(self) -> int:
        return len(self.added) + len(self.removed) + len(self.modified)


def diff_maps(old: dict[str, str], new: dict[str, str]) -> SurfaceDiff:
    d = SurfaceDiff()
    for k, v in sorted(new.items()):
        if k not in old:
            d.added[k] = v
        elif old[k] != v:
            d.modified[k] = (old[k], v)
    for k, v in sorted(old.items()):
        if k not in new:
            d.removed[k] = v
    return d


def compute_report(
    base: str,
    head: str,
    include_cardano_api: bool = False,
) -> dict[str, Any]:
    changed = git_changed_files(base, head)
    changed_set = set(changed)

    def any_match(*prefixes: str) -> bool:
        return any(f == p or f.startswith(p) for f in changed for p in prefixes)

    buckets: dict[str, SurfaceDiff] = {
        "user_surface": SurfaceDiff(),
        "core_contracts": SurfaceDiff(),
        "storage_schema": SurfaceDiff(),
    }

    # Bucket 1: User-facing surface
    user_old: dict[str, str] = {}
    user_new: dict[str, str] = {}
    if any_match("src/bin/dolos/"):
        user_old.update(extract_cli_surface(base, changed_set))
        user_new.update(extract_cli_surface(head, changed_set))
    if any_match("crates/core/src/config.rs"):
        user_old.update(extract_config_surface(base))
        user_new.update(extract_config_surface(head))
    if any_match(
        "crates/minibf/src/lib.rs",
        "crates/minikupo/src/lib.rs",
        "crates/trp/src/lib.rs",
        "src/serve/grpc/",
        "src/serve/o7s_unix/",
        "src/serve/o7s_win/",
    ):
        user_old.update(extract_network_apis(base, changed_set))
        user_new.update(extract_network_apis(head, changed_set))
    buckets["user_surface"] = diff_maps(user_old, user_new)

    # Bucket 2: Core & dependency contracts
    core_old: dict[str, str] = {}
    core_new: dict[str, str] = {}
    if any_match("crates/core/src/"):
        excl = {"crates/core/src/config.rs"}
        core_old.update(extract_crate_pub_api(base, "crates/core", "dolos_core", excl, changed_set))
        core_new.update(extract_crate_pub_api(head, "crates/core", "dolos_core", excl, changed_set))
    if any_match("crates/stelae/src/"):
        core_old.update(extract_crate_pub_api(base, "crates/stelae", "stelae", only_files=changed_set))
        core_new.update(extract_crate_pub_api(head, "crates/stelae", "stelae", only_files=changed_set))
    if include_cardano_api and any_match("crates/cardano/src/"):
        core_old.update(extract_crate_pub_api(base, "crates/cardano", "dolos_cardano", only_files=changed_set))
        core_new.update(extract_crate_pub_api(head, "crates/cardano", "dolos_cardano", only_files=changed_set))
    if any(f == "Cargo.toml" or f.endswith("/Cargo.toml") for f in changed):
        core_old.update(extract_cargo_contracts(base, changed_set))
        core_new.update(extract_cargo_contracts(head, changed_set))
    buckets["core_contracts"] = diff_maps(core_old, core_new)

    # Bucket 3: Persisted storage & wire schemas
    storage_old: dict[str, str] = {}
    storage_new: dict[str, str] = {}
    if any_match(
        "crates/cardano/src/model/",
        "crates/cardano/src/eras.rs",
        "crates/cardano/src/migrate.rs",
        "crates/redb3/src/",
        "crates/fjall/src/",
        "crates/stelae/src/inscription.rs",
        "crates/stelae/src/frame.rs",
        "crates/stelae/src/layer.rs",
        "crates/stelae/src/oci.rs",
        "crates/stelae/src/profile.rs",
        "crates/snapshot/src/namespaces.rs",
    ):
        storage_old.update(extract_storage_schemas(base, changed_set))
        storage_new.update(extract_storage_schemas(head, changed_set))
    buckets["storage_schema"] = diff_maps(storage_old, storage_new)

    has_surface_change = any(b.has_changes for b in buckets.values())
    has_default_feature_change = False
    for b in buckets.values():
        for val in b.added.values():
            if "[cfg(feature:" not in val:
                has_default_feature_change = True
        for val in b.removed.values():
            if "[cfg(feature:" not in val:
                has_default_feature_change = True
        for old_v, new_v in b.modified.values():
            if "[cfg(feature:" not in old_v or "[cfg(feature:" not in new_v:
                has_default_feature_change = True

    labels: list[str] = []
    if not has_surface_change:
        labels.append("surface:none")
    else:
        if buckets["user_surface"].has_changes:
            labels.append("surface:user")
        if buckets["core_contracts"].has_changes:
            labels.append("surface:core")
        if buckets["storage_schema"].has_changes:
            labels.append("surface:storage")

    return {
        "base": base,
        "head": head,
        "changed_files_count": len(changed),
        "has_surface_change": has_surface_change,
        "has_default_feature_change": has_default_feature_change,
        "labels": labels,
        "buckets": {
            name: {
                "added": b.added,
                "removed": b.removed,
                "modified": {k: {"before": ov, "after": nv} for k, (ov, nv) in b.modified.items()},
                "counts": {
                    "added": len(b.added),
                    "modified": len(b.modified),
                    "removed": len(b.removed),
                },
            }
            for name, b in buckets.items()
        },
    }


# ---------------------------------------------------------------------------
# PR-body justification check
# ---------------------------------------------------------------------------

PLACEHOLDER_PATTERNS = [
    r"<!--.*?-->",
    r"^\s*[-*]?\s*$",
    r"^\s*(tbd|todo|n/?a|none)\s*$",
]


def check_pr_body_justification(pr_body: str, report: dict[str, Any]) -> tuple[bool, str]:
    """Verify PR description includes a non-empty Public Surface Impact justification when surface changes."""
    if not report["has_surface_change"]:
        return True, "No public surface changes detected; justification not required."

    m = re.search(
        r"^##\s+Public Surface Impact\b(.*?)(?=^##\s+|\Z)",
        pr_body,
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    if not m:
        return (
            False,
            "Public surface changes were detected, but the PR description is missing a `## Public Surface Impact` section.",
        )

    section = m.group(1)
    # Strip HTML comments and checkbox boilerplate lines
    cleaned = re.sub(r"<!--.*?-->", "", section, flags=re.DOTALL)
    # Check if author mistakenly checked "None"
    if re.search(r"-\s*\[[xX]\]\s*None\b", cleaned):
        return (
            False,
            "PR description marks Public Surface Impact as `None`, but automated checks detected surface changes. Please document why the change is minimal and necessary.",
        )

    # Strip checkboxes & markdown labels like "**What changed:**" to check actual prose
    prose_lines = []
    for line in cleaned.splitlines():
        s = line.strip()
        if not s or re.match(r"^-\s*\[[ xX]\]", s):
            continue
        s = re.sub(r"^\*\*[^*]+:\*\*\s*", "", s)
        s = re.sub(r"^[-*]\s*", "", s).strip()
        if s and not re.match(r"^(tbd|todo|n/?a|none)\.?$", s, re.IGNORECASE):
            prose_lines.append(s)

    if len(" ".join(prose_lines)) < 20:
        return (
            False,
            "Public surface changes were detected, but `## Public Surface Impact` has no meaningful explanation of what changed and why it is minimal and necessary.",
        )
    return True, "Public Surface Impact justification is present."


# ---------------------------------------------------------------------------
# Output formatters
# ---------------------------------------------------------------------------

BUCKET_TITLES = {
    "user_surface": "1. User-Facing Surface (CLI, `dolos.toml`, HTTP/RPC/gRPC/Ouroboros)",
    "core_contracts": "2. Core & Dependency Contracts (`dolos-core`, features, deps)",
    "storage_schema": "3. Persisted Storage & Wire Schemas (Cardano model, `redb3`, `fjall`, snapshot/compat)",
}


def format_markdown(report: dict[str, Any], pr_check: tuple[bool, str] | None = None) -> str:
    lines: list[str] = ["<!-- dolos-surface-diff -->", "## Public Surface Report", ""]
    if not report["has_surface_change"]:
        lines.append(
            "**Status:** :white_check_mark: **No public surface changes detected** "
            "(CLI, `dolos.toml`, external APIs, `dolos-core` `pub` APIs, Cargo deps/features, and persisted schemas are unchanged)."
        )
        lines.append("")
        lines.append(f"Suggested labels: `{'`, `'.join(report['labels'])}`")
        return "\n".join(lines)

    feature_note = (
        "Includes **default-feature** surface changes."
        if report["has_default_feature_change"]
        else "All detected changes are **feature-gated** (default-feature surface unchanged)."
    )
    lines.append(f"**Status:** :mag: **Public surface changes detected.** {feature_note}")
    lines.append("")
    lines.append(f"Suggested labels: `{'`, `'.join(report['labels'])}`")
    lines.append("")
    lines.append("| Bucket | Added | Modified | Removed |")
    lines.append("|---|---:|---:|---:|")
    for key, title in BUCKET_TITLES.items():
        c = report["buckets"][key]["counts"]
        lines.append(f"| {title} | +{c['added']} | ~{c['modified']} | -{c['removed']} |")
    lines.append("")

    for key, title in BUCKET_TITLES.items():
        b = report["buckets"][key]
        c = b["counts"]
        if c["added"] + c["modified"] + c["removed"] == 0:
            continue
        lines.append(f"<details><summary><strong>{title}</strong> (+{c['added']} / ~{c['modified']} / -{c['removed']})</summary>")
        lines.append("")
        lines.append("```diff")
        for k, v in b["added"].items():
            lines.append(f"+ {k}: {v}")
        for k, pair in b["modified"].items():
            lines.append(f"- {k}: {pair['before']}")
            lines.append(f"+ {k}: {pair['after']}")
        for k, v in b["removed"].items():
            lines.append(f"- {k}: {v}")
        lines.append("```")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    if pr_check is not None:
        ok, msg = pr_check
        icon = ":white_check_mark:" if ok else ":warning:"
        lines.append(f"**PR Justification Check:** {icon} {msg}")

    return "\n".join(lines)


def format_text(report: dict[str, Any], pr_check: tuple[bool, str] | None = None) -> str:
    lines: list[str] = []
    verdict = "SURFACE CHANGED" if report["has_surface_change"] else "NO PUBLIC SURFACE CHANGE"
    lines.append(f"[{verdict}] {report['base']}..{report['head']} ({report['changed_files_count']} files changed)")
    lines.append(f"Labels: {', '.join(report['labels'])}")
    if report["has_surface_change"] and not report["has_default_feature_change"]:
        lines.append("Note: All surface changes are feature-gated.")

    for key, title in BUCKET_TITLES.items():
        b = report["buckets"][key]
        c = b["counts"]
        if c["added"] + c["modified"] + c["removed"] == 0:
            continue
        lines.append(f"\n== {title} (+{c['added']} ~{c['modified']} -{c['removed']}) ==")
        for k, v in b["added"].items():
            lines.append(f"  + {k}: {v}")
        for k, pair in b["modified"].items():
            lines.append(f"  ~ {k}:")
            lines.append(f"      before: {pair['before']}")
            lines.append(f"      after:  {pair['after']}")
        for k, v in b["removed"].items():
            lines.append(f"  - {k}: {v}")

    if pr_check is not None:
        ok, msg = pr_check
        lines.append(f"\nPR Justification Check: {'PASS' if ok else 'FAIL'} - {msg}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_diff(args: argparse.Namespace) -> int:
    report = compute_report(args.base, args.head, include_cardano_api=args.include_cardano_api)
    pr_check = None
    if args.check_pr_body:
        pr_body = Path(args.check_pr_body).read_text(encoding="utf-8")
        pr_check = check_pr_body_justification(pr_body, report)

    if args.format == "json":
        out = dict(report)
        if pr_check is not None:
            out["pr_justification_check"] = {"ok": pr_check[0], "message": pr_check[1]}
        print(json.dumps(out, indent=2))
    elif args.format == "markdown":
        print(format_markdown(report, pr_check))
    else:
        print(format_text(report, pr_check))

    if pr_check is not None and not pr_check[0]:
        return 2
    if args.fail_on_change and report["has_surface_change"]:
        return 1
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    log_out = git("log", f"-n{args.count}", "--first-parent", "--format=%h\t%P\t%s", args.rev)
    rows = []
    for line in log_out.splitlines():
        if not line.strip():
            continue
        sha, parents, subject = line.split("\t", 2)
        parent = parents.split()[0] if parents.strip() else ""
        if not parent:
            continue
        report = compute_report(parent, sha, include_cardano_api=args.include_cardano_api)
        rows.append((sha, subject, report))

    clean_count = sum(1 for _, _, r in rows if not r["has_surface_change"])
    changed_count = len(rows) - clean_count
    print(f"Backtested {len(rows)} commits from {args.rev}: {clean_count} fast-path (no surface change), {changed_count} flagged\n")
    print(f"{'SHA':<9} {'VERDICT':<10} {'USER':<9} {'CORE':<9} {'STORAGE':<9} SUBJECT")
    print("-" * 100)
    for sha, subject, r in rows:
        verdict = "SCRUTINY" if r["has_surface_change"] else "FAST-PASS"
        u = r["buckets"]["user_surface"]["counts"]
        c = r["buckets"]["core_contracts"]["counts"]
        s = r["buckets"]["storage_schema"]["counts"]
        fmt = lambda d: f"+{d['added']}/~{d['modified']}/-{d['removed']}" if (d["added"] + d["modified"] + d["removed"]) else "-"
        subj = subject if len(subject) <= 52 else subject[:49] + "..."
        print(f"{sha:<9} {verdict:<10} {fmt(u):<9} {fmt(c):<9} {fmt(s):<9} {subj}")
    return 0


def cmd_dump(args: argparse.Namespace) -> int:
    data = {
        "user_surface": {
            **extract_cli_surface(args.rev),
            **extract_config_surface(args.rev),
            **extract_network_apis(args.rev),
        },
        "core_contracts": {
            **extract_crate_pub_api(args.rev, "crates/core", "dolos_core", {"crates/core/src/config.rs"}),
            **extract_crate_pub_api(args.rev, "crates/stelae", "stelae"),
            **extract_cargo_contracts(args.rev),
        },
        "storage_schema": extract_storage_schemas(args.rev),
    }
    print(json.dumps(data, indent=2, sort_keys=True))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Dolos 3-bucket public surface diff tool")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_diff = sub.add_parser("diff", help="Diff public surface between two git refs (use WORKTREE for head)")
    p_diff.add_argument("base", help="Base git ref (e.g. main or HEAD~1)")
    p_diff.add_argument("head", nargs="?", default="WORKTREE", help="Head git ref (default: WORKTREE)")
    p_diff.add_argument("--format", choices=("text", "markdown", "json"), default="text")
    p_diff.add_argument("--include-cardano-api", action="store_true", help="Also include dolos-cardano pub items in core_contracts")
    p_diff.add_argument("--check-pr-body", help="Path to file containing PR body markdown to validate justification")
    p_diff.add_argument("--fail-on-change", action="store_true", help="Exit 1 if any surface change is detected")
    p_diff.set_defaults(func=cmd_diff)

    p_bt = sub.add_parser("backtest", help="Run surface diff across the last N commits")
    p_bt.add_argument("count", type=int, nargs="?", default=25)
    p_bt.add_argument("--rev", default="HEAD")
    p_bt.add_argument("--include-cardano-api", action="store_true")
    p_bt.set_defaults(func=cmd_backtest)

    p_dump = sub.add_parser("dump", help="Dump extracted surface map for a git ref as JSON")
    p_dump.add_argument("rev", nargs="?", default="HEAD")
    p_dump.set_defaults(func=cmd_dump)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
