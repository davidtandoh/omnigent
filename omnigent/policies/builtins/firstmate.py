"""Runner-side merge, protected-workspace and dispatch policies for Firstmate."""

from __future__ import annotations

import fnmatch
import glob
import json
import os
import posixpath
import re
import shlex
import socket
import stat
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

from omnigent.policies.builtins._shell import (
    MAX_SHELL_NESTING,
    SHELL_TOOLS,
    is_shell_interpreter,
    is_unresolved_invocation,
    real_invocation_tokens,
    split_command_segments,
    unwrap_shell_command,
)
from omnigent.policies.builtins.github import (
    _DEFAULT_TOOL_PREFIXES,
    _canonical_tool_name,
    _classify_mcp_tool,
    _extract_repos_from_args,
    _git_subcommand_index,
)
from omnigent.policies.builtins.safety import NATIVE_WRITE_TOOLS
from omnigent.policies.schema import PolicyCallable, PolicyEvent, PolicyResponse

_ALLOW: PolicyResponse = {"result": "ALLOW"}
_SHELL = SHELL_TOOLS | {"exec_command", "run_command"}
_WRITES = NATIVE_WRITE_TOOLS | {
    "sys_os_write",
    "sys_os_edit",
    "edit",
    "edit_file",
    "write",
    "write_file",
    "create_file",
    "delete_file",
    "move_file",
    "patch",
    "apply_patch",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "MultiEdit",
    "str_replace_based_edit_tool",
}
_DISPATCH = {"sys_session_send", "sys_session_create"}
_ORG = re.compile(r"(?:^|[/@:=\s])bigspark(?:[/\s]|$)", re.IGNORECASE)
# Git uses POSIX regular expressions for value matching.
_REMOTE_PATTERN = r"(^|[/:])[Bb][Ii][Gg][Ss][Pp][Aa][Rr][Kk]/"
_REPORT_BYTES = 64 * 1024  # One short local governor or quota report per source.
_REPORT_MAX_AGE_S = 300  # Allow up to five minutes between external publisher updates.
_GIT_TIMEOUT_S = 1  # Local config lookup only. Slow or unavailable storage blocks the call.
_MAX_COMMAND_BYTES = 32768
_MAX_SCOPE_PATHS = 128  # Bound filesystem inspection per tool call.


def _deny(reason: str) -> PolicyResponse:
    return {"result": "DENY", "reason": reason}


def _tool_call(
    event: PolicyEvent, names: frozenset[str] | set[str], prefixes: tuple[str, ...] = ()
) -> tuple[str, dict[str, object]] | None:
    if event.get("type") != "tool_call":
        return None
    data = event.get("data")
    if not isinstance(data, dict):
        raise ValueError("Missing tool call data")
    name = data.get("name")
    if not isinstance(name, str) or event.get("target", name) != name:
        raise ValueError("Invalid tool name")
    if name not in names and not name.startswith(prefixes):
        return None
    args = data.get("arguments")
    if not isinstance(args, dict):
        raise ValueError("Missing tool arguments")
    return name, args


def _command(tool: str, args: dict[str, object]) -> str:
    key = {"exec_command": "cmd", "run_command": "CommandLine"}.get(tool, "command")
    value = args.get(key)
    if isinstance(value, str) and value.strip() and len(value.encode()) <= _MAX_COMMAND_BYTES:
        return value
    raise ValueError("Missing or oversized shell command")


def _invocations(command: str, depth: int = 0) -> Iterator[list[str]]:
    if depth > MAX_SHELL_NESTING:
        raise ValueError("Shell nesting limit")
    for segment in split_command_segments(command):
        words = shlex.split(segment)
        if not words:
            continue
        argv = real_invocation_tokens(words)
        if is_unresolved_invocation(argv) or not argv:
            raise ValueError("Unresolved command")
        inner = unwrap_shell_command(argv)
        if inner is not None:
            yield from _invocations(inner, depth + 1)
        elif (
            is_shell_interpreter(argv)
            or "$" in argv[0]
            or argv[0].startswith(("<", ">"))
            or argv[0] in {"if", "then", "else", "elif", "for", "while", "until", "do", "!"}
        ):
            raise ValueError("Unresolved shell program")
        else:
            yield argv


def _is_fm_pr_merge_script(argv: list[str]) -> bool:
    return bool(argv) and os.path.basename(argv[0]) == "fm-pr-merge.sh"


def _is_merge(argv: list[str]) -> bool:
    program = os.path.basename(argv[0])
    if program == "git":
        index = _git_subcommand_index(argv)
        if index is not None and "$" in argv[index]:
            raise ValueError("Unresolved Git subcommand")
        if index is not None and argv[index] == "merge":
            return True
        if index is not None and argv[index] == "pull":
            return "--ff-only" not in argv[index + 1 :]
        return False
    if program in {"gh", "gh-axi"}:
        args = iter(argv[1:])
        positional: list[str] = []
        for word in args:
            if word in {
                "--repo",
                "-R",
                "--hostname",
                "-X",
                "--method",
                "-H",
                "--header",
                "-f",
                "-F",
                "--field",
                "--raw-field",
            }:
                if next(args, None) is None:
                    raise ValueError("Missing GitHub CLI option value")
            elif not word.startswith("-"):
                if "$" in word:
                    raise ValueError("Unresolved GitHub CLI subcommand")
                positional.append(word)
        if positional[:2] == ["pr", "merge"]:
            return True
        if positional[:1] == ["api"]:
            for target in positional[1:]:
                clean = target.split("?", 1)[0].rstrip("/").casefold()
                if clean.endswith(("/merge", "/merge-upstream")):
                    return True
        return False
    return False


