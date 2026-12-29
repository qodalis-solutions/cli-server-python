#!/usr/bin/env python3
"""The rename of the Python server from ``qcli`` / ``cli-server`` to ``qd`` / ``server`` (spec 2026-12-29-qd-rename-design).

Applied once, on the 3.0.0 tree, in this order (longest match first, case preserved):

1. moves (``git mv``): the packages ``qodalis_cli*`` -> ``qodalis_server*`` and every ``cli_<x>.py`` module that is not the
   command model (``kept-identifiers.txt``) -> ``qd_<x>.py``;
2. package names, repository names, module names, entry-point groups;
3. ``QCLI`` / ``Qcli`` / ``qcli`` -> ``QD`` / ``Qd`` / ``qd`` (routes, variables, token prefix, tables, source ids, lock keys,
   Redis, RabbitMQ, headers, cookie, provider ids, data folder, loggers), except the frozen strings (``frozen-strings.txt``);
4. identifiers: ``ICli`` -> ``IQd``, ``Cli`` -> ``Qd`` (PascalCase word part), ``cli_`` -> ``qd_`` and ``CLI_`` -> ``QD_`` segments,
   except the kept command model.

Run from the repository root: ``python scripts/rename-qd/codemod.py [--dry-run]``.  Not meant to run twice.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
DRY = "--dry-run" in sys.argv

TEXT_SUFFIXES = {
    ".py", ".md", ".toml", ".yml", ".yaml", ".json", ".txt", ".sh", ".cfg", ".ini", ".html", ".js", ".ts", ".css",
    ".in", ".lock", ".env", ".example", "", ".xml", ".svg", ".qcli", ".jsonl", ".sh",
}

#: Not rewritten: history, this tool, the 3.0.0 state written by the other servers, the shared upgrade fixture.
EXCLUDED_PREFIXES = (
    "CHANGELOG.md",
    "scripts/rename-qd/",
    "fixtures/upgrade/",
    "tests/fixtures/node-written/",
    "tests/fixtures/dotnet-written/",
    "tests/fixtures/python-written/",
    ".venv/",
    ".git/",
)

#: What a command is: these words in a name keep the ``Cli`` / ``cli_`` of the command model (spec: "The command model keeps Cli").
KEEP_WORDS = ("Command", "Processor", "Module", "Output")
KEEP_SNAKE_SEGMENTS = {"command", "processor", "module", "output", "prompt"}
#: Names without those words that are still the command model (what a command's signature uses, what it answers).
KEEP_EXTRA = {
    "CliResponseBuilder", "ICliResponseBuilder", "CliServerResponse", "CliServerKeyValueEntry", "CliServerTablePage",
    "CliProgress", "CliPromptStream", "CliPromptStreams", "CliPromptHandler", "CliPromptUnavailableError",
}
#: Words that match ``KEEP_WORDS`` but are not a command: renamed.
RENAME_ANYWAY = {"CliDemoOrderProcessor", "CliDemoFailEventProcessor"}
KEEP_SNAKE_EXTRA = {"cli_server_response", "cli_response_builder", "cli_server_key_value_entry", "cli_progress"}

#: Frozen: their bytes feed key derivations or authenticated data of stored values (see frozen-strings.txt).
FROZEN_PATTERNS = [
    re.compile(r"qcli-secret-key:"),
    re.compile(r"qcli-secret:"),
    re.compile(r'b"qcli-messaging"'),
    re.compile(r'(?<="QCLI_CONTENT_SALT", )"qcli-content"'),
]

#: A token with a ``cli`` segment that is not ours (the Docker, Redis, AWS CLI binaries): left alone.
SNAKE_PROTECT = {"redis_cli", "docker_cli", "aws_cli", "compose_cli", "make_cli", "COMPOSE_INTERACTIVE_NO_CLI", "Qodalis_CLI"}


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True)


def tracked() -> list[str]:
    return [p for p in git("ls-files").split("\n") if p]


def excluded(path: str) -> bool:
    return path.startswith(EXCLUDED_PREFIXES)


def is_test(path: str) -> bool:
    return "/tests/" in path or path.startswith("tests/")


def is_text(path: str) -> bool:
    p = Path(path)
    if p.name in {"Dockerfile", "LICENSE", ".gitignore", ".dockerignore", "Makefile"}:
        return True
    return p.suffix in TEXT_SUFFIXES and p.name != "package-lock.json"


# ------------------------------------------------------------------------------------------------ the kept set


def camel_keep(tok: str) -> bool:
    if tok in RENAME_ANYWAY:
        return False
    return tok in KEEP_EXTRA or any(w in tok for w in KEEP_WORDS)


def snake_keep(tok: str) -> bool:
    return tok in KEEP_SNAKE_EXTRA or bool(KEEP_SNAKE_SEGMENTS & set(tok.lower().split("_")))


CAMEL_TOKEN = re.compile(r"\b(?:Test)?I?Cli[A-Z][A-Za-z0-9]*\b")
SNAKE_TOKEN = re.compile(r"[A-Za-z0-9_]+")


def has_cli_segment(tok: str) -> bool:
    segs = tok.lower().split("_")
    return "cli" in segs and tok.lower() != "cli"


def rename_snake(tok: str) -> str:
    """``create_cli_server`` -> ``create_qd_server`` (a ``cli`` segment of a snake or upper snake token)."""
    out = []
    for seg in tok.split("_"):
        if seg == "cli":
            out.append("qd")
        elif seg == "CLI":
            out.append("QD")
        else:
            out.append(seg)
    return "_".join(out)


def stem_new(stem: str) -> str:
    """The new name of a module stem (``cli_cache`` -> ``qd_cache``); the command model's modules keep theirs."""
    if not has_cli_segment(stem) or stem.startswith("test_"):
        return stem
    return stem if snake_keep(stem) else rename_snake(stem)


