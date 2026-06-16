# dockerlint

> A fast, zero-dependency Dockerfile linter and best-practices analyzer.

`dockerlint` scans your `Dockerfile` for security issues, performance pitfalls, and style problems. It runs as a single Python file with **no third-party dependencies** and is friendly to CI pipelines.

```
$ dockerlint ./Dockerfile
dockerlint — scanning 1 Dockerfile(s)

▶ ./Dockerfile  (12 instructions, ~5 layers)
  ⚠ WARNING DL001:1   Base image 'ubuntu' has no explicit tag — pin a version for reproducible builds
      │ FROM ubuntu
      ↳ fix: Use 'ubuntu:<version>' (e.g. 'ubuntu:1.24' or 'ubuntu:latest')
  ⚠ WARNING DL002:1   No USER instruction found — container will run as root by default
      ↳ fix: Add `USER <user>:<group>` (e.g. `USER appuser`) near the end of the Dockerfile
  ✖ ERROR   DL012:7   Possible secret detected in ENV: secret-like name in ENV/ARG — use build secrets or runtime env
      │ ENV API_KEY=super-...2345
      ↳ fix: Use BuildKit `--mount=type=secret` or runtime `docker run -e` / Docker secrets
  ✖ ERROR   DL013:8   Piping curl/wget output into a shell — never run unverified remote scripts
      │ RUN curl https://get.example.com | sh
      ↳ fix: Download the script, verify its checksum/signature, then run it

summary  2 error(s), 5 warning(s), 5 info  — 12 issue(s) total across 1 file(s)
```

## Features

- **16 built-in rules** covering security, performance, size, and best practices
- **Three severity levels** — `error`, `warning`, `info` — with proper exit codes for CI
- **Two output formats** — human-readable colored text and machine-readable JSON
- **Single file, zero dependencies** — pure Python stdlib
- **Fast** — sub-second on typical Dockerfiles
- **Friendly fixes** — every issue suggests a concrete remediation
- **Plugin-style architecture** — rules are simple Python functions, easy to add your own

## Installation

```bash
# Option 1: copy the single file
curl -O https://raw.githubusercontent.com/Jerrytriple8/dockerfile-linter/main/dockerlint.py
chmod +x dockerlint.py
./dockerlint.py --help

# Option 2: pip (when packaged)
pip install dockerfile-linter
dockerlint --help
```

Requires **Python 3.10+** and nothing else.

## Usage

### Basic

```bash
# Lint a single Dockerfile
dockerlint Dockerfile

# Lint every Dockerfile in a directory
dockerlint .

# Lint multiple paths
dockerlint app/ worker/ migrations/Dockerfile
```

### Output formats

```bash
# Human-readable (default) — colored when stdout is a TTY
dockerlint Dockerfile

# JSON — for CI / dashboards
dockerlint Dockerfile --format json > report.json
```

### CI integration

```bash
# In a CI job — exits 1 on any error
dockerlint ./Dockerfile || exit 1

# Or use a pre-commit hook (see .pre-commit-hooks.yaml)
```

### Filtering

```bash
# Show only errors and warnings (suppress info)
dockerlint Dockerfile --severity warning

# Run a specific subset of rules
dockerlint Dockerfile --rules no-latest-tag,user-instruction,env-secrets

# Disable colored output (e.g. in CI logs)
dockerlint Dockerfile --no-color

# Hide fix suggestions (just the issues)
dockerlint Dockerfile --no-fix
```

### Discover what rules exist

```bash
dockerlint --list-rules
```

```
Available rules:
  no-latest-tag            Base image pinning (FROM tag)
  user-instruction         Container user (USER / root)
  apt-clean                apt-get cleanup and --no-install-recommends
  add-vs-copy              Prefer COPY over ADD for local files
  consolidate-runs         Combine multiple RUN commands
  healthcheck              HEALTHCHECK instruction presence
  workdir-absolute         Use absolute WORKDIR
  expose-port              EXPOSE protocol sanity
  no-sudo                  Avoid sudo in RUN
  env-secrets              Detect likely secrets in ENV/ARG
  curl-pipe-sh             curl|sh supply-chain risk
  maintainer-deprecated    MAINTAINER is deprecated
  copy-chown               COPY/ADD with --chown before USER
  layer-count              Excessive image layers
  json-vs-space            JSON/exec form for CMD/ENTRYPOINT
  apt-update-alone         apt-get update in its own layer
```