def _merge_text(command: str) -> bool:
    # Quotes and escapes can split command names without changing their meaning.
    normalized = re.sub(r"['\"\\]", "", command).casefold()
    return bool(re.search(r"\b(?:merge|pull|fm-pr-merge\.sh)\b|/merges\b", normalized))


def merge_authority_guard(
    *, mode: str = "human_only", on_unparseable: str = "allow_non_merge"
) -> PolicyCallable:
    """Deny raw merges by default. In ask mode the runner requests human approval."""
    if mode not in {"human_only", "ask"}:
        raise ValueError("merge_authority_guard mode must be human_only or ask")
    if on_unparseable not in {"allow_non_merge", "deny"}:
        raise ValueError("Invalid on_unparseable")

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        command = ""
        try:
            call = _tool_call(event, _SHELL, _DEFAULT_TOOL_PREFIXES)
            if call is None:
                return _ALLOW
            tool, args = call
            if tool.startswith(_DEFAULT_TOOL_PREFIXES):
                canonical = _canonical_tool_name(tool, _DEFAULT_TOOL_PREFIXES)
                if "merge" not in canonical:
                    return _ALLOW
            else:
                command = _command(tool, args)
                invocations = list(_invocations(command))
                if any(_is_fm_pr_merge_script(argv) for argv in invocations):
                    return _deny(
                        "bin/fm-pr-merge.sh mutates Bash Firstmate state and bypasses "
                        "Omnigent merge approval. Run ./bin/fm-pr-preflight.sh and "
                        "top-level gh pr merge instead."
                    )
                endpoint_merge = bool(re.search(r"/(?:merge|merges)(?:\b|$)", command))
                if not any(_is_merge(argv) for argv in invocations) and not endpoint_merge:
                    return _ALLOW
        except ValueError:
            if "fm-pr-merge.sh" in command:
                return _deny("Merge scripts bypass interactive merge approval.")
            if on_unparseable == "deny" or not command:
                return _deny("Cannot determine merge authority for this shell command.")
            if not _merge_text(command):
                return _ALLOW
        if mode == "ask":
            return {
                "result": "ASK",
                "reason": "Approve this merge for the named repository and revision?",
            }
        return _deny("Merge authority is human_only. Return the reviewed revision to the captain.")

    return evaluate


def _protected_checkout(root: Path) -> bool:
    # Git follows linked worktrees and included configuration. Only local git
    # metadata is inspected; no remote is contacted.
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    status = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "config",
            "--local",
            "--includes",
            "--get-regexp",
            r"^remote\..*\.(url|pushurl)$",
            _REMOTE_PATTERN,
        ],
        env=clean_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=_GIT_TIMEOUT_S,
        check=False,
    ).returncode
    if status not in (0, 1):
        raise ValueError("Cannot identify checkout")
    if status == 0:
        return True
    # Also inspect effective remote URLs after url.*.insteadOf / pushInsteadOf
    # rewrites (purely local; never contacts the network).
    remotes = subprocess.run(
        ["git", "-C", str(root), "remote", "-v"],
        env=clean_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_S,
        check=False,
    )
    if remotes.returncode != 0:
        raise ValueError("Cannot identify checkout remotes")
    return any(_ORG.search(line) for line in remotes.stdout.splitlines())


def _is_same_or_under(path: Path, root: Path) -> bool:
    if path.is_relative_to(root):
        return True
    if os.path.normcase("A") == os.path.normcase("a") or os.uname().sysname == "Darwin":
        if Path(os.path.normcase(str(path)).casefold()).is_relative_to(
            Path(os.path.normcase(str(root)).casefold())
        ):
            return True
    if root.exists():
        for candidate in (path, *path.parents):
            try:
                if candidate.exists() and os.path.samefile(candidate, root):
                    return True
            except OSError:
                continue
    return False


def _is_firstmate_state_path(path: Path) -> bool:
    """Return True when path targets a Firstmate operational home's state/ dir."""
    for candidate in (path, *path.parents):
        if candidate.name.casefold() != "state":
            continue
        parent = candidate.parent
        if parent.name.casefold() in {"firstmate", "firstmate-k8"}:
            return True
        if (parent / "data").is_dir() and (
            (parent / "projects").is_dir() or (parent / "omnigent" / "config.yaml").is_file()
        ):
            return True
    return False


def _protected_paths(targets: set[Path]) -> bool:
    if len(targets) > _MAX_SCOPE_PATHS:
        raise ValueError("Too many scope targets")
    roots: set[Path] = set()
    visited: set[Path] = set()
    on_station = socket.gethostname().partition(".")[0].lower() == "agent-station"
    station_infra = (Path.home() / "workspace" / "infra").resolve()
    for target in targets:
        path = target.expanduser().resolve()
        if _ORG.search(str(path)):
            return True
        if on_station and _is_same_or_under(path, station_infra):
            return True
        if _is_firstmate_state_path(path):
            return True
        for parent in (path, *path.parents):
            if parent in visited:
                break
            visited.add(parent)
            if (parent / ".git").exists() or (
                (parent / "HEAD").is_file() and (parent / "objects").is_dir()
            ):
                roots.add(parent)
                break
    # One check per distinct checkout. A single tool call spanning many repos
    # must be split rather than blocking the runner for one timeout per path.
    if len(roots) > 4:
        raise ValueError("Too many target checkouts")
    return any(_protected_checkout(root) for root in roots)


