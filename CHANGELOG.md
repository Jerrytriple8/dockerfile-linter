# Changelog

All notable changes to `dockerlint` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-06-16

### Added
- Initial release.
- 16 built-in rules (DL001–DL018) covering security, performance, and best practices.
- Text and JSON output formats.
- Severity filtering (`--severity`).
- Selective rule execution (`--rules`).
- Colorized output with `--no-color` override.
- Fix suggestions for every issue.
- Line-continuation and comment-aware parser.
- Comprehensive test suite (23 tests, 100% passing).
- Pre-commit hook recipe.