## Rules

| ID    | Severity | What it checks |
|-------|----------|----------------|
| DL001 | warning  | Base image is unpinned (`:latest` or no tag) |
| DL002 | warning  | No `USER` instruction — runs as root |
| DL003 | warning  | `USER root` — explicitly running as root |
| DL004 | warning  | `apt-get install` without cleaning the cache |
| DL005 | info     | `apt-get install` without `--no-install-recommends` |
| DL006 | info     | `ADD` used for local files (should be `COPY`) |
| DL007 | info     | Many consecutive `RUN` instructions — combine to reduce layers |
| DL008 | info     | `EXPOSE` without `HEALTHCHECK` |
| DL009 | warning  | `WORKDIR` is relative |
| DL010 | info     | `EXPOSE` uses a non-standard protocol |
| DL011 | warning  | `RUN` uses `sudo` (unnecessary in Dockerfiles) |
| DL012 | **error** | Secret-looking `ENV`/`ARG` (password, token, api_key, …) |
| DL013 | **error** | `curl … | sh` or `wget … | sh` — supply-chain risk |
| DL014 | warning  | `MAINTAINER` is deprecated — use `LABEL` instead |
| DL015 | info     | `COPY`/`ADD` followed by `USER` change — files may have wrong owner |
| DL016 | info     | Layer count > 20 — consider consolidating |
| DL017 | info     | `CMD`/`ENTRYPOINT` uses shell form — JSON/exec form is preferred |
| DL018 | info     | `apt-get update` in a separate `RUN` from `apt-get install` |
| DL000 | error    | Dockerfile failed to parse |
| DL999 | warning  | Internal rule crash (please file a bug) |

## Exit codes

| Code | Meaning |
|------|---------|
| `0`  | Linted OK (no errors) — warnings/info are fine |
| `1`  | One or more **errors** found |
| `2`  | Bad usage (unknown flag, no paths given, no Dockerfile found) |

## Adding your own rules

A rule is just a Python function matching the signature:

```python
def rule_my_rule(instructions: list[Instruction], raw_text: str) -> list[LintIssue]:
    """Short description used in --list-rules output."""
    issues = []
    for inst in instructions:
        if inst.cmd == "RUN" and "wget" in inst.args:
            issues.append(LintIssue(
                rule_id="DL100",
                severity=Severity.WARNING,
                message="Consider using curl instead of wget for consistency",
                line=inst.line,
                snippet=inst.raw,
                fix="Replace `wget` with `curl -fsSL` (or vice-versa)",
            ))
    return issues
```

Register it in the `RULES` list near the top of the file, then send a PR. There are no other moving parts.

## Example Dockerfiles

### ✖ Bad

```dockerfile
FROM ubuntu
RUN apt-get update
RUN apt-get install -y curl
ADD ./app /app
RUN sudo chmod +x /app/run
ENV API_KEY=super-secret
RUN curl https://get.example.com | sh
EXPOSE 8080
CMD python app.py
```

`dockerlint` reports **2 errors, 5 warnings, 5 info** on this file.

### ✓ Good

```dockerfile
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --chown=app:app requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=app:app . .

RUN useradd -m -u 1000 app
USER app

EXPOSE 8080
HEALTHCHECK CMD curl -f http://localhost:8080/health || exit 1
CMD ["python", "-m", "app"]
```

`dockerlint` reports **0 issues** on this file.

## Development

```bash
git clone https://github.com/Jerrytriple8/dockerfile-linter.git
cd dockerfile-linter
pip install pytest
pytest tests/ -v
```

## License

MIT — see [LICENSE](LICENSE).

## Why another linter?

The existing Dockerfile linters are great, but most are:

- **Heavy** — pulled in as part of Hadolint or chained behind Docker/Bash
- **Slow** — shell out, parse with Bison, or depend on a container runtime
- **Opaque** — many rules are buried in compiled binaries or YAML

`dockerlint` is the smallest tool that catches the most common mistakes: a single Python file, ~700 lines, that you can read end-to-end in 10 minutes and ship in any CI as a zero-install step.

## See also

- [Hadolint](https://github.com/hadolint/hadolint) — the heavyweight Docker-aware Dockerfile linter
- [Docker best practices](https://docs.docker.com/develop/develop-images/dockerfile_best-practices/) — the official guide
- [BuildKit secrets](https://docs.docker.com/build/building/secrets/) — the proper way to handle credentials at build time