_PATCH_PATH_RE = re.compile(r"\*\*\* (?:Update File|Add File|Delete File|Move to): (.+)")
_PATCH_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_PATCH_HEREDOC_RE = re.compile(r"apply_patch +<< *'([^']+)'")
_INLINE_SCRIPT_BINS = frozenset({"python", "python3", "node", "ruby", "perl"})
_NON_PATH_ECHO_BINS = frozenset({"echo", "printf"})
_AGENT_QUOTA_PROVIDER: dict[str, tuple[str, ...]] = {
    "claude_code": ("claude",),
    "claude": ("claude",),
    "codex": ("codex",),
    "gpt": ("codex",),
    "agy": ("agy", "antigravity"),
    "gemini": ("agy", "antigravity"),
    "cursor": ("cursor",),
    "opencode": ("opencode-go", "opencode"),
    "kiro": ("kiro",),
}


def _extract_patch_text_paths(patch_text: object, *, allow_heredoc: bool = False) -> list[str]:
    if not isinstance(patch_text, str) or not patch_text:
        raise ValueError("Unidentified patch targets")

    # Match Codex's LF/CRLF line boundaries before trimming Unicode whitespace.
    lines = [line.removesuffix("\r") for line in patch_text.split("\n")]
    if any(_PATCH_CONTROL_RE.search(line) for line in lines):
        raise ValueError("Invalid patch control character or line separator")
    if allow_heredoc and (opener := _PATCH_HEREDOC_RE.fullmatch(lines[0])):
        tag = opener.group(1)
        if lines[-1] == "":
            lines.pop()
        if len(lines) < 3 or lines[-1] != tag or tag in lines[1:-1]:
            raise ValueError("Invalid patch heredoc")
        lines = lines[1:-1]

    stripped_lines = (line.strip() for line in lines)
    patch_lines = [line for line in stripped_lines if line]
    if (
        len(patch_lines) < 3
        or patch_lines[0] != "*** Begin Patch"
        or patch_lines[-1] != "*** End Patch"
    ):
        raise ValueError("Expected a single patch")

    found: list[str] = []
    for line in patch_lines[1:-1]:
        if not line.startswith("***") or line == "*** End of File":
            continue
        match = _PATCH_PATH_RE.fullmatch(line)
        if match is None:
            raise ValueError("Unrecognized patch header")
        found.append(match.group(1))
        if len(found) > _MAX_SCOPE_PATHS:
            raise ValueError("Too many patch targets")
    if not found:
        raise ValueError("Unidentified patch targets")
    return found


def _write_paths(tool: str, args: dict[str, object]) -> Iterator[str]:
    paths = args.get("paths", [])
    if not isinstance(paths, list) or len(paths) > _MAX_SCOPE_PATHS:
        raise ValueError("Invalid write path list")
    fields = ("path", "file_path", "notebook_path", "filePath", "TargetFile")
    values: list[object] = [*paths, *(args[key] for key in fields if key in args)]
    if tool == "apply_patch":
        parsed_any = False
        if "changes" in args and args["changes"] is not None:
            changes = args["changes"]
            if isinstance(changes, list) and 0 < len(changes) <= _MAX_SCOPE_PATHS:
                for change in changes:
                    if not isinstance(change, dict) or not isinstance(change.get("kind"), dict):
                        raise ValueError("Invalid patch change")
                    values.append(change.get("path"))
                    for key in ("move_path", "movePath"):
                        if change["kind"].get(key) is not None:
                            values.append(change["kind"][key])
                parsed_any = True
            elif isinstance(changes, dict) and 0 < len(changes) <= _MAX_SCOPE_PATHS:
                for change_path, detail in changes.items():
                    if not isinstance(detail, dict):
                        raise ValueError("Invalid patch change detail")
                    values.append(change_path)
                    kind = detail.get("kind")
                    if kind is not None and not isinstance(kind, dict):
                        raise ValueError("Invalid patch change kind")
                    for container in (detail, kind if isinstance(kind, dict) else {}):
                        for key in ("move_path", "movePath"):
                            if container.get(key) is not None:
                                values.append(container[key])
                parsed_any = True
            else:
                raise ValueError("Invalid patch changes")
        # Native Codex hooks carry the patch text in tool_input.command.
        for text_key in ("input", "patch", "command"):
            if text_key in args and args[text_key] is not None:
                values.extend(
                    _extract_patch_text_paths(args[text_key], allow_heredoc=text_key == "command")
                )
                parsed_any = True
        if not parsed_any:
            raise ValueError("Unidentified patch targets")
    if not values:
        raise ValueError("Unknown write target")
    for value in values:
        if not isinstance(value, str) or not value.strip() or len(value) > 4096:
            raise ValueError("Invalid write path")
        yield value


_REDIR_OPS = frozenset({"<", ">", ">>", "<>", ">|", "&>", "&>>"})


