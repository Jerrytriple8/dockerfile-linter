#!/usr/bin/env python3
"""
dockerlint - A Dockerfile linter and best-practices analyzer.

Zero dependencies, fast, and CI/CD friendly.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path
from typing import Callable


class Severity(str, Enum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"

    @property
    def weight(self) -> int:
        return {"error": 3, "warning": 2, "info": 1}[self.value]


# ANSI colors
class C:
    RED = "\033[31m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    CYAN = "\033[36m"
    GRAY = "\033[90m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"

    @classmethod
    def disable(cls):
        for attr in dir(cls):
            if not attr.startswith("_") and attr != "disable":
                setattr(cls, attr, "")


@dataclass
class LintIssue:
    rule_id: str
    severity: Severity
    message: str
    line: int
    snippet: str
    fix: str | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["severity"] = self.severity.value
        return d


@dataclass
class LintResult:
    path: str
    issues: list[LintIssue] = field(default_factory=list)
    parsed_instructions: int = 0
    estimated_layers: int = 0

    @property
    def errors(self) -> int:
        return sum(1 for i in self.issues if i.severity == Severity.ERROR)

    @property
    def warnings(self) -> int:
        return sum(1 for i in self.issues if i.severity == Severity.WARNING)

    @property
    def infos(self) -> int:
        return sum(1 for i in self.issues if i.severity == Severity.INFO)

    @property
    def passed(self) -> bool:
        return self.errors == 0


# ----------------------------------------------------------------------------
# Dockerfile parser
# ----------------------------------------------------------------------------

class Instruction:
    """A single Dockerfile instruction."""

    def __init__(self, cmd: str, args: str, line: int, raw: str, continuation: str = ""):
        self.cmd = cmd.upper()
        self.args = args
        self.line = line
        self.raw = raw
        self.continuation = continuation  # extra content from line-continuations

    def __repr__(self) -> str:
        return f"<{self.cmd} {self.args!r} @L{self.line}>"


def parse_dockerfile(text: str) -> list[Instruction]:
    """Parse Dockerfile text into instructions, honoring line-continuations and comments."""
    instructions: list[Instruction] = []
    # Strip BOM
    text = text.lstrip("\ufeff")
    # Normalize line endings
    lines = text.splitlines()

    i = 0
    n = len(lines)
    while i < n:
        raw_line = lines[i]
        # Strip comments (preserve line number)
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            i += 1
            continue
        # Handle line continuation: keep consuming while the line ends with '\'
        full_parts: list[str] = [line]
        chained = line
        while chained.rstrip().endswith("\\") and i + 1 < n:
            # Strip trailing backslash and consume next line
            chained = chained.rstrip()[:-1]
            i += 1
            nxt = lines[i].split("#", 1)[0].rstrip()
            full_parts.append(nxt)
            chained = chained + " " + nxt.lstrip()
        i += 1
        joined = " ".join(p for p in full_parts if p.strip()).strip()
        if not joined:
            continue
        # Split command and args
        parts = joined.split(None, 1)
        cmd = parts[0]
        args = parts[1] if len(parts) > 1 else ""
        instructions.append(Instruction(cmd, args, i, raw_line, " ".join(full_parts[1:])))
    return instructions


# ----------------------------------------------------------------------------
# Built-in rules
# ----------------------------------------------------------------------------

RuleFn = Callable[[list[Instruction], str], list[LintIssue]]


def _line_of(instructions: list[Instruction], cmd: str) -> int:
    for inst in instructions:
        if inst.cmd == cmd:
            return inst.line
    return 0


def _has(instructions: list[Instruction], cmd: str) -> bool:
    return any(i.cmd == cmd for i in instructions)


def rule_no_latest_tag(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """Base image should be pinned to a specific tag (no ':latest' or implicit tag)."""
    issues = []
    for inst in instructions:
        if inst.cmd == "FROM":
            args = inst.args.strip()
            # FROM image:latest or FROM image (no tag) -> both bad
            if ":" not in args.split("@")[0]:
                issues.append(LintIssue(
                    "DL001", Severity.WARNING,
                    f"Base image '{args}' has no explicit tag — pin a version for reproducible builds",
                    inst.line, inst.raw,
                    fix=f"Use '{args}:<version>' (e.g. '{args}:1.24' or '{args}:latest')",
                ))
            elif args.endswith(":latest"):
                issues.append(LintIssue(
                    "DL001", Severity.INFO,
                    "Base image uses ':latest' tag — consider pinning a specific version for reproducibility",
                    inst.line, inst.raw,
                    fix=f"Replace ':latest' with a specific version tag",
                ))
    return issues


def rule_user_instruction(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """Ensure a non-root USER is set; warn if missing or explicitly root."""
    if not _has(instructions, "USER"):
        # Find last FROM line to report near it
        ln = _line_of(instructions, "FROM")
        return [LintIssue(
            "DL002", Severity.WARNING,
            "No USER instruction found — container will run as root by default",
            ln or 1, "",
            fix="Add `USER <user>:<group>` (e.g. `USER appuser`) near the end of the Dockerfile",
        )]
    user_inst = next(i for i in instructions if i.cmd == "USER")
    # Check for root user
    user = user_inst.args.strip().split(":")[0]
    if user in ("root", "0"):
        return [LintIssue(
            "DL003", Severity.WARNING,
            f"USER is set to '{user}' — explicitly running as root",
            user_inst.line, user_inst.raw,
            fix="Create a non-root user with `RUN adduser ...` and switch with `USER <user>`",
        )]
    return []


def rule_apt_clean(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """apt-get installs should clean the cache and use --no-install-recommends."""
    issues = []
    for inst in instructions:
        if inst.cmd != "RUN":
            continue
        text = inst.args
        if "apt-get install" not in text and "apt install" not in text:
            continue
        # Detect missing cleanup
        has_clean = "rm -rf /var/lib/apt/lists" in text or "apt-get clean" in text
        has_norec = "--no-install-recommends" in text
        has_y_clean = "rm -rf /var/lib/apt/lists" in text
        if not has_clean:
            issues.append(LintIssue(
                "DL004", Severity.WARNING,
                "apt-get install without cleaning apt cache — bloats image size",
                inst.line, inst.raw,
                fix="Add `&& rm -rf /var/lib/apt/lists/*` (or `apt-get clean`) after installs",
            ))
        if not has_norec:
            issues.append(LintIssue(
                "DL005", Severity.INFO,
                "apt-get install without --no-install-recommends — pulls unnecessary packages",
                inst.line, inst.raw,
                fix="Add `--no-install-recommends` to apt-get install",
            ))
        _ = has_y_clean
    return issues


def rule_add_vs_copy(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """Prefer COPY over ADD for local files (ADD has remote/extract semantics)."""
    issues = []
    for inst in instructions:
        if inst.cmd != "ADD":
            continue
        # ADD with local file/folder that isn't an archive or URL — should be COPY
        args = inst.args
        # Split tokens respecting quotes? For lint we just check basic cases.
        # If first arg ends with .tar.* or starts with http, ADD is OK
        first = args.split()[0] if args else ""
        if not (first.startswith("http://") or first.startswith("https://")
                or first.endswith(".tar") or first.endswith(".tar.gz")
                or first.endswith(".tgz") or first.endswith(".tar.bz2")
                or first.endswith(".tar.xz")):
            issues.append(LintIssue(
                "DL006", Severity.INFO,
                "Use COPY instead of ADD for local files and folders — ADD has implicit remote/extract behavior",
                inst.line, inst.raw,
                fix="Replace `ADD` with `COPY` unless you specifically need URL fetch or auto-extract",
            ))
    return issues


def rule_consolidate_runs(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """Warn when many consecutive RUN commands could be combined."""
    issues = []
    consecutive = 0
    for inst in instructions:
        if inst.cmd == "RUN":
            consecutive += 1
            if consecutive > 3:
                issues.append(LintIssue(
                    "DL007", Severity.INFO,
                    f"{consecutive} consecutive RUN commands — consider combining to reduce layers",
                    inst.line, inst.raw,
                    fix="Chain related commands with `&&` in a single RUN to share the layer",
                ))
                break  # one warning is enough
        else:
            consecutive = 0
    return issues


def rule_healthcheck(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """EXPOSE without HEALTHCHECK — orchestrators can't detect unhealthy containers."""
    has_expose = _has(instructions, "EXPOSE")
    has_health = _has(instructions, "HEALTHCHECK")
    if has_expose and not has_health:
        ln = _line_of(instructions, "EXPOSE")
        return [LintIssue(
            "DL008", Severity.INFO,
            "Container exposes ports but has no HEALTHCHECK — orchestrators can't detect unhealthy containers",
            ln or 1, "",
            fix="Add `HEALTHCHECK CMD <command>` (e.g. `HEALTHCHECK CMD curl -f http://localhost/ || exit 1`)",
        )]
    return []