# ------------------------------------------------------------------------------------------------ step 1: moves


def plan_moves(paths: list[str]) -> list[tuple[str, str]]:
    moves: list[tuple[str, str]] = []
    seen_dirs: set[str] = set()
    for p in paths:
        parts = p.split("/")
        new = list(parts)
        for i, part in enumerate(parts[:-1]):
            if re.fullmatch(r"qodalis_cli(_[a-z0-9_]+)?", part):
                rest = part[len("qodalis_cli"):]
                if rest.startswith("_server_abstractions"):
                    new[i] = "qodalis_server_abstractions"
                elif rest.startswith("_server_"):
                    new[i] = "qodalis_server_" + rest[len("_server_"):]
                else:
                    new[i] = "qodalis_server" + rest
            elif part == "qcli_hello_plugin":
                new[i] = "qd_hello_plugin"
        name = parts[-1]
        if name.endswith(".py"):
            stem = name[:-3]
            s2 = stem
            if stem.startswith("test_") and has_cli_segment(stem) and re.fullmatch(r"test_cli_(caller|log_socket_manager)", stem):
                s2 = rename_snake(stem)
            else:
                s2 = stem_new(stem)
            new[-1] = s2 + ".py"
        np_ = "/".join(new)
        if np_ != p:
            moves.append((p, np_))
        # a directory renamed: record once
        for i in range(len(parts) - 1):
            if parts[i] != new[i]:
                seen_dirs.add("/".join(parts[: i + 1]) + "->" + "/".join(new[: i + 1]))
    return moves


# ------------------------------------------------------------------------------------------------ step 2-4: text


def package_names(s: str) -> str:
    s = s.replace("@qodalis/cli-server-portal", "@qodalis/server-portal")
    s = re.sub(r"@qodalis/cli-server-(node|abstractions|plugin-)", r"@qodalis/server-\1", s)
    s = s.replace("qodalis-cli-server", "qodalis-server")
    s = s.replace("qodalis_cli_server_plugin_", "qodalis_server_plugin_")
    s = s.replace("qodalis_cli_server_", "qodalis_server_")
    s = s.replace("qodalis_cli_server", "qodalis_server")
    s = s.replace("qodalis_cli", "qodalis_server")
    s = re.sub(r"\bcli-server-(python|node|dotnet)\b", r"server-\1", s)
    return s


