#!/usr/bin/env python3
"""Lint gate: ShellCheck over the tracked shell scripts, ESLint over the JavaScript, ruff over the Python.

Shell scripts are the tracked *.sh files plus extensionless files whose first line is
a sh or bash shebang; Python is *.py plus those with a python one. JavaScript is the tracked *.js and *.mjs files, except ui/vendor/
(verbatim upstream releases) and anything under a node_modules/. ShellCheck runs at its
default severity; ESLint is the one `npm ci` pins in node_modules/, never one on PATH
(Debian's cannot parse `??` or `?.`), with eslint.config.mjs. Ruff is the one in .venv/,
at the version ruff.toml requires. There is no baseline: every finding fails the gate,
an ESLint warning included.

Exit 0 when no tool finds anything, 1 when any does, 2 when there is no
verdict to give: a tool is missing, crashes or hangs, or git cannot list the files.
Each tool and git run with a time limit, so a hung tool cannot stall preflight.
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ESLINT = ROOT / "node_modules/.bin/eslint"
RUFF = ROOT / ".venv/bin/ruff"
GIT_TIMEOUT_S = 60     # `git ls-files` takes well under a second
LINT_TIMEOUT_S = 300   # each linter; they take a few seconds


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run a tool in the repo root and capture its output.

    RuntimeError, naming the tool, if it cannot be started or hangs.
    """
    tool = Path(argv[0]).name
    try:
        return subprocess.run(argv, cwd=ROOT, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{tool} timed out after {timeout:g} s") from None
    except OSError as e:   # not installed, or not executable
        raise RuntimeError(f"{tool} could not be run: {e}") from None


def shebang_program(first: bytes) -> bytes:
    """The program a file's first line runs it with, without its directory; b"" for none.

    It is the program the line names, after env with its options and NAME=VALUE
    assignments: b"bash" for `#! /bin/bash -e`, `#!/usr/bin/env -S bash -e` and
    `#!/usr/bin/env -S -u X LANG=C bash`.
    """
    if not first.startswith(b"#!"):
        return b""
    words = first[2:].split()
    if words and words[0].rsplit(b"/", 1)[-1] == b"env":
        rest, words = words[1:], []
        while rest:
            w = rest.pop(0)
            if w in (b"-u", b"--unset", b"-C", b"--chdir"):   # their value is the next word
                rest = rest[1:]
            elif not (w.startswith(b"-") or b"=" in w):
                words = [w, *rest]
                break
    return words[0].rsplit(b"/", 1)[-1] if words else b""


def is_shell_shebang(first: bytes) -> bool:
    """Whether a file's first line runs it with sh or bash."""
    return shebang_program(first) in (b"sh", b"bash")


def is_python_shebang(first: bytes) -> bool:
    """Whether a file's first line runs it with python, python3 or python3.<minor>."""
    return re.fullmatch(rb"python(3(\.\d+)?)?", shebang_program(first)) is not None


def lint_files() -> tuple[list[str], list[str], list[str]]:
    """The tracked shell scripts, JavaScript files and Python files, each list sorted.

    A tracked file missing from the working tree (deleted, deletion not yet staged)
    is skipped: there is nothing left to check.
    """
    r = _run(["git", "ls-files", "-z"], GIT_TIMEOUT_S)
    if r.returncode != 0:
        raise RuntimeError(f"git ls-files failed (rc={r.returncode}): {r.stderr.strip()[:300]}")
    shell: list[str] = []
    js: list[str] = []
    py: list[str] = []
    for f in r.stdout.split("\0"):
        p = ROOT / f
        if not p.is_file():   # also drops the empty name after the last NUL: ROOT / "" is ROOT
            continue
        if f.endswith((".js", ".mjs")):
            if not f.startswith("ui/vendor/") and "node_modules" not in f.split("/"):
                js.append(f)
        elif f.endswith(".sh"):
            shell.append(f)
        elif f.endswith(".py"):
            py.append(f)
        elif "." not in p.name:
            with p.open("rb") as fh:
                first = fh.readline()
            if is_shell_shebang(first):
                shell.append(f)
            elif is_python_shebang(first):
                py.append(f)
    return sorted(shell), sorted(js), sorted(py)


def _findings(argv: list[str]) -> str:
    """What a linter reports: "" when it exits 0, its output when it exits 1 with some.

    RuntimeError, naming the tool, for any other exit (a crash or a usage error), or an
    exit 1 that shows nothing.
    """
    r = _run(argv, LINT_TIMEOUT_S)
    if r.returncode == 0:
        return ""
    if r.returncode == 1 and r.stdout.strip():
        return r.stdout
    detail = (r.stderr or r.stdout).strip()[:300]
    raise RuntimeError(f"{Path(argv[0]).name} failed (rc={r.returncode}): {detail or 'no output'}")


def shellcheck_report(files: list[str]) -> str:
    """ShellCheck's findings in `files`, one gcc-style line each; "" when it has none."""
    return _findings(["shellcheck", "-f", "gcc", *files]) if files else ""


def eslint_report(files: list[str]) -> str:
    """ESLint's findings in `files`; "" when it has none.

    A warning is a finding too: --max-warnings 0 makes ESLint exit 1 on one, where it
    would otherwise print it and exit 0.
    """
    return _findings([str(ESLINT), "--max-warnings", "0", *files]) if files else ""


def ruff_report(files: list[str]) -> str:
    """Ruff's findings in `files`, one line each; "" when it has none."""
    return _findings([str(RUFF), "check", "--no-cache", "--output-format", "concise",
                      *files]) if files else ""


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(
        description="ShellCheck + ESLint + ruff gate over the tracked shell, JavaScript and Python"
    ).parse_args(argv)
    if shutil.which("shellcheck") is None:
        print("lint: shellcheck is not installed (sudo apt install shellcheck; "
              "see MAINTAINING.md)", file=sys.stderr)
        return 2
    if shutil.which(str(ESLINT)) is None:
        print("lint: eslint is not installed in node_modules/ (run `npm ci` in the repo root; "
              "see MAINTAINING.md)", file=sys.stderr)
        return 2
    if shutil.which(str(RUFF)) is None:
        print("lint: ruff is not installed in .venv/ (run `.venv/bin/pip install -r "
              "requirements-dev.txt`; see MAINTAINING.md)", file=sys.stderr)
        return 2
    try:
        shell, js, py = lint_files()
        reports = {"shellcheck": shellcheck_report(shell), "eslint": eslint_report(js),
                   "ruff": ruff_report(py)}
    except RuntimeError as e:
        print(f"lint: {e}", file=sys.stderr)
        return 2
    failed = [tool for tool, report in reports.items() if report]
    if failed:
        for tool in failed:
            print(f"lint: {tool} reports:\n{reports[tool].rstrip()}", file=sys.stderr)
        print(f"LINT FAILED: findings from {' and '.join(failed)} (above); fix each one, "
              f"the lint gate has no baseline", file=sys.stderr)
        return 1
    print(f"LINT OK ({_count(len(shell), 'shell script')}, {_count(len(js), 'JavaScript file')}, "
          f"{_count(len(py), 'Python file')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
