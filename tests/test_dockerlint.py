"""Tests for dockerlint."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "dockerlint.py"

# Make the script importable for unit tests
sys.path.insert(0, str(ROOT))
import dockerlint  # noqa: E402


# ---------------------------------------------------------------------------
# Unit tests on the parser and rules
# ---------------------------------------------------------------------------

def test_parse_simple():
    text = "FROM ubuntu:22.04\nRUN apt-get update\nCMD [\"echo\", \"hi\"]\n"
    insts = dockerlint.parse_dockerfile(text)
    assert [i.cmd for i in insts] == ["FROM", "RUN", "CMD"]
    assert insts[0].args == "ubuntu:22.04"
    assert insts[0].line == 1


def test_parse_continuation():
    text = "RUN apt-get update \\\n    && apt-get install -y curl \\\n    && rm -rf /var/lib/apt/lists/*\n"
    insts = dockerlint.parse_dockerfile(text)
    assert len(insts) == 1
    assert insts[0].cmd == "RUN"
    assert "apt-get update" in insts[0].args
    assert "rm -rf /var/lib/apt/lists" in insts[0].args


def test_parse_comments_and_blanks():
    text = "# header comment\n\nFROM alpine:3.20\n# inline comment\nCMD [\"sh\"]\n"
    insts = dockerlint.parse_dockerfile(text)
    assert [i.cmd for i in insts] == ["FROM", "CMD"]


def test_rule_no_tag():
    text = "FROM ubuntu\n"
    insts = dockerlint.parse_dockerfile(text)
    issues = dockerlint.rule_no_latest_tag(insts, text)
    assert any("no explicit tag" in i.message for i in issues)


def test_rule_user_missing():
    text = "FROM alpine:3.20\nCMD [\"sh\"]\n"
    insts = dockerlint.parse_dockerfile(text)
    issues = dockerlint.rule_user_instruction(insts, text)
    assert any("No USER instruction" in i.message for i in issues)


def test_rule_user_root():
    text = "FROM alpine:3.20\nUSER root\n"
    insts = dockerlint.parse_dockerfile(text)
    issues = dockerlint.rule_user_instruction(insts, text)
    assert any("explicitly running as root" in i.message for i in issues)


def test_rule_apt_no_clean():
    text = "FROM ubuntu:22.04\nRUN apt-get install -y curl\n"
    insts = dockerlint.parse_dockerfile(text)
    issues = dockerlint.rule_apt_clean(insts, text)
    assert any(i.rule_id == "DL004" for i in issues)


def test_rule_apt_with_clean():
    text = "FROM ubuntu:22.04\nRUN apt-get install -y curl --no-install-recommends && rm -rf /var/lib/apt/lists/*\n"
    insts = dockerlint.parse_dockerfile(text)
    issues = dockerlint.rule_apt_clean(insts, text)
    assert not any(i.rule_id == "DL004" for i in issues)
    assert not any(i.rule_id == "DL005" for i in issues)


def test_rule_curl_pipe_sh_is_error():
    text = 'FROM alpine:3.20\nRUN curl -sSL https://get.example.com | sh\n'
    insts = dockerlint.parse_dockerfile(text)
    issues = dockerlint.rule_curl_pipe_sh(insts, text)
    assert issues and issues[0].severity == dockerlint.Severity.ERROR


def test_rule_env_secret():
    text = 'FROM alpine:3.20\nENV API_KEY=abc123supersecret\n'
    insts = dockerlint.parse_dockerfile(text)
    issues = dockerlint.rule_env_secrets(insts, text)
    assert any(i.severity == dockerlint.Severity.ERROR for i in issues)


def test_rule_maintainer_deprecated():
    text = "FROM alpine:3.20\nMAINTAINER me@example.com\n"
    insts = dockerlint.parse_dockerfile(text)
    issues = dockerlint.rule_maintainer_deprecated(insts, text)
    assert any("deprecated" in i.message for i in issues)


def test_rule_sudo():
    text = "FROM alpine:3.20\nRUN sudo apt-get update\n"
    insts = dockerlint.parse_dockerfile(text)
    issues = dockerlint.rule_no_sudo(insts, text)
    assert issues


def test_rule_consolidate_runs():
    text = "FROM alpine:3.20\nRUN a\nRUN b\nRUN c\nRUN d\n"
    insts = dockerlint.parse_dockerfile(text)
    issues = dockerlint.rule_consolidate_runs(insts, text)
    assert any("consecutive RUN" in i.message for i in issues)


def test_rule_healthcheck_missing_with_expose():
    text = "FROM alpine:3.20\nEXPOSE 8080\n"
    insts = dockerlint.parse_dockerfile(text)
    issues = dockerlint.rule_healthcheck(insts, text)
    assert any("HEALTHCHECK" in i.message for i in issues)


def test_lint_clean_dockerfile():
    text = (
        "FROM alpine:3.20\n"
        "RUN adduser -D appuser && apk add --no-cache curl\n"
        "USER appuser\n"
        "WORKDIR /home/appuser\n"
        "HEALTHCHECK CMD curl -f http://localhost/ || exit 1\n"
        'CMD ["sh"]\n'
    )
    r = dockerlint.lint_file("Dockerfile", text)
    # No errors expected
    assert r.errors == 0, "\n".join(i.message for i in r.issues if i.severity == dockerlint.Severity.ERROR)


# ---------------------------------------------------------------------------
# CLI integration tests
# ---------------------------------------------------------------------------

def _run_cli(*args, cwd=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, cwd=cwd or str(ROOT),
    )


def test_cli_basic():
    with tempfile.TemporaryDirectory() as td:
        df = Path(td) / "Dockerfile"
        df.write_text("FROM ubuntu\n")
        result = _run_cli(str(df))
        assert result.returncode == 0  # only warning, no error
        assert "DL001" in result.stdout


def test_cli_json_format():
    with tempfile.TemporaryDirectory() as td:
        df = Path(td) / "Dockerfile"
        df.write_text("FROM ubuntu\n")
        result = _run_cli(str(df), "--format", "json")
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert "files" in data
        assert data["files"][0]["path"].endswith("Dockerfile")


def test_cli_errors_exit_1():
    with tempfile.TemporaryDirectory() as td:
        df = Path(td) / "Dockerfile"
        df.write_text('FROM alpine:3.20\nENV API_TOKEN=secret\n')
        result = _run_cli(str(df))
        assert result.returncode == 1
        assert "DL012" in result.stdout


def test_cli_no_dockerfile():
    with tempfile.TemporaryDirectory() as td:
        result = _run_cli(td)
        assert result.returncode == 2


def test_cli_list_rules():
    result = _run_cli("--list-rules")
    assert result.returncode == 0
    assert "user-instruction" in result.stdout


def test_cli_unknown_rule():
    with tempfile.TemporaryDirectory() as td:
        df = Path(td) / "Dockerfile"
        df.write_text("FROM alpine:3.20\n")
        result = _run_cli(str(df), "--rules", "not-a-real-rule")
        assert result.returncode == 2


def test_cli_severity_filter():
    with tempfile.TemporaryDirectory() as td:
        df = Path(td) / "Dockerfile"
        df.write_text("FROM alpine:3.20\nMAINTAINER me@example.com\n")
        result = _run_cli(str(df), "--severity", "error")
        # MAINTAINER is a warning, so filtered out
        assert "DL014" not in result.stdout


def test_cli_help():
    result = _run_cli("--help")
    assert result.returncode == 0
    assert "Lint Dockerfiles" in result.stdout