def qcli_forms(s: str) -> str:
    s = s.replace("QCLI", "QD").replace("Qcli", "Qd").replace("qcli", "qd")
    return s


def camel_identifiers(s: str, kept: set[str]) -> str:
    def repl(m: re.Match[str]) -> str:
        whole = m.group(0)
        prefix = "Test" if whole.startswith("Test") else ""
        tok = whole[len(prefix):]
        if camel_keep(tok):
            kept.add(tok)
            return whole
        return prefix + ("IQd" if tok.startswith("ICli") else "Qd") + tok[4 if tok.startswith("ICli") else 3:]

    return CAMEL_TOKEN.sub(repl, s)


def snake_identifiers(s: str, path: str, snake_set: set[str]) -> str:
    if is_test(path):
        # tests: only the names the server code renamed (a test's own prose, e.g. the Docker CLI, is left)
        for tok in sorted(snake_set, key=len, reverse=True):
            s = re.sub(r"(?<![A-Za-z0-9])" + re.escape(tok) + r"(?![A-Za-z0-9])", rename_snake(tok), s)
        return s

    def repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        if not has_cli_segment(tok) or tok.startswith("qodalis_"):
            return tok
        if tok in SNAKE_PROTECT or snake_keep(tok):
            return tok
        return rename_snake(tok)

    return SNAKE_TOKEN.sub(repl, s)


def collect_snake_set(texts: dict[str, str]) -> set[str]:
    found: set[str] = set()
    for path, text in texts.items():
        if is_test(path) or not path.endswith((".py", ".md", ".toml")):
            continue
        for tok in set(SNAKE_TOKEN.findall(text)):
            if has_cli_segment(tok) and not tok.startswith(("qodalis_", "test_")) and tok not in SNAKE_PROTECT and not snake_keep(tok):
                found.add(tok)
    return found


def transform(text: str, path: str, snake_set: set[str], kept: set[str]) -> str:
    frozen: list[str] = []

    def freeze(m: re.Match[str]) -> str:
        frozen.append(m.group(0))
        return f"\x00F{len(frozen) - 1}\x00"

    for pat in FROZEN_PATTERNS:
        text = pat.sub(freeze, text)
    text = package_names(text)
    text = qcli_forms(text)
    text = camel_identifiers(text, kept)
    text = snake_identifiers(text, path, snake_set)
    for i, original in enumerate(frozen):
        text = text.replace(f"\x00F{i}\x00", original)
    return text


def main() -> int:
    paths = tracked()
    moves = plan_moves([p for p in paths if not excluded(p)])
    if not DRY:
        for old, new in moves:
            (ROOT / new).parent.mkdir(parents=True, exist_ok=True)
            git("mv", old, new)
    else:
        print(f"{len(moves)} moves, e.g. {moves[:3]}")
    moved = {old: new for old, new in moves}
    current = [moved.get(p, p) if not DRY else p for p in paths]
    texts: dict[str, str] = {}
    for p in current:
        if excluded(p) or not is_text(p):
            continue
        try:
            texts[p] = (ROOT / p).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
    snake_set = collect_snake_set(texts)
    kept: set[str] = set()
    changed = 0
    for p, text in texts.items():
        new = transform(text, p, snake_set, kept)
        if new != text:
            changed += 1
            if not DRY:
                (ROOT / p).write_text(new, encoding="utf-8")
    (HERE / "kept-identifiers.txt").write_text("\n".join(sorted(kept)) + "\n", encoding="utf-8")
    (HERE / "renamed-snake-names.txt").write_text("\n".join(sorted(snake_set)) + "\n", encoding="utf-8")
    print(f"{len(moves)} files moved, {changed} files rewritten, {len(kept)} kept command-model names, {len(snake_set)} snake names renamed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