def rule_workdir_absolute(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """WORKDIR should be an absolute path, not a relative one."""
    issues = []
    for inst in instructions:
        if inst.cmd != "WORKDIR":
            continue
        path = inst.args.strip()
        if not path.startswith("/"):
            issues.append(LintIssue(
                "DL009", Severity.WARNING,
                f"WORKDIR '{path}' is relative — Docker creates it implicitly, which can be confusing",
                inst.line, inst.raw,
                fix=f"Use absolute path like `WORKDIR /{path}`",
            ))
    return issues


def rule_expose_specific_port(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """EXPOSE should use a standard protocol (tcp/udp)."""
    issues = []
    for inst in instructions:
        if inst.cmd != "EXPOSE":
            continue
        ports = inst.args.split()
        for p in ports:
            if "/" in p and p.split("/")[1] not in ("tcp", "udp"):
                issues.append(LintIssue(
                    "DL010", Severity.INFO,
                    f"EXPOSE protocol '{p}' is non-standard — use 'tcp' or 'udp'",
                    inst.line, inst.raw,
                ))
    return issues


def rule_no_sudo(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """Avoid sudo in RUN — Dockerfile RUN already runs as root."""
    issues = []
    for inst in instructions:
        if inst.cmd != "RUN":
            continue
        if re.search(r"\bsudo\b", inst.args):
            issues.append(LintIssue(
                "DL011", Severity.WARNING,
                "RUN command uses 'sudo' — Dockerfile RUN executes as root, so sudo is unnecessary and increases image size",
                inst.line, inst.raw,
                fix="Drop `sudo` — the RUN already runs as root in build context",
            ))
    return issues


def rule_env_secrets(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """Detect likely secrets in ENV/ARG instructions."""
    issues = []
    secret_patterns = [
        (r"(?i)(password|passwd|secret|token|api[_-]?key)\s*=", "secret-like name in ENV/ARG"),
    ]
    for inst in instructions:
        if inst.cmd not in ("ENV", "ARG"):
            continue
        for pattern, desc in secret_patterns:
            if re.search(pattern, inst.args):
                issues.append(LintIssue(
                    "DL012", Severity.ERROR,
                    f"Possible secret detected in {inst.cmd}: {desc} — use build secrets or runtime env, not baked-in ENV",
                    inst.line, inst.raw,
                    fix="Use BuildKit `--mount=type=secret` or runtime `docker run -e` / Docker secrets",
                ))
    return issues


def rule_curl_pipe_sh(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """Detect curl ... | sh / bash — supply chain risk."""
    issues = []
    for inst in instructions:
        if inst.cmd != "RUN":
            continue
        args = inst.args
        if re.search(r"\bcurl\b.*\|\s*(sh|bash)\b", args) or re.search(r"\bwget\b.*\|\s*(sh|bash)\b", args):
            issues.append(LintIssue(
                "DL013", Severity.ERROR,
                "Piping curl/wget output into a shell — never run unverified remote scripts",
                inst.line, inst.raw,
                fix="Download the script, verify its checksum/signature, then run it",
            ))
    return issues


def rule_maintainer_deprecated(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """MAINTAINER is deprecated; use a LABEL instead."""
    issues = []
    for inst in instructions:
        if inst.cmd == "MAINTAINER":
            issues.append(LintIssue(
                "DL014", Severity.WARNING,
                "MAINTAINER is deprecated — use a LABEL instead",
                inst.line, inst.raw,
                fix="Replace with `LABEL maintainer=\"name <email>\"`",
            ))
    return issues


def rule_copy_chown(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """Suggest --chown when COPY/ADD is followed by USER change."""
    issues = []
    seen_copy = False
    for inst in instructions:
        if inst.cmd in ("COPY", "ADD"):
            if not re.search(r"--chown=", inst.args):
                seen_copy = True
        elif inst.cmd == "USER" and seen_copy:
            issues.append(LintIssue(
                "DL015", Severity.INFO,
                "COPY/ADD followed by USER change — files may end up with wrong ownership",
                inst.line, inst.raw,
                fix="Add `--chown=<user>:<group>` to the COPY/ADD that produces files for the new USER",
            ))
            seen_copy = False
    return issues


def rule_layer_count(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """Image has many layers — consider consolidating to reduce size."""
    layer_count = sum(1 for i in instructions if i.cmd in ("RUN", "COPY", "ADD"))
    if layer_count > 20:
        # Report near the first RUN
        ln = next((i.line for i in instructions if i.cmd in ("RUN", "COPY", "ADD")), 1)
        return [LintIssue(
            "DL016", Severity.INFO,
            f"~{layer_count} image layers — high layer count increases image size and pull time",
            ln, "",
            fix="Combine related RUN/COPY/ADD with multi-stage builds and `&&` chains",
        )]
    return []


def rule_json_vs_space(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """JSON form of CMD/ENTRYPOINT/HEALTHCHECK is preferred (no shell wrapping)."""
    issues = []
    for inst in instructions:
        if inst.cmd not in ("CMD", "ENTRYPOINT", "HEALTHCHECK", "SHELL", "RUN"):
            continue
        args = inst.args.strip()
        if not args:
            continue
        if args.startswith("["):
            continue
        # RUN with shell is fine
        if inst.cmd == "RUN":
            continue
        if inst.cmd in ("CMD", "ENTRYPOINT") and "exec" not in args.split()[0:1]:
            # Shell form is the default when not using exec/JSON. Suggest JSON for clarity.
            issues.append(LintIssue(
                "DL017", Severity.INFO,
                f"{inst.cmd} uses shell form — exec/JSON form is recommended so signals reach the process",
                inst.line, inst.raw,
                fix=f"Use JSON form: {inst.cmd} [\"executable\", \"arg1\", \"arg2\"]",
            ))
    return issues


def rule_no_apt_update_alone(instructions: list[Instruction], raw: str) -> list[LintIssue]:
    """RUN apt-get update in its own layer is wasteful — combine with install in same RUN."""
    issues = []
    for inst in instructions:
        if inst.cmd != "RUN":
            continue
        if "apt-get update" in inst.args and "apt-get install" not in inst.args:
            issues.append(LintIssue(
                "DL018", Severity.INFO,
                "apt-get update in a separate RUN — the package index may go stale in a later layer; combine with install",
                inst.line, inst.raw,
                fix="Run `apt-get update && apt-get install -y ... && rm -rf /var/lib/apt/lists/*` in a single RUN",
            ))
    return issues


# Default rule registry
RULES: list[tuple[str, RuleFn]] = [
    ("no-latest-tag", rule_no_latest_tag),
    ("user-instruction", rule_user_instruction),
    ("apt-clean", rule_apt_clean),
    ("add-vs-copy", rule_add_vs_copy),
    ("consolidate-runs", rule_consolidate_runs),
    ("healthcheck", rule_healthcheck),
    ("workdir-absolute", rule_workdir_absolute),
    ("expose-port", rule_expose_specific_port),
    ("no-sudo", rule_no_sudo),
    ("env-secrets", rule_env_secrets),
    ("curl-pipe-sh", rule_curl_pipe_sh),
    ("maintainer-deprecated", rule_maintainer_deprecated),
    ("copy-chown", rule_copy_chown),
    ("layer-count", rule_layer_count),
    ("json-vs-space", rule_json_vs_space),
    ("apt-update-alone", rule_no_apt_update_alone),
]


# ----------------------------------------------------------------------------
# Linter core
# ----------------------------------------------------------------------------

def lint_file(path: str, text: str, enabled_rules: list[str] | None = None) -> LintResult:
    result = LintResult(path=path)
    try:
        instructions = parse_dockerfile(text)
    except Exception as e:
        result.issues.append(LintIssue("DL000", Severity.ERROR, f"Failed to parse Dockerfile: {e}", 1, ""))
        return result

    result.parsed_instructions = len(instructions)
    result.estimated_layers = sum(1 for i in instructions if i.cmd in ("RUN", "COPY", "ADD"))

    for name, fn in RULES:
        if enabled_rules and name not in enabled_rules:
            continue
        try:
            for issue in fn(instructions, text):
                result.issues.append(issue)
        except Exception as e:  # don't let one bad rule kill the lint
            result.issues.append(LintIssue(
                "DL999", Severity.WARNING, f"Rule {name} crashed: {e}", 0, "",
            ))
    return result


# ----------------------------------------------------------------------------
# Output formatters
# ----------------------------------------------------------------------------

SEVERITY_COLOR = {
    Severity.ERROR: C.RED,
    Severity.WARNING: C.YELLOW,
    Severity.INFO: C.BLUE,
}
SEVERITY_GLYPH = {
    Severity.ERROR: "✖",
    Severity.WARNING: "⚠",
    Severity.INFO: "ℹ",
}


def format_text(results: list[LintResult], show_fix: bool = True) -> str:
    out: list[str] = []
    total_issues = sum(len(r.issues) for r in results)
    out.append(f"{C.BOLD}dockerlint{C.RESET} — scanning {len(results)} Dockerfile(s)\n")
    for r in results:
        out.append(f"{C.BOLD}{C.CYAN}▶ {r.path}{C.RESET}  {C.DIM}({r.parsed_instructions} instructions, ~{r.estimated_layers} layers){C.RESET}")
        if not r.issues:
            out.append(f"  {C.GRAY}no issues found{C.RESET}")
            out.append("")
            continue
        # sort by line, then severity
        sorted_issues = sorted(r.issues, key=lambda i: (i.line, -i.severity.weight))
        for issue in sorted_issues:
            color = SEVERITY_COLOR[issue.severity]
            glyph = SEVERITY_GLYPH[issue.severity]
            sev = issue.severity.value.upper()
            loc = f":{issue.line}" if issue.line else ""
            out.append(f"  {color}{glyph} {sev:<7}{C.RESET} {C.GRAY}{issue.rule_id}{loc}{C.RESET}  {issue.message}")
            if issue.snippet.strip():
                out.append(f"      {C.DIM}│ {issue.snippet.strip()}{C.RESET}")
            if show_fix and issue.fix:
                out.append(f"      {C.DIM}↳ fix: {issue.fix}{C.RESET}")
        out.append("")
    # Summary
    errs = sum(r.errors for r in results)
    warns = sum(r.warnings for r in results)
    infos = sum(r.infos for r in results)
    summary = f"{C.BOLD}summary{C.RESET}  "
    summary += f"{C.RED}{errs} error(s){C.RESET}, "
    summary += f"{C.YELLOW}{warns} warning(s){C.RESET}, "
    summary += f"{C.BLUE}{infos} info{C.RESET}  "
    summary += f"{C.DIM}— {total_issues} issue(s) total across {len(results)} file(s){C.RESET}"
    out.append(summary)
    return "\n".join(out)


def format_json(results: list[LintResult]) -> str:
    payload = {
        "files": [
            {
                "path": r.path,
                "instructions": r.parsed_instructions,
                "estimated_layers": r.estimated_layers,
                "errors": r.errors,
                "warnings": r.warnings,
                "infos": r.infos,
                "passed": r.passed,
                "issues": [i.to_dict() for i in r.issues],
            }
            for r in results
        ],
        "totals": {
            "files": len(results),
            "errors": sum(r.errors for r in results),
            "warnings": sum(r.warnings for r in results),
            "infos": sum(r.infos for r in results),
        },
    }
    return json.dumps(payload, indent=2)


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------

def discover_dockerfiles(paths: list[str]) -> list[str]:
    """Given a list of paths (files or dirs), return Dockerfile paths to lint."""
    out: list[str] = []
    candidates = ("Dockerfile", "Dockerfile.*", "Containerfile", "Containerfile.*", "*.dockerfile")
    for p in paths:
        path = Path(p)
        if not path.exists():
            print(f"{C.YELLOW}warning:{C.RESET} path not found: {p}", file=sys.stderr)
            continue
        if path.is_file():
            out.append(str(path))
        else:
            for cand in candidates:
                for f in path.glob(cand):
                    if f.is_file():
                        out.append(str(f))
            # Also recurse one level for .dockerfile suffix
            for f in path.rglob("*.dockerfile"):
                if f.is_file():
                    out.append(str(f))
    # dedup, preserve order
    seen = set()
    unique = []
    for x in out:
        if x not in seen:
            seen.add(x)
            unique.append(x)
    return unique


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dockerlint",
        description="Lint Dockerfiles for best practices, security, and efficiency.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  dockerlint Dockerfile
  dockerlint .
  dockerlint --format json Dockerfile
  dockerlint --no-color --severity warning Dockerfile
  dockerlint --rules no-latest-tag,user-instruction Dockerfile""",
    )
    parser.add_argument("paths", nargs="*", help="Dockerfile(s) or directories to lint")
    parser.add_argument("--format", choices=("text", "json"), default="text", help="Output format")
    parser.add_argument("--no-color", action="store_true", help="Disable colored output")
    parser.add_argument("--no-fix", action="store_true", help="Don't show fix suggestions")
    parser.add_argument(
        "--severity",
        choices=("error", "warning", "info"),
        default="info",
        help="Minimum severity to report",
    )
    parser.add_argument(
        "--rules",
        help="Comma-separated list of rule names to enable (default: all)",
    )
    parser.add_argument("--list-rules", action="store_true", help="List all available rules and exit")
    parser.add_argument("--version", action="version", version="dockerlint 1.0.0")

    args = parser.parse_args(argv)

    if args.no_color or args.format == "json" or not sys.stdout.isatty():
        C.disable()

    if args.list_rules:
        print(f"{C.BOLD}Available rules:{C.RESET}")
        for name, fn in RULES:
            doc = (fn.__doc__ or "").strip()
            first_line = doc.splitlines()[0] if doc else "(no description)"
            print(f"  {C.CYAN}{name:<22}{C.RESET} {first_line}")
        return 0

    if not args.paths:
        parser.error("the following argument is required: paths (or use --list-rules)")

    enabled_rules: list[str] | None = None
    if args.rules:
        enabled_rules = [r.strip() for r in args.rules.split(",") if r.strip()]
        bad = [r for r in enabled_rules if r not in {n for n, _ in RULES}]
        if bad:
            print(f"{C.RED}error:{C.RESET} unknown rule(s): {', '.join(bad)}", file=sys.stderr)
            print(f"Run with --list-rules to see available rules.", file=sys.stderr)
            return 2

    files = discover_dockerfiles(args.paths)
    if not files:
        print(f"{C.YELLOW}dockerlint:{C.RESET} no Dockerfile found in given paths", file=sys.stderr)
        return 2

    severity_rank = {"error": 3, "warning": 2, "info": 1}
    min_rank = severity_rank[args.severity]

    results: list[LintResult] = []
    for f in files:
        try:
            text = Path(f).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = Path(f).read_text(encoding="latin-1")
        result = lint_file(f, text, enabled_rules)
        # filter by severity
        result.issues = [i for i in result.issues if severity_rank[i.severity.value] >= min_rank]
        results.append(result)

    if args.format == "json":
        print(format_json(results))
    else:
        print(format_text(results, show_fix=not args.no_fix))

    # exit code: 1 if any errors, else 0
    has_errors = any(r.errors > 0 for r in results)
    return 1 if has_errors else 0


if __name__ == "__main__":
    sys.exit(main())
