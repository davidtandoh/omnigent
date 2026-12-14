"""Standalone stdlib-only validator and PR seam-budget gate for FORK_LEDGER.yaml."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

LEDGER_FILENAME = "FORK_LEDGER.yaml"
MAX_LEDGER_BYTES = 262144
MAX_ENTRIES = 500
MAX_LINE_LENGTH = 4096
MAX_INLINE_ITEMS = 200
MAX_TOUCHPOINT_HUNKS_UNWAIVED = 20
MAX_DIFF_BYTES = 8 * 1024 * 1024

BUCKETS = frozenset({"keep-thin", "upstream-candidate", "drop-on-sync", "retire-dead"})
UPSTREAM_STATUSES = frozenset({"not-started", "drafting", "opened", "merged", "declined"})
BUDGET_KEYS = frozenset({"max_upstream_files", "max_hunks_per_file", "max_total_upstream_hunks"})
TOP_KEYS = frozenset({"schema_version", "fork", "upstream", "default_seam_budget", "entries"})
ENTRY_REQUIRED_KEYS = frozenset(
    {
        "id",
        "title",
        "bucket",
        "fork_prs",
        "seam_files",
        "upstream_touchpoints",
        "upstream_issue",
        "upstream_pr",
        "upstream_status",
        "retire_when",
        "verification_tests",
    }
)
ENTRY_OPTIONAL_KEYS = frozenset({"waiver"})
TOUCHPOINT_KEYS = frozenset({"path", "max_hunks"})
WAIVER_KEYS = frozenset({"approved_by", "reason", "expires_at"})

LEDGER_INFRA_FILES = frozenset(
    {
        "FORK_LEDGER.yaml",
        "scripts/check_fork_ledger.py",
        ".github/workflows/fork-ledger-check.yml",
        "tests/scripts/test_check_fork_ledger.py",
    }
)
IGNORED_GENERATED_FILES = frozenset({"uv.lock", "pnpm-lock.yaml", "openapi.json"})

SYNC_BRANCH_RE = re.compile(r"sync/upstream-[A-Za-z0-9][A-Za-z0-9._-]*\Z")
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,62}\Z")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
ISSUE_REF_RE = re.compile(
    r"(?:https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/([1-9][0-9]*)"
    r"|([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*))\Z"
)
PR_REF_RE = re.compile(
    r"(?:https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)"
    r"|([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*))\Z"
)
INT_RE = re.compile(r"0|-?[1-9][0-9]*\Z")
ESCAPES = {'"': '"', "\\": "\\", "n": "\n", "t": "\t", "r": "\r", "/": "/", "b": "\b", "f": "\f"}


class LedgerError(Exception):
    """Raised when FORK_LEDGER.yaml or a repository git check fails closed."""


def _require(condition: object, reason: str) -> None:
    if not condition:
        raise LedgerError(reason)


def _read_regular(path: Path, max_bytes: int) -> bytes:
    """Read a regular non-symlink file up to max_bytes, failing closed otherwise."""
    _require(not path.is_symlink(), f"refusing symlink path: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise LedgerError(f"cannot open {path}: {error}") from error
    try:
        st = os.fstat(fd)
        _require(stat.S_ISREG(st.st_mode), f"not a regular file: {path}")
        _require(st.st_size <= max_bytes, f"file exceeds {max_bytes} byte limit: {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            _require(total <= max_bytes, f"file exceeds {max_bytes} byte limit: {path}")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _parse_timestamp(value: object) -> float:
    _require(isinstance(value, str) and 0 < len(value) <= 40, "invalid ledger timestamp")
    assert isinstance(value, str)
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.datetime.fromisoformat(normalized)
    except ValueError as error:
        raise LedgerError("invalid ledger timestamp") from error
    _require(parsed.tzinfo is not None, "ledger timestamp lacks timezone")
    return parsed.timestamp()


def _strip_comment_and_validate_line(raw_line: str, line_no: int) -> str:
    _require(len(raw_line) <= MAX_LINE_LENGTH, f"ledger line {line_no} exceeds length limit")
    _require("\x00" not in raw_line, f"ledger line {line_no} contains NUL byte")
    in_single = False
    in_double = False
    i = 0
    end = len(raw_line)
    while i < end:
        ch = raw_line[i]
        if in_single:
            if ch == "'":
                if i + 1 < end and raw_line[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\":
                _require(i + 1 < end, f"unterminated escape on ledger line {line_no}")
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        _require(ch != "\t", f"tabs are forbidden on ledger line {line_no}")
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "#" and (i == 0 or raw_line[i - 1] == " "):
            end = i
            break
        i += 1
    _require(not in_single and not in_double, f"unterminated quote on ledger line {line_no}")
    return raw_line[:end].rstrip(" ")


def _parse_quoted(token: str) -> str:
    if token[0] == "'":
        _require(len(token) >= 2 and token[-1] == "'", "malformed single-quoted string")
        out: list[str] = []
        i = 1
        while i < len(token) - 1:
            if token[i] == "'":
                _require(
                    i + 1 < len(token) - 1 and token[i + 1] == "'",
                    "unexpected quote in single-quoted string",
                )
                out.append("'")
                i += 2
            else:
                out.append(token[i])
                i += 1
        return "".join(out)

    _require(len(token) >= 2 and token[-1] == '"', "malformed double-quoted string")
    out = []
    i = 1
    while i < len(token) - 1:
        ch = token[i]
        if ch == '"':
            raise LedgerError("unexpected quote in double-quoted string")
        if ch == "\\":
            _require(i + 1 < len(token) - 1, "unterminated escape in double-quoted string")
            nxt = token[i + 1]
            if nxt in ESCAPES:
                out.append(ESCAPES[nxt])
                i += 2
            elif nxt == "u":
                _require(i + 6 <= len(token) - 1, "truncated unicode escape")
                hex_part = token[i + 2 : i + 6]
                _require(
                    all(c in "0123456789abcdefABCDEF" for c in hex_part),
                    "invalid unicode escape",
                )
                out.append(chr(int(hex_part, 16)))
                i += 6
            else:
                raise LedgerError("unsupported escape in double-quoted string")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _split_inline_list(inner: str) -> list[str]:
    items: list[str] = []
    current: list[str] = []
    in_single = False
    in_double = False
    i = 0
    while i < len(inner):
        ch = inner[i]
        if in_single:
            current.append(ch)
            if ch == "'":
                if i + 1 < len(inner) and inner[i + 1] == "'":
                    current.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            current.append(ch)
            if ch == "\\":
                _require(i + 1 < len(inner), "unterminated escape in inline list")
                current.append(inner[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        _require(ch not in "[]{}", "nested flow collections are unsupported in FORK_LEDGER.yaml")
        if ch == "'":
            in_single = True
            current.append(ch)
        elif ch == '"':
            in_double = True
            current.append(ch)
        elif ch == ",":
            item = "".join(current).strip()
            _require(bool(item), "empty item in inline list")
            items.append(item)
            _require(len(items) <= MAX_INLINE_ITEMS, "inline list exceeds item limit")
            current = []
        else:
            current.append(ch)
        i += 1
    _require(not in_single and not in_double, "unterminated quote in inline list")
    tail = "".join(current).strip()
    _require(bool(tail), "trailing comma in inline list")
    items.append(tail)
    _require(len(items) <= MAX_INLINE_ITEMS, "inline list exceeds item limit")
    return items


def _parse_scalar(token: str, *, allow_inline_list: bool = True) -> Any:
    _require(bool(token), "unexpected empty YAML scalar")
    if token[0] in ("'", '"'):
        return _parse_quoted(token)
    _require(
        token[0] not in ("&", "*", "!", "|", ">", "@", "`"),
        f"unsupported YAML construct: {token[0]}",
    )
    if token == "[]":
        _require(allow_inline_list, "nested inline list is unsupported")
        return []
    if token == "{}":
        _require(allow_inline_list, "inline mapping is unsupported in list")
        return {}
    if token.startswith("["):
        _require(allow_inline_list and token.endswith("]"), "malformed inline list")
        return [
            _parse_scalar(item, allow_inline_list=False)
            for item in _split_inline_list(token[1:-1].strip())
        ]
    _require(not token.startswith("{"), "non-empty inline mappings are unsupported")
    if token in ("null", "~"):
        return None
    if token == "true":
        return True
    if token == "false":
        return False
    if INT_RE.fullmatch(token):
        return int(token)
    return token


def _find_mapping_colon(text: str) -> int:
    in_single = False
    in_double = False
    i = 0
    while i < len(text):
        ch = text[i]
        if in_single:
            if ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\":
                _require(i + 1 < len(text), "unterminated escape in mapping key")
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == ":" and (i + 1 == len(text) or text[i + 1] == " "):
            return i
        i += 1
    return -1


def _split_key_value(text: str) -> tuple[str, str]:
    colon = _find_mapping_colon(text)
    _require(colon > 0, "expected YAML mapping key: value")
    raw_key = text[:colon].strip()
    key = _parse_scalar(raw_key, allow_inline_list=False)
    _require(isinstance(key, str) and bool(key), "YAML mapping key must be a non-empty string")
    rest = text[colon + 1 :].strip()
    return key, rest


def parse_yaml_subset(raw: bytes | str) -> dict[str, Any]:
    """Parse the strict YAML 1.2 subset used by FORK_LEDGER.yaml; fail closed."""
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise LedgerError("FORK_LEDGER.yaml is not valid UTF-8") from error
    elif isinstance(raw, str):
        text = raw
    else:
        raise LedgerError("FORK_LEDGER.yaml input must be bytes or str")

    tokens: list[tuple[int, int, str]] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        cleaned = _strip_comment_and_validate_line(raw_line, line_no)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        content = cleaned[indent:]
        _require(
            not (indent == 0 and (content in ("---", "...") or content.startswith(("--- ", "%")))),
            f"multi-document or directive YAML is forbidden on line {line_no}",
        )
        tokens.append((line_no, indent, content))

    _require(bool(tokens), "FORK_LEDGER.yaml is empty")
    _require(tokens[0][1] == 0, "FORK_LEDGER.yaml root must start at column 0")

    def parse_block(index: int, expected_indent: int) -> tuple[Any, int]:
        _, indent, content = tokens[index]
        _require(indent == expected_indent, f"unexpected indentation on line {tokens[index][0]}")
        if content == "-" or content.startswith("- "):
            return parse_sequence(index, expected_indent)
        return parse_mapping(index, expected_indent)

    def parse_sequence(index: int, seq_indent: int) -> tuple[list[Any], int]:
        items: list[Any] = []
        while index < len(tokens):
            line_no, indent, content = tokens[index]
            if indent < seq_indent:
                break
            _require(indent == seq_indent, f"unexpected sequence indentation on line {line_no}")
            if not (content == "-" or content.startswith("- ")):
                break
            after = content[1:].lstrip(" ")
            if not after:
                _require(
                    index + 1 < len(tokens) and tokens[index + 1][1] > seq_indent,
                    f"empty sequence item on line {line_no}",
                )
                value, index = parse_block(index + 1, tokens[index + 1][1])
                items.append(value)
                continue
            if _find_mapping_colon(after) > 0:
                offset = len(content) - len(after)
                item_indent = seq_indent + offset
                key, rest = _split_key_value(after)
                item: dict[str, Any] = {}
                if rest:
                    item[key] = _parse_scalar(rest)
                    index += 1
                elif index + 1 < len(tokens) and (
                    tokens[index + 1][1] > item_indent
                    or (
                        tokens[index + 1][1] == item_indent
                        and (tokens[index + 1][2] == "-" or tokens[index + 1][2].startswith("- "))
                    )
                ):
                    item[key], index = parse_block(index + 1, tokens[index + 1][1])
                else:
                    item[key] = None
                    index += 1
                if (
                    index < len(tokens)
                    and tokens[index][1] == item_indent
                    and not (tokens[index][2] == "-" or tokens[index][2].startswith("- "))
                ):
                    extra, index = parse_mapping(index, item_indent, seed=item)
                    item = extra
                items.append(item)
            else:
                items.append(_parse_scalar(after))
                index += 1
        return items, index

    def parse_mapping(
        index: int, map_indent: int, seed: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], int]:
        mapping: dict[str, Any] = dict(seed) if seed is not None else {}
        while index < len(tokens):
            line_no, indent, content = tokens[index]
            if indent < map_indent:
                break
            _require(indent == map_indent, f"unexpected mapping indentation on line {line_no}")
            if content == "-" or content.startswith("- "):
                break
            key, rest = _split_key_value(content)
            _require(key not in mapping, f"duplicate YAML key '{key}' on line {line_no}")
            if rest:
                mapping[key] = _parse_scalar(rest)
                index += 1
            elif index + 1 < len(tokens) and (
                tokens[index + 1][1] > map_indent
                or (
                    tokens[index + 1][1] == map_indent
                    and (tokens[index + 1][2] == "-" or tokens[index + 1][2].startswith("- "))
                )
            ):
                mapping[key], index = parse_block(index + 1, tokens[index + 1][1])
            else:
                mapping[key] = None
                index += 1
        return mapping, index

    root, next_index = parse_mapping(0, 0)
    bad_line = tokens[next_index][0] if next_index < len(tokens) else 0
    _require(next_index == len(tokens), f"unexpected trailing content on line {bad_line}")
    _require(isinstance(root, dict), "FORK_LEDGER.yaml root must be a mapping")
    return root


def _validate_rel_posix(path_value: object, label: str) -> None:
    _require(isinstance(path_value, str) and 0 < len(path_value) <= 400, f"invalid {label}")
    assert isinstance(path_value, str)
    _require(
        not path_value.startswith("/") and "\\" not in path_value and "\x00" not in path_value,
        f"invalid {label}: {path_value}",
    )
    parts = path_value.split("/")
    _require(all(part not in ("", ".", "..") for part in parts), f"non-canonical {label}")


def _validate_entry(
    entry: object,
    *,
    now_ts: float,
    seen_ids: set[str],
    all_seam_files: set[str],
    all_touchpoint_paths: set[str],
) -> None:
    _require(isinstance(entry, dict), "ledger entry must be a mapping")
    assert isinstance(entry, dict)
    keys = set(entry)
    _require(
        keys >= ENTRY_REQUIRED_KEYS and keys <= (ENTRY_REQUIRED_KEYS | ENTRY_OPTIONAL_KEYS),
        f"ledger entry has missing or unknown fields: {entry.get('id', '<unknown>')}",
    )

    entry_id = entry["id"]
    _require(
        isinstance(entry_id, str) and ID_RE.fullmatch(entry_id),
        f"invalid ledger entry id: {entry_id!r}",
    )
    _require(entry_id not in seen_ids, f"duplicate ledger entry id: {entry_id}")
    seen_ids.add(entry_id)

    title = entry["title"]
    _require(
        isinstance(title, str)
        and 1 <= len(title) <= 140
        and "\n" not in title
        and "\r" not in title,
        f"invalid title in {entry_id}",
    )
    bucket = entry["bucket"]
    _require(bucket in BUCKETS, f"invalid bucket in {entry_id}")

    fork_prs = entry["fork_prs"]
    _require(
        isinstance(fork_prs, list)
        and len(fork_prs) <= 200
        and len(set(fork_prs)) == len(fork_prs)
        and all(type(n) is int and n > 0 for n in fork_prs),
        f"invalid fork_prs in {entry_id}",
    )

    has_waiver = "waiver" in entry and entry["waiver"] is not None
    if "waiver" in entry:
        waiver = entry["waiver"]
        _require(
            isinstance(waiver, dict) and set(waiver) == WAIVER_KEYS,
            f"invalid waiver in {entry_id}",
        )
        _require(
            isinstance(waiver["approved_by"], str) and 1 <= len(waiver["approved_by"]) <= 80,
            f"invalid waiver.approved_by in {entry_id}",
        )
        _require(
            isinstance(waiver["reason"], str) and 1 <= len(waiver["reason"]) <= 300,
            f"invalid waiver.reason in {entry_id}",
        )
        expires_ts = _parse_timestamp(waiver["expires_at"])
        _require(
            expires_ts >= now_ts,
            f"expired waiver in {entry_id} ({waiver['expires_at']})",
        )

    seam_files = entry["seam_files"]
    _require(
        isinstance(seam_files, list) and len(seam_files) <= 200,
        f"invalid seam_files in {entry_id}",
    )
    entry_seams: set[str] = set()
    for path in seam_files:
        _validate_rel_posix(path, f"seam_file in {entry_id}")
        _require(path not in entry_seams, f"duplicate seam_file '{path}' in {entry_id}")
        _require(path not in all_seam_files, f"duplicate seam_file '{path}' across entries")
        entry_seams.add(path)
        all_seam_files.add(path)

    touchpoints = entry["upstream_touchpoints"]
    _require(
        isinstance(touchpoints, list) and len(touchpoints) <= 200,
        f"invalid upstream_touchpoints in {entry_id}",
    )
    entry_touchpoints: set[str] = set()
    max_allowed = 1000 if has_waiver else MAX_TOUCHPOINT_HUNKS_UNWAIVED
    for tp in touchpoints:
        _require(
            isinstance(tp, dict) and set(tp) == TOUCHPOINT_KEYS,
            f"invalid upstream_touchpoint in {entry_id}",
        )
        _validate_rel_posix(tp["path"], f"upstream_touchpoint.path in {entry_id}")
        _require(
            tp["path"] not in entry_touchpoints,
            f"duplicate upstream_touchpoint '{tp['path']}' in {entry_id}",
        )
        _require(
            tp["path"] not in entry_seams,
            f"seam_file overlaps upstream_touchpoint '{tp['path']}' in {entry_id}",
        )
        _require(
            type(tp["max_hunks"]) is int and 1 <= tp["max_hunks"] <= max_allowed,
            f"invalid max_hunks for '{tp['path']}' in {entry_id}",
        )
        entry_touchpoints.add(tp["path"])
        all_touchpoint_paths.add(tp["path"])

    status = entry["upstream_status"]
    _require(status in UPSTREAM_STATUSES, f"invalid upstream_status in {entry_id}")
    issue = entry["upstream_issue"]
    pr = entry["upstream_pr"]
    if issue is not None:
        _require(
            isinstance(issue, str) and ISSUE_REF_RE.fullmatch(issue),
            f"invalid upstream_issue in {entry_id}",
        )
    if pr is not None:
        _require(
            isinstance(pr, str) and PR_REF_RE.fullmatch(pr),
            f"invalid upstream_pr in {entry_id}",
        )
    if status in ("opened", "merged"):
        _require(
            pr is not None,
            f"upstream_pr required when upstream_status is {status} in {entry_id}",
        )
    if status != "not-started":
        _require(
            issue is not None or pr is not None,
            f"upstream_issue or upstream_pr required when upstream_status is {status}"
            f" in {entry_id}",
        )

    retire_when = entry["retire_when"]
    _require(
        isinstance(retire_when, str)
        and 1 <= len(retire_when) <= 300
        and "\n" not in retire_when
        and "\r" not in retire_when,
        f"invalid retire_when in {entry_id}",
    )

    tests = entry["verification_tests"]
    _require(
        isinstance(tests, list)
        and len(tests) <= 50
        and all(isinstance(t, str) and 1 <= len(t) <= 300 for t in tests),
        f"invalid verification_tests in {entry_id}",
    )
    if bucket in ("keep-thin", "upstream-candidate"):
        _require(len(tests) >= 1, f"verification_tests required for active entry {entry_id}")


def validate_ledger(data: dict[str, Any], *, as_of: str | float | None = None) -> dict[str, Any]:
    """Validate parsed FORK_LEDGER.yaml data and enforce waiver expiry."""
    _require(
        isinstance(data, dict) and set(data) == TOP_KEYS,
        "FORK_LEDGER.yaml top-level keys are invalid",
    )
    _require(
        type(data["schema_version"]) is int and data["schema_version"] == 1,
        "unsupported FORK_LEDGER.yaml schema_version",
    )
    for key in ("fork", "upstream"):
        _require(
            isinstance(data[key], str) and REPO_RE.fullmatch(data[key]),
            f"invalid ledger {key}",
        )
    _require(data["fork"] != data["upstream"], "ledger fork and upstream must differ")

    budget = data["default_seam_budget"]
    _require(
        isinstance(budget, dict) and set(budget) == BUDGET_KEYS,
        "invalid default_seam_budget",
    )
    for key in BUDGET_KEYS:
        _require(
            type(budget[key]) is int and 1 <= budget[key] <= 1000,
            f"invalid default_seam_budget.{key}",
        )

    entries = data["entries"]
    _require(
        isinstance(entries, list) and len(entries) <= MAX_ENTRIES,
        "invalid ledger entries list",
    )

    now_ts = (
        _parse_timestamp(as_of)
        if isinstance(as_of, str)
        else (float(as_of) if as_of is not None else time.time())
    )
    seen_ids: set[str] = set()
    all_seam_files: set[str] = set()
    all_touchpoint_paths: set[str] = set()

    for entry in entries:
        _validate_entry(
            entry,
            now_ts=now_ts,
            seen_ids=seen_ids,
            all_seam_files=all_seam_files,
            all_touchpoint_paths=all_touchpoint_paths,
        )

    overlap = all_seam_files & all_touchpoint_paths
    if overlap:
        raise LedgerError(f"seam_files overlap upstream_touchpoints: {sorted(overlap)[0]}")
    return data


def load_ledger(path: Path | str, *, as_of: str | float | None = None) -> dict[str, Any]:
    """Read, parse, and validate a FORK_LEDGER.yaml file."""
    raw = _read_regular(Path(path), MAX_LEDGER_BYTES)
    return validate_ledger(parse_yaml_subset(raw), as_of=as_of)


def _run_git(checkout: Path, *args: str, allowed: tuple[int, ...] = (0,)) -> tuple[int, str]:
    binary = shutil.which("git")
    _require(bool(binary), "git unavailable")
    assert binary is not None
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    result = subprocess.run(
        [binary, "-C", str(checkout), "-c", "core.quotePath=false", *args],
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )
    _require(result.returncode in allowed, f"git {args[0]} failed in checkout")
    _require(len(result.stdout) <= MAX_DIFF_BYTES, "git output exceeds budget")
    return result.returncode, result.stdout.decode("utf-8", "replace")


def _parse_diff_header_path(line: str) -> str:
    rest = line[len("diff --git ") :]
    if len(rest) % 2 == 1:
        mid = len(rest) // 2
        if rest[mid] == " ":
            left = rest[:mid]
            right = rest[mid + 1 :]
            if left.startswith("a/") and right.startswith("b/") and left[2:] == right[2:]:
                return right[2:]
    parts = line.split(" ", 3)
    _require(
        len(parts) == 4 and parts[2].startswith("a/") and parts[3].startswith("b/"),
        "malformed diff header",
    )
    left = parts[2][2:]
    right = parts[3][2:]
    _require(left == right, "unexpected rename in no-renames diff")
    return right


def parse_diff_hunks(diff_text: str) -> dict[str, int]:
    """Return {relative_path: hunk_count} from `git diff --unified=0 --no-renames`."""
    counts: dict[str, int] = {}
    current_path: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            current_path = _parse_diff_header_path(line)
            counts.setdefault(current_path, 0)
        elif current_path is not None:
            if line.startswith("@@ "):
                counts[current_path] += 1
            elif line.startswith("Binary files ") and counts[current_path] == 0:
                counts[current_path] = 1
    return counts


def _resolve_branch(checkout: Path, branch_override: str | None) -> str:
    if branch_override:
        return branch_override.strip()
    env_branch = os.environ.get("GITHUB_HEAD_REF", "").strip()
    if env_branch:
        return env_branch
    _, git_branch = _run_git(checkout, "rev-parse", "--abbrev-ref", "HEAD")
    return git_branch.strip()


def _is_sync_bypass(checkout: Path, head: str, branch_override: str | None) -> tuple[bool, str]:
    branch = _resolve_branch(checkout, branch_override)
    if not SYNC_BRANCH_RE.fullmatch(branch):
        return False, branch
    _, parents_line = _run_git(checkout, "rev-list", "--parents", "-n", "1", head)
    parents = parents_line.strip().split()
    if len(parents) != 3:
        return False, branch
    parent1, parent2 = parents[1], parents[2]
    if parent1 == parent2:
        return False, branch
    _, upstream_refs = _run_git(
        checkout, "for-each-ref", "--format=%(refname)", "refs/remotes/upstream"
    )
    refs = [ref.strip() for ref in upstream_refs.splitlines() if ref.strip()]
    if refs:
        for ref in refs:
            anc_code, _ = _run_git(
                checkout, "merge-base", "--is-ancestor", parent2, ref, allowed=(0, 1)
            )
            if anc_code == 0:
                return True, branch
        return False, branch
    anc_code, _ = _run_git(
        checkout, "merge-base", "--is-ancestor", parent2, parent1, allowed=(0, 1)
    )
    return anc_code != 0, branch


def _missing_seam_files(checkout_path: Path, ledger: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    for entry in ledger["entries"]:
        if entry["bucket"] in ("drop-on-sync", "retire-dead"):
            continue
        for rel in entry["seam_files"]:
            target = checkout_path
            valid = True
            for part in rel.split("/"):
                target = target / part
                if target.is_symlink():
                    valid = False
                    break
            if not valid or not target.is_file():
                missing.append(rel)
    return sorted(missing)


def check_ledger(
    checkout: Path | str,
    *,
    ledger_path: Path | str | None = None,
    base: str | None = None,
    head: str | None = None,
    branch: str | None = None,
    as_of: str | float | None = None,
) -> dict[str, Any]:
    """Validate FORK_LEDGER.yaml, seam-file existence, and optional PR diff budgets."""
    checkout_path = Path(checkout).resolve()
    _require(checkout_path.is_dir(), "checkout directory is unavailable")
    _require((base is None) == (head is None), "both --base and --head are required together")

    target_ledger = (
        Path(ledger_path) if ledger_path is not None else checkout_path / LEDGER_FILENAME
    )
    ledger = load_ledger(target_ledger, as_of=as_of)

    violations: list[dict[str, Any]] = []
    missing_seams = _missing_seam_files(checkout_path, ledger)
    if missing_seams:
        violations.append({"code": "missing_seam_files", "files": missing_seams})

    result: dict[str, Any] = {
        "ok": not violations,
        "fork": ledger["fork"],
        "upstream": ledger["upstream"],
        "entries": len(ledger["entries"]),
        "sync_bypass": False,
        "checked_files": [],
        "upstream_files": [],
        "total_upstream_hunks": 0,
        "unaccounted_files": [],
        "violations": violations,
    }
    if base is None or head is None:
        return result

    bypass, resolved_branch = _is_sync_bypass(checkout_path, head, branch)
    if bypass:
        result["sync_bypass"] = True
        result["branch"] = resolved_branch
        return result

    _, diff_text = _run_git(
        checkout_path, "diff", "--unified=0", "--no-renames", f"{base}..{head}"
    )
    file_hunks = parse_diff_hunks(diff_text)
    result["checked_files"] = sorted(file_hunks)

    seam_to_entry: dict[str, dict[str, Any]] = {}
    touchpoint_entries: dict[str, list[tuple[dict[str, Any], int]]] = {}
    for entry in ledger["entries"]:
        for path in entry["seam_files"]:
            seam_to_entry[path] = entry
        for tp in entry["upstream_touchpoints"]:
            touchpoint_entries.setdefault(tp["path"], []).append((entry, tp["max_hunks"]))

    non_ignored = [
        path
        for path in file_hunks
        if path not in LEDGER_INFRA_FILES and path not in IGNORED_GENERATED_FILES
    ]
    has_declared_change = any(
        path in seam_to_entry or path in touchpoint_entries for path in non_ignored
    )

    unaccounted: list[str] = []
    touched_upstream: dict[str, int] = {}
    for path, hunks in sorted(file_hunks.items()):
        if path in LEDGER_INFRA_FILES:
            continue
        if path in IGNORED_GENERATED_FILES and has_declared_change:
            continue
        if path in seam_to_entry:
            continue
        if path in touchpoint_entries:
            touched_upstream[path] = hunks
            continue
        unaccounted.append(path)

    if unaccounted:
        result["unaccounted_files"] = unaccounted
        violations.append({"code": "unaccounted_files", "files": unaccounted})

    exceeded_touchpoints: list[dict[str, Any]] = []
    for path, hunks in sorted(touched_upstream.items()):
        candidates = touchpoint_entries[path]
        allowed_hunks = max(limit for _, limit in candidates)
        if hunks > allowed_hunks:
            exceeded_touchpoints.append({"path": path, "hunks": hunks, "max_hunks": allowed_hunks})

    if exceeded_touchpoints:
        violations.append({"code": "exceeded_touchpoint_hunks", "details": exceeded_touchpoints})

    total_upstream_files = len(touched_upstream)
    total_upstream_hunks = sum(touched_upstream.values())
    max_file_hunks = max(touched_upstream.values(), default=0)
    budget = ledger["default_seam_budget"]
    result["upstream_files"] = sorted(touched_upstream)
    result["total_upstream_hunks"] = total_upstream_hunks

    exceeds_budget = (
        total_upstream_files > budget["max_upstream_files"]
        or max_file_hunks > budget["max_hunks_per_file"]
        or total_upstream_hunks > budget["max_total_upstream_hunks"]
    )
    if exceeds_budget:
        all_files_waived = bool(touched_upstream) and all(
            any(entry.get("waiver") is not None for entry, _ in touchpoint_entries[path])
            for path in touched_upstream
        )
        if not all_files_waived:
            violations.append(
                {
                    "code": "exceeded_seam_budget",
                    "upstream_files": total_upstream_files,
                    "max_file_hunks": max_file_hunks,
                    "total_upstream_hunks": total_upstream_hunks,
                    "budget": budget,
                }
            )

    result["ok"] = not violations
    return result


def format_text(result: dict[str, Any]) -> str:
    """Format a human-readable summary of a ledger check result."""
    status = "ok" if result.get("ok") else "failed"
    fork_name = result.get("fork", "")
    entries_count = result.get("entries", 0)
    lines = [f"{fork_name}: fork-ledger {status} (entries={entries_count})"]
    if result.get("sync_bypass"):
        lines.append(f"  sync bypass on branch {result.get('branch', '')}")
    if result.get("upstream_files"):
        lines.append(
            f"  upstream files={len(result['upstream_files'])} "
            f"hunks={result.get('total_upstream_hunks', 0)}"
        )
    for violation in result.get("violations", []):
        lines.append(f"  violation: {violation['code']}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    default_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description="Validate FORK_LEDGER.yaml and enforce PR seam budgets."
    )
    parser.add_argument(
        "--checkout",
        default=str(default_root),
        help="Repository checkout directory (defaults to repo root).",
    )
    parser.add_argument(
        "--ledger",
        default=None,
        help="Path to FORK_LEDGER.yaml (defaults to <checkout>/FORK_LEDGER.yaml).",
    )
    parser.add_argument("--base", default=None, help="Base commit SHA or ref for PR diff checks.")
    parser.add_argument("--head", default=None, help="Head commit SHA or ref for PR diff checks.")
    parser.add_argument(
        "--branch",
        default=None,
        help="Optional PR branch name override (falls back to GITHUB_HEAD_REF or git HEAD).",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="Optional ISO-8601 timestamp for deterministic waiver expiry checks.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for FORK_LEDGER.yaml validation and PR diff gating."""
    args = _build_parser().parse_args(argv)
    try:
        result = check_ledger(
            args.checkout,
            ledger_path=args.ledger,
            base=args.base,
            head=args.head,
            branch=args.branch,
            as_of=args.as_of,
        )
    except LedgerError as error:
        if args.json:
            sys.stdout.write(json.dumps({"ok": False, "error": str(error)}, indent=2) + "\n")
        else:
            sys.stderr.write(f"error: {error}\n")
        return 2

    if args.json:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
    else:
        sys.stdout.write(format_text(result) + "\n")
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