# Only infer a positional script when all flags have known arity. For example,
# a later grep -e turns an earlier operand into a filename.
_GREP_SWITCHES = "EFGPRchilLnoqrsuvwxz"
_POSITIONAL_SCRIPT_ARGS = {
    "grep": (_GREP_SWITCHES, {"-e", "--regexp"}, {"-f", "--file"}),
    "egrep": (_GREP_SWITCHES, {"-e", "--regexp"}, {"-f", "--file"}),
    "fgrep": (_GREP_SWITCHES, {"-e", "--regexp"}, {"-f", "--file"}),
    "rg": ("FHinNoqSsvwx", {"-e", "--regexp"}, {"-f", "--file"}),
    "ag": ("fFiIlLnoQsSuvwx", set(), set()),
    "sed": ("Enr", {"-e", "--expression"}, {"-f", "--file"}),
    "awk": ("", {"-e", "--source"}, {"-f", "--file"}),
    "jq": ("acCeijMnRrSs", set(), {"-f", "--from-file"}),
}
_SCRIPT_LONG_SWITCHES = {
    "--extended-regexp",
    "--fixed-strings",
    "--line-number",
    "--ignore-case",
    "--no-filename",
    "--with-filename",
    "--quiet",
    "--silent",
    "--hidden",
    "--raw-output",
    "--compact-output",
    "--slurp",
    "--null-input",
    "--raw-input",
}
_STRICT_SCRIPT_LONG_SWITCHES: dict[str, frozenset[str]] = {
    "sed": frozenset({"--quiet", "--silent", "--regexp-extended"}),
    "awk": frozenset(),
}
# Admit only complete read-only sed commands. Slashes and escapes in patterns
# and replacements are data, while substitution flags have their own allowlist.
_SED_PATTERN = r"(?:\\[^\n]|[^/\\\n])*"
_SED_ADDRESS = rf"(?:[0-9]+|\$|/{_SED_PATTERN}/)"
_READ_ONLY_SED = re.compile(
    rf"[ \t]*(?:{_SED_ADDRESS}(?:[ \t]*,[ \t]*{_SED_ADDRESS})?[ \t]*!?[ \t]*)?"
    rf"(?:[=dDgGhHlnNpPqQxz]|s/{_SED_PATTERN}/{_SED_PATTERN}/[0-9gipIMm]*)[ \t]*"
)
_EFFECTFUL_AWK = re.compile(r"[>|]|\b(?:system\s*\(|getline\b)")

_GH_TITLE = {"-t", "--title"}
_GH_BODY = {"-b", "--body"}
_GH_FORMAT = {"-q", "--jq", "-t", "--template"}
_GH_SEARCH = {"-S", "--search"}
_GH_TEXT_OPTIONS = {
    ("pr", "create"): _GH_TITLE | _GH_BODY,
    ("pr", "edit"): _GH_TITLE | _GH_BODY,
    ("pr", "comment"): _GH_BODY,
    ("pr", "review"): _GH_BODY,
    ("pr", "merge"): _GH_BODY | {"-t", "--subject"},
    ("pr", "view"): _GH_FORMAT,
    ("pr", "list"): _GH_FORMAT | _GH_SEARCH,
    ("issue", "create"): _GH_TITLE | _GH_BODY,
    ("issue", "edit"): _GH_TITLE | _GH_BODY,
    ("issue", "comment"): _GH_BODY,
    ("issue", "view"): _GH_FORMAT,
    ("issue", "list"): _GH_FORMAT | _GH_SEARCH,
    ("discussion", "comment"): {"--body"},
    ("release", "create"): _GH_TITLE,
    ("release", "edit"): _GH_TITLE,
    ("secret", "set"): _GH_BODY,
    ("variable", "set"): _GH_BODY,
    ("attestation", "verify"): _GH_FORMAT,
}


def _classify_cli_arguments(
    tokens: list[str],
    text_options: set[str],
    path_options: set[str],
    *,
    attached_text: tuple[str, ...] = (),
    script_switches: str | None = None,
    strict_long_switches: frozenset[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Keep uncertain operands path-checked while recognizing known text values."""
    paths: list[str] = []
    text: list[str] = []
    first_operand: int | None = None
    positional_script = script_switches is not None
    options_ended = False
    long_switches = _SCRIPT_LONG_SWITCHES if strict_long_switches is None else strict_long_switches
    remaining = iter(tokens)
    for token in remaining:
        if options_ended or token == "-" or not token.startswith("-"):
            if first_operand is None:
                first_operand = len(paths)
            paths.append(token)
            continue
        if token == "--":
            options_ended = True
            paths.append(token)
            continue
        option, separator, value = token.partition("=")
        if not token.startswith("--"):
            flags = token[1:]
            if script_switches is not None:
                flags = flags.lstrip(script_switches)
                if not flags:
                    paths.append(token)
                    continue
            option = "-" + flags[0]
            value = flags[1:]
            separator = value
        if option in text_options or (separator and option in attached_text):
            positional_script = False
            text.append(value if separator else next(remaining, ""))
        elif option in path_options:
            positional_script = False
            paths.extend((option, value if separator else next(remaining, "")))
        else:
            known_switch = option in long_switches
            if strict_long_switches is not None and (not known_switch or separator):
                raise ValueError("Cannot determine script argument with an unknown option")
            positional_script = positional_script and known_switch
            paths.append(token)
    if positional_script and first_operand is not None:
        text.append(paths.pop(first_operand))
    return paths, text


def _classify_segment_tokens(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Separate filesystem operands from explicit non-path arguments."""
    path_tokens: list[str] = []
    non_path_tokens: list[str] = []
    cmd_tokens: list[str] = []
    expect_redir = False
    for token in tokens:
        if expect_redir:
            path_tokens.append(token)
            expect_redir = False
            continue
        if token in _REDIR_OPS:
            path_tokens.append(token)
            expect_redir = True
            continue
        cmd_tokens.append(token)
    if not cmd_tokens:
        return path_tokens, non_path_tokens
    idx = 0
    while idx < len(cmd_tokens) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", cmd_tokens[idx]):
        path_tokens.append(cmd_tokens[idx])
        idx += 1
    if idx >= len(cmd_tokens):
        return path_tokens, non_path_tokens
    program = os.path.basename(cmd_tokens[idx])
    path_tokens.append(cmd_tokens[idx])
    rest = cmd_tokens[idx + 1 :]
    if program in _NON_PATH_ECHO_BINS:
        non_path_tokens.extend(rest)
        return path_tokens, non_path_tokens
    if program in _INLINE_SCRIPT_BINS:
        expect_script = False
        for token in rest:
            if expect_script:
                non_path_tokens.append(token)
                expect_script = False
            elif token in {"-c", "-e"}:
                path_tokens.append(token)
                expect_script = True
            else:
                path_tokens.append(token)
        return path_tokens, non_path_tokens
    if program in _POSITIONAL_SCRIPT_ARGS:
        switches, text_options, path_options = _POSITIONAL_SCRIPT_ARGS[program]
        paths, text = _classify_cli_arguments(
            rest,
            text_options,
            path_options,
            script_switches=switches,
            strict_long_switches=_STRICT_SCRIPT_LONG_SWITCHES.get(program),
        )
        if program == "sed" and any(
            not _READ_ONLY_SED.fullmatch(part) for script in text for part in script.split(";")
        ):
            raise ValueError("Cannot verify a read-only sed script")
        if program == "awk" and any(_EFFECTFUL_AWK.search(script) for script in text):
            raise ValueError("Potential awk file access or command execution")
        return path_tokens + paths, text
    if program in {"gh", "gh-axi"} and len(rest) >= 2:
        subcommand = (rest[0], rest[1])
        text_options = _GH_TEXT_OPTIONS.get(subcommand, set())
        path_options = {"-F", "--body-file"} if "--body" in text_options else set()
        if subcommand == ("attestation", "verify"):
            path_options = {"-b", "--bundle"}
        paths, text = _classify_cli_arguments(rest[2:], text_options, path_options)
        return path_tokens + rest[:2] + paths, text
    if program == "git":
        git_argv = cmd_tokens[idx:]
        sub_idx = _git_subcommand_index(git_argv)
        subcmd = git_argv[sub_idx] if sub_idx is not None and sub_idx < len(git_argv) else ""
        if sub_idx is not None and subcmd in {"log", "show"}:
            # Git takes format and pretty values only with an equals sign.
            paths, text = _classify_cli_arguments(
                git_argv[sub_idx + 1 :], {"--grep"}, set(), attached_text=("--format", "--pretty")
            )
            return path_tokens + git_argv[1 : sub_idx + 1] + paths, text
        if sub_idx is not None and subcmd in {"commit", "tag"}:
            # Keep pre-subcommand git flags + subcommand itself as path tokens.
            path_tokens.extend(git_argv[1 : sub_idx + 1])
            expect_msg = False
            after_double_dash = False
            for token in git_argv[sub_idx + 1 :]:
                if after_double_dash:
                    path_tokens.append(token)
                elif expect_msg:
                    non_path_tokens.append(token)
                    expect_msg = False
                elif token == "--":
                    path_tokens.append(token)
                    after_double_dash = True
                elif token in {"-m", "--message"}:
                    path_tokens.append(token)
                    expect_msg = True
                elif token.startswith("--message=") or (token.startswith("-m") and len(token) > 2):
                    non_path_tokens.append(token)
                else:
                    path_tokens.append(token)
            return path_tokens, non_path_tokens
    path_tokens.extend(rest)
    return path_tokens, non_path_tokens


def _shell_scope(command: str) -> tuple[list[str], list[str], list[tuple[str, tuple[str, ...]]]]:
    """Include redirection targets, explicit non-path args, and ordered directory ops."""
    path_words: list[str] = []
    non_path_words: list[str] = []
    dir_ops: list[tuple[str, tuple[str, ...]]] = []
    for segment in split_command_segments(command):
        lexer = shlex.shlex(segment, posix=True, punctuation_chars="<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        seg_paths, seg_non_paths = _classify_segment_tokens(list(lexer))
        path_words.extend(seg_paths)
        non_path_words.extend(seg_non_paths)
    for argv in _invocations(command):
        seg_paths, seg_non_paths = _classify_segment_tokens(argv)
        path_words.extend(seg_paths)
        non_path_words.extend(seg_non_paths)
        program = os.path.basename(argv[0])
        if program == "cd":
            args = argv[1:] if argv[1:2] != ["--"] else argv[2:]
            if len(args) != 1 or args[0].startswith("-"):
                raise ValueError("Use an explicit directory")
            dir_ops.append(("cd", (args[0],)))
        elif program in {"pushd", "popd"}:
            raise ValueError("Cannot inspect the shell directory stack")
        elif program == "git":
            end = _git_subcommand_index(argv)
            flags = iter(argv[1:end])
            git_dirs: list[str] = []
            for flag in flags:
                if flag == "-C":
                    git_dirs.append(next(flags, ""))
                elif flag.startswith("-C"):
                    git_dirs.append(flag[2:])
            if git_dirs:
                dir_ops.append(("git_c", tuple(git_dirs)))
    if sum(len(dirs) for _, dirs in dir_ops) > 8:
        raise ValueError("Too many working directories in one shell call")
    return path_words, non_path_words, dir_ops


def _targets_protected_station(words: list[str]) -> bool:
    if not any("agent-station" in word.casefold() for word in words):
        return False
    # An SSH shell can use a remote cwd or links the runner cannot inspect.
    if any(os.path.basename(word) == "ssh" for word in words):
        return True
    for word in words:
        _, host, target = word.casefold().partition("agent-station:")
        if host:
            normalized = posixpath.normpath(target)
            if re.search(r"(?:^|/)workspace/infra(?:/|$)", normalized):
                return True
    return False


def _read_only_command(command: str) -> bool:
    """Prove a bounded command read-only; unknown syntax and options fail closed."""
    if any(char in command for char in ("$", "`", ">", "<")):
        return False
    try:
        segments = split_command_segments(command)
        for segment in segments:
            argv = shlex.split(segment)
            if not argv:
                continue
            program, args = os.path.basename(argv[0]), argv[1:]
            if "/" in argv[0] and os.path.dirname(argv[0]) not in {"/bin", "/usr/bin"}:
                return False
            if program == "file" and any(arg in {"-C", "--compile"} for arg in args):
                return False
            if program == "uniq":
                # A second positional operand is an output file.
                if sum(not arg.startswith("-") for arg in args) > 1:
                    return False
                continue
            if program in {"ls", "cat", "head", "tail", "wc", "stat", "file", "cut", "tr"}:
                continue
            if program in {"grep", "rg"}:
                if any(arg.startswith(("--pre", "--hostname-bin")) for arg in args):
                    return False
                continue
            if program == "sort":
                if any(
                    arg.startswith("-") and not arg.startswith("--") and "o" in arg for arg in args
                ):
                    return False
                if any(arg.startswith(("-o", "--output", "--compress-program")) for arg in args):
                    return False
                continue
            if program == "find":
                if any(
                    arg.startswith(("-exec", "-delete", "-ok", "-fprint", "-fls")) for arg in args
                ):
                    return False
                continue
            if program == "git":
                # Reject config overrides, external diff drivers and output files.
                if not args or args[0].startswith("-"):
                    return False
                if any(
                    arg.startswith(
                        ("--output", "--ext-diff", "--textconv", "--exec", "--open-files", "-O")
                    )
                    for arg in args
                ):
                    return False
                if args[0] in {
                    "status",
                    "log",
                    "show",
                    "diff",
                    "grep",
                    "ls-files",
                    "rev-parse",
                    "cat-file",
                    "ls-remote",
                }:
                    continue
                if args[:2] in (["branch", "--list"], ["worktree", "list"]):
                    continue
                return False
            if program == "gh":
                if args[:2] in (["pr", "view"], ["pr", "list"], ["pr", "checks"], ["pr", "diff"]):
                    continue
                if args[:1] == ["search"]:
                    continue
                if args[:1] == ["api"]:
                    for index, arg in enumerate(args):
                        if arg.startswith(("-f", "-F", "--field", "--raw-field", "--input")):
                            return False
                        if arg in {"-X", "--method"}:
                            if args[index + 1 : index + 2] != ["GET"]:
                                return False
                        elif arg.startswith(("-X", "--method=")) and arg not in {
                            "-XGET",
                            "--method=GET",
                        }:
                            return False
                    continue
                return False
            if program == "jq":
                if any(arg.startswith(("-f", "--from-file", "-L")) for arg in args):
                    return False
                continue
            if program in {"sed", "awk"}:
                if program == "awk" and any(arg.startswith(("-f", "--file")) for arg in args):
                    return False
                _, scripts = _classify_segment_tokens(argv)
                if not scripts:
                    return False
                if program == "sed":
                    if "-n" not in args or any(
                        arg.startswith(("-i", "-f", "--in-place", "--file")) for arg in args
                    ):
                        return False
                    if any(
                        not _READ_ONLY_SED.fullmatch(part)
                        for script in scripts
                        for part in script.split(";")
                    ):
                        return False
                elif any(_EFFECTFUL_AWK.search(script) for script in scripts):
                    return False
                continue
            return False
        return bool(segments)
    except ValueError:
        return False


def protected_scope_guard(
    event: PolicyEvent | None = None,
    *,
    allow_read_only: bool = True,
    on_unresolvable: str = "allow_reads",
    protected_targets: list[str] | None = None,
) -> PolicyResponse | PolicyCallable:
    """Configure protected destinations while retaining direct-call consumers."""
    if on_unresolvable not in {"allow_reads", "deny"}:
        raise ValueError("Invalid on_unresolvable")
    if not isinstance(allow_read_only, bool):
        raise ValueError("allow_read_only must be boolean")
    patterns = tuple(protected_targets or ())
    if len(patterns) > _MAX_SCOPE_PATHS or any(not isinstance(p, str) or not p for p in patterns):
        raise ValueError("Invalid protected_targets")

    def evaluate(event: PolicyEvent) -> PolicyResponse:
        call = _tool_call(event, _SHELL)
        read_only = False
        if call is not None:
            try:
                read_only = _read_only_command(_command(*call))
            except ValueError:
                read_only = False
        result = _protected_scope_guard(event, patterns, on_unresolvable != "deny")
        unresolved = (
            result.get("reason") == "Cannot establish the target workspace for this operation."
        )
        if read_only and allow_read_only and (not unresolved or on_unresolvable == "allow_reads"):
            return _ALLOW
        return result

    return evaluate(event) if event is not None else evaluate


def _protected_scope_guard(
    event: PolicyEvent, patterns: tuple[str, ...], resolve_globs: bool
) -> PolicyResponse:
    """Reject protected file/command destinations and unidentified write targets."""
    try:
        call = _tool_call(
            event,
            _SHELL | _WRITES | {"sys_session_create", "sys_session_send"},
            _DEFAULT_TOOL_PREFIXES,
        )
        if call is None:
            return _ALLOW
        tool, args = call
        if tool.startswith(_DEFAULT_TOOL_PREFIXES):
            kind = _classify_mcp_tool(_canonical_tool_name(tool, _DEFAULT_TOOL_PREFIXES), True)
            if kind in {"allow", "read"}:
                return _ALLOW
            repos = _extract_repos_from_args(args)
            if not repos or any(repo.startswith("bigspark/") for repo in repos):
                return _deny("GitHub write targets a protected or unidentified repository.")
            return _ALLOW
        if tool == "sys_session_create":
            if args.get("placement") != "host":
                return _ALLOW
            workspace, host = args.get("workspace"), args.get("host_id")
            if not isinstance(workspace, str) or not isinstance(host, str):
                return _deny("Unknown host workspace.")
            if _ORG.search(workspace) or _targets_protected_station([f"{host}:{workspace}"]):
                return _deny("The target workspace is protected.")
            return _ALLOW
        if tool == "sys_session_send":
            raw_args = args.get("args")
            if raw_args is None or isinstance(raw_args, str):
                return _ALLOW
            if not isinstance(raw_args, dict):
                return _deny("Cannot establish the target workspace for this operation.")
            raw_workspace = raw_args.get("workspace")
            if raw_workspace is None:
                return _ALLOW
            if not isinstance(raw_workspace, str):
                return _deny("Cannot establish the target workspace for this operation.")
            if (
                not raw_workspace
                or len(raw_workspace) > 4096
                or raw_workspace != raw_workspace.strip()
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_workspace)
                or "$" in raw_workspace
                or any(char in raw_workspace for char in "*?[")
            ):
                return _deny("Cannot establish the target workspace for this operation.")
            candidate = Path(raw_workspace)
            if not candidate.is_absolute():
                return _deny("Cannot establish the target workspace for this operation.")
            if (
                _ORG.search(raw_workspace)
                or _targets_protected_station([raw_workspace])
                or _protected_paths({candidate})
            ):
                return _deny("The target workspace is protected.")
            return _ALLOW
        shell = tool in _SHELL
        non_path_words: list[str] = []
        if tool == "apply_patch":
            # The hook context identifies the workspace where Codex applies the patch.
            hook_cwd = event.get("context", {}).get("working_directory")
            base = Path(hook_cwd) if isinstance(hook_cwd, str) else None
            if base is None or not base.is_absolute():
                cwd, bases = "", set()
            else:
                cwd, bases = str(base), {base}
        else:
            session_cwd = event.get("context", {}).get("working_directory")
            workspace = Path(
                session_cwd
                if isinstance(session_cwd, str)
                else os.environ.get("OMNIGENT_RUNNER_WORKSPACE", ".")
            ).expanduser()
            cwd = args.get("cwd", args.get("workdir", args.get("Cwd", ".")))
            if not isinstance(cwd, str) or not cwd:
                raise ValueError("Invalid working directory")
            base = workspace / Path(cwd).expanduser()
            bases = {workspace, base}
        if shell and base is not None:
            words, non_path_words, dir_ops = _shell_scope(_command(tool, args))
            possible_cwds = {base}
            for kind, dirs in dir_ops:
                if kind == "cd":
                    expanded = dirs[0].replace("${HOME}/", "~/").replace("$HOME/", "~/")
                    if not expanded or "$" in expanded or any(c in expanded for c in "*?["):
                        raise ValueError("Unresolved working directory")
                    target_path = Path(expanded).expanduser()
                    next_cwds = {cwd_base / target_path for cwd_base in possible_cwds}
                    # Keep prior cwds too so a failed or skipped cd cannot hide the real target.
                    possible_cwds |= next_cwds
                    if len(possible_cwds) > 16:
                        raise ValueError("Too many possible working directories")
                    bases |= possible_cwds
                else:
                    for cwd_base in possible_cwds:
                        git_dir = cwd_base
                        for directory in dirs:
                            expanded = directory.replace("${HOME}/", "~/").replace("$HOME/", "~/")
                            if (
                                not expanded
                                or "$" in expanded
                                or any(c in expanded for c in "*?[")
                            ):
                                raise ValueError("Unresolved git directory")
                            git_dir = git_dir / Path(expanded).expanduser()
                            bases.add(git_dir)
                    if len(bases) > 32:
                        raise ValueError("Too many working directory bases")
        else:
            words = list(_write_paths(tool, args))
        all_words = [*words, *non_path_words]
        targets = set(bases)
        if len(all_words) > 4 * _MAX_SCOPE_PATHS:
            raise ValueError("Too many operands")
        if _targets_protected_station([cwd, *all_words]):
            return _deny("Remote scope includes the protected station workspace or shell.")
        for word in all_words:
            if _ORG.search(word) or (shell and _ORG.search(word.removeprefix("-R"))):
                return _deny("The repository belongs to a protected organization.")
        for word in words:
            value = word
            if shell:
                value = word.removeprefix("-R").removeprefix("-C")
                if "=" in value:
                    value = value.split("=", 1)[1]
                value = value.replace("${HOME}/", "~/").replace("$HOME/", "~/")
                if "$" in value:
                    raise ValueError("Unresolved shell operand")
                if any(char in value for char in "*?["):
                    if not resolve_globs:
                        raise ValueError("Unresolved shell operand")
                    matched = False
                    for directory in bases:
                        for match in glob.iglob(str(directory / value)):
                            targets.add(Path(match))
                            matched = True
                            if len(targets) > _MAX_SCOPE_PATHS:
                                raise ValueError("Too many scope targets")
                    if not matched:
                        raise ValueError("Unresolved shell operand")
                    continue
                if not value or value.startswith("-") or value in _REDIR_OPS or "://" in value:
                    continue
            path = Path(value)
            if tool != "apply_patch":
                path = path.expanduser()
            if path.is_absolute():
                targets.add(path)
            elif not bases:
                raise ValueError("A relative patch target requires the session working directory")
            else:
                targets.update(directory / path for directory in bases)
        if any(
            fnmatch.fnmatch(str(target.resolve()), pattern)
            or any(fnmatch.fnmatch(str(parent), pattern) for parent in target.resolve().parents)
            for target in targets
            for pattern in patterns
        ) or _protected_paths(targets):
            return _deny("The target checkout or workspace is protected.")
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        return _deny("Cannot establish the target workspace for this operation.")
    return _ALLOW


def _status_report(path: str) -> dict[str, object]:
    if not os.path.isabs(path):
        raise ValueError("Expected an absolute status path")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or not 0 <= time.time() - info.st_mtime <= _REPORT_MAX_AGE_S
        ):
            raise ValueError("Expected a current regular file")
        raw = handle.read(_REPORT_BYTES + 1)
    if len(raw) > _REPORT_BYTES:
        raise ValueError("Report too large")
    report = json.loads(raw)
    if not isinstance(report, dict):
        raise ValueError("Expected a JSON object")
    return report


def admission_preflight_guard(event: PolicyEvent) -> PolicyResponse:
    """Check operator-published evidence at every dispatch, including session creation."""
    try:
        call = _tool_call(event, _DISPATCH)
        if call is None:
            return _ALLOW
        _, call_args = call
        keel_path = os.environ.get("FIRSTMATE_KEEL_STATUS_FILE")
        quota_path = os.environ.get("FIRSTMATE_QUOTA_FILE")
        require_admission = os.environ.get("FIRSTMATE_REQUIRE_ADMISSION", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        if require_admission and (keel_path is None or quota_path is None):
            return _deny(
                "FIRSTMATE_REQUIRE_ADMISSION is set, but Keel or quota-axi evidence path is unset."
            )
        if keel_path is not None:
            if _status_report(keel_path).get("status") != "GREEN":
                return _deny("Keel governor did not report GREEN. Check the external governor.")
        if quota_path is not None:
            providers = _status_report(quota_path).get("providers")
            if not isinstance(providers, list) or not providers:
                return _deny("quota-axi did not report any providers.")
            by_provider: dict[str, dict[str, object]] = {}
            for row in providers:
                if not isinstance(row, dict) or not isinstance(row.get("state"), dict):
                    return _deny("Invalid quota-axi provider record.")
                provider = row.get("provider")
                if not isinstance(provider, str) or not re.fullmatch(r"[\w.-]{1,64}", provider):
                    return _deny("Invalid quota-axi provider name.")
                if provider in by_provider:
                    return _deny(f"Duplicate quota-axi provider record: {provider}.")
                by_provider[provider] = row
            claude_row = by_provider.get("claude")
            if (
                claude_row is not None
                and isinstance(claude_row.get("state"), dict)
                and claude_row["state"].get("status") == "auth_required"
            ):
                return _deny("claude: auth_required. Restore authentication before dispatch.")
            raw_agent = call_args.get("agent") or call_args.get("agent_id")
            target_candidates = (
                _AGENT_QUOTA_PROVIDER.get(raw_agent) if isinstance(raw_agent, str) else None
            )
            if target_candidates is not None:
                matched = next(
                    (by_provider[c] for c in target_candidates if c in by_provider), None
                )
                if matched is None:
                    return _deny(
                        f"{target_candidates[0]}: quota status unavailable. "
                        "Refresh the quota-axi report."
                    )
                rows_to_check = [(str(matched["provider"]), matched)]
            else:
                return _deny(
                    "Cannot determine target provider for quota admission. Specify a known agent."
                )
            for provider, row in rows_to_check:
                state = row["state"]
                if not isinstance(state, dict):
                    return _deny("Invalid quota-axi provider record.")
                status = state.get("status")
                if status == "auth_required":
                    return _deny(
                        f"{provider}: auth_required. Restore authentication before dispatch."
                    )
                if row.get("notSetUp") is True:
                    return _deny(
                        f"{provider}: provider is not set up. "
                        "Configure authentication before dispatch."
                    )
                if status != "fresh":
                    return _deny(
                        f"{provider}: quota status unavailable. Refresh the quota-axi report."
                    )
    except (OSError, ValueError, RecursionError):
        return _deny("Dispatch needs a valid, current external admission report.")
    return _ALLOW


POLICY_REGISTRY = [
    {
        "handler": f"{__name__}.merge_authority_guard",
        "kind": "factory",
        "name": "Firstmate Merge Authority",
        "description": "Deny raw merges or require an interactive approval for each merge.",
        "params_schema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["human_only", "ask"], "default": "human_only"},
                "on_unparseable": {
                    "type": "string",
                    "enum": ["allow_non_merge", "deny"],
                    "default": "allow_non_merge",
                },
            },
        },
    },
    {
        "handler": f"{__name__}.protected_scope_guard",
        "kind": "factory",
        "name": "Firstmate Protected Workspaces",
        "description": "Block shell commands and file writes targeting protected checkouts.",
        "params_schema": {
            "type": "object",
            "properties": {
                "allow_read_only": {"type": "boolean", "default": True},
                "on_unresolvable": {
                    "type": "string",
                    "enum": ["allow_reads", "deny"],
                    "default": "allow_reads",
                },
                "protected_targets": {"type": "array", "items": {"type": "string"}, "default": []},
            },
        },
    },
    {
        "handler": f"{__name__}.admission_preflight_guard",
        "kind": "callable",
        "name": "Firstmate Dispatch Admission",
        "description": "Check configured external governor and quota reports at dispatch.",
    },
]
