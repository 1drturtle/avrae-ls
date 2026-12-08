from __future__ import annotations

import argparse
import asyncio
import difflib
import logging
import os
import sys
from collections import UserList, UserString
from pathlib import Path
from typing import Any, Iterable, Sequence

import yaml

from lsprotocol import types

from avrae_ls.testing.alias_tests import (
    AliasTestError,
    AliasTestResult,
    discover_test_files,
    parse_alias_tests,
    run_alias_tests,
)
from avrae_ls.testing._common import diff_mismatched_parts
from avrae_ls.testing.gvar_tests import GVarTestError, GVarTestResult, parse_gvar_tests, run_gvar_tests
from avrae_ls.config import AvraeLSConfig, CONFIG_FILENAME, load_config
from avrae_ls.runtime.context import ContextBuilder
from avrae_ls.analysis.diagnostics import DiagnosticProvider
from avrae_ls.runtime.runtime import MockExecutor
from avrae_ls.lsp.server import create_server, __version__

ALIAS_TEST_PATTERNS = ("*.alias-test", "*.aliastest")
GVAR_TEST_PATTERNS = ("*.gvar-test", "*.gvartest")
RUN_TEST_PATTERNS = ALIAS_TEST_PATTERNS + GVAR_TEST_PATTERNS


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Avrae draconic alias language server")
    parser.add_argument("--tcp", action="store_true", help="Run in TCP mode instead of stdio")
    parser.add_argument("--host", default="127.0.0.1", help="TCP host (when --tcp is set)")
    parser.add_argument("--port", type=int, default=2087, help="TCP port (when --tcp is set)")
    parser.add_argument("--stdio", action="store_true", help="Accept stdio flag for VS Code clients (ignored)")
    parser.add_argument("--log-level", default="WARNING", help="Logging level (DEBUG, INFO, WARNING, ERROR)")
    parser.add_argument("--analyze", metavar="FILE", help="Run diagnostics for a file and print them to stdout")
    parser.add_argument(
        "--run-tests",
        metavar="PATH",
        nargs="?",
        const=".",
        action="append",
        help="Run alias and gvar tests in PATH; repeat the flag to add scan roots (defaults to current directory)",
    )
    parser.add_argument(
        "--silent-gvar-fetch",
        action="store_true",
        help="Silently ignore gvar fetch failures and treat them as None",
    )
    parser.add_argument("--token", help="Avrae API token (overrides config)")
    parser.add_argument("--base-url", help="Avrae API base URL (overrides config)")
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    args = parser.parse_args(argv)

    _configure_logging(args.log_level)

    if args.version:
        print(__version__)
        return

    if args.run_tests is not None:
        if args.tcp:
            parser.error("--run-tests cannot be combined with --tcp")
        if args.analyze:
            parser.error("--run-tests cannot be combined with --analyze")
        sys.exit(
            _run_alias_tests(
                [Path(target) for target in args.run_tests],
                token_override=args.token,
                base_url_override=args.base_url,
                silent_gvar_fetch=args.silent_gvar_fetch,
            )
        )

    if args.analyze:
        if args.tcp:
            parser.error("--analyze cannot be combined with --tcp")
        sys.exit(
            _run_analysis(
                Path(args.analyze),
                token_override=args.token,
                base_url_override=args.base_url,
                silent_gvar_fetch=args.silent_gvar_fetch,
            )
        )

    server = create_server()
    if args.tcp:
        server.start_tcp(args.host, args.port)
    else:
        server.start_io()


def _configure_logging(level: str) -> None:
    numeric = getattr(logging, level.upper(), logging.WARNING)
    if not isinstance(numeric, int):
        numeric = logging.WARNING
    logging.basicConfig(
        level=numeric,
        format="%(levelname)s %(name)s: %(message)s",
    )


def _run_analysis(
    path: Path,
    *,
    token_override: str | None = None,
    base_url_override: str | None = None,
    silent_gvar_fetch: bool = False,
) -> int:
    if not path.exists():
        print(f"File not found: {path}", file=sys.stderr)
        return 2

    workspace_root = _discover_workspace_root(path)
    log = logging.getLogger(__name__)
    log.info("Analyzing %s (workspace root: %s)", path, workspace_root)

    config = _load_runtime_config(
        workspace_root,
        token_override=token_override,
        base_url_override=base_url_override,
        silent_gvar_fetch=silent_gvar_fetch,
        log=log,
    )

    builder = ContextBuilder(config)
    ctx_data = builder.build()
    executor = MockExecutor(config.service)
    diagnostics = DiagnosticProvider(executor, config.diagnostics)

    source = path.read_text()
    results = asyncio.run(diagnostics.analyze(source, ctx_data, builder.gvar_resolver))
    _print_diagnostics(path, results)
    return 1 if results else 0


def _run_alias_tests(
    targets: Sequence[Path],
    *,
    token_override: str | None = None,
    base_url_override: str | None = None,
    silent_gvar_fetch: bool = False,
) -> int:
    target_list = list(targets)
    missing_targets = [target for target in target_list if not target.exists()]
    if missing_targets:
        for target in missing_targets:
            print(f"Test path not found: {target}", file=sys.stderr)
        return 2

    workspace_root = _discover_workspace_root_for_targets(target_list)
    log = logging.getLogger(__name__)
    log.info("Running alias and gvar tests in %s (workspace root: %s)", target_list, workspace_root)

    config = _load_runtime_config(
        workspace_root,
        token_override=token_override,
        base_url_override=base_url_override,
        silent_gvar_fetch=silent_gvar_fetch,
        log=log,
    )

    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)
    shared_gvar_cache = dict(builder.build_baseline().vars.gvars)

    test_files = _discover_test_files_for_targets(target_list, patterns=RUN_TEST_PATTERNS)
    alias_cases = []
    gvar_cases = []
    parse_errors: list[str] = []
    for test_file in test_files:
        try:
            if _is_gvar_test_file(test_file):
                gvar_cases.extend(parse_gvar_tests(test_file))
            else:
                alias_cases.extend(parse_alias_tests(test_file))
        except (AliasTestError, GVarTestError) as exc:
            parse_errors.append(str(exc))

    if parse_errors:
        for err in parse_errors:
            print(err, file=sys.stderr)
    if not alias_cases and not gvar_cases:
        print(f"No alias or gvar tests found under {_format_test_targets(target_list)}")
        return 1 if parse_errors else 0

    alias_results = (
        asyncio.run(
            run_alias_tests(
                alias_cases,
                builder,
                executor,
                suite_gvar_cache=shared_gvar_cache,
            )
        )
        if alias_cases
        else []
    )
    gvar_results = (
        asyncio.run(
            run_gvar_tests(
                gvar_cases,
                builder,
                executor,
                suite_gvar_cache=shared_gvar_cache,
            )
        )
        if gvar_cases
        else []
    )
    results = [*alias_results, *gvar_results]
    _print_test_results(
        results,
        workspace_root,
        show_instruction_counts=config.testing.log_instruction_counts,
        show_loop_counts=config.testing.log_loop_counts,
    )

    failures = [res for res in results if not res.passed]
    return 1 if failures or parse_errors else 0


def _load_runtime_config(
    workspace_root: Path,
    *,
    token_override: str | None,
    base_url_override: str | None,
    silent_gvar_fetch: bool,
    log: logging.Logger,
) -> AvraeLSConfig:
    config, warnings = load_config(workspace_root, default_enable_gvar_fetch=True)
    if token_override:
        config.service.token = token_override
    if base_url_override:
        config.service.base_url = base_url_override
    if silent_gvar_fetch:
        config.silent_gvar_fetch = True
    for warning in warnings:
        log.warning(warning)
    return config


def _print_test_results(
    results: Sequence[AliasTestResult | GVarTestResult],
    workspace_root: Path,
    *,
    show_instruction_counts: bool = False,
    show_loop_counts: bool = False,
) -> None:
    total = len(results)
    passed = 0
    for res in results:
        rel = _relative_to_workspace(res.case.path, workspace_root)
        label = f"{rel} ({res.case.name})" if res.case.name else rel
        status = "PASS" if res.passed else "FAIL"
        print(f"[{status}] {label} ({res.case.target_kind}: {res.case.target_name})")
        if show_instruction_counts:
            print(f"  Instructions: {res.instruction_count:,} / 100,000 ({res.instruction_count / 100_000:.1%})")
        if show_loop_counts:
            print(f"  Loops: {res.loop_count:,} / 10,000 ({res.loop_count / 10_000:.1%})")
        if res.passed:
            if res.stdout:
                print(f"  Stdout: {res.stdout.strip()}")
            passed += 1
            continue
        if res.error:
            if res.error_line is not None and res.error_col is not None:
                label = f"  Execution Error (line {res.error_line} col {res.error_col})"
            elif res.error_line is not None:
                label = f"  Execution Error (line {res.error_line})"
            else:
                label = "  Execution Error"
            print(_colorize_error_line(label))
            print(f"    {res.error}")
            if res.stdout:
                print(f"  Stdout: {res.stdout.strip()}")
            continue
        if res.details:
            print(f"  {res.details}")
        expected_val, actual_val = _summarize_mismatch(res.case.expected, res.actual, strict=res.case.check_strict)
        expected = _format_value(expected_val)
        actual = _format_value(actual_val)
        _print_labeled_value("Expected", expected)
        _print_labeled_value("Actual", actual)
        diff = _render_diff(expected, actual)
        if diff:
            print("  Diff:")
            for line in diff.splitlines():
                print(f"    {line}")
        if res.stdout:
            print(f"  Stdout: {res.stdout.strip()}")
    print(f"{passed}/{total} tests passed")


def _summarize_mismatch(expected: Any, actual: Any, *, strict: bool = False) -> tuple[Any, Any]:
    diff = diff_mismatched_parts(expected, actual, strict=strict)
    if diff is None:
        return expected, actual
    return diff


def _render_diff(expected: str, actual: str) -> str:
    expected_lines = expected.splitlines() or [""]
    actual_lines = actual.splitlines() or [""]
    if expected_lines == actual_lines:
        return ""
    diff_lines = list(
        difflib.unified_diff(
            expected_lines,
            actual_lines,
            fromfile="expected",
            tofile="actual",
            lineterm="",
        )
    )
    if not diff_lines:
        return ""
    return "\n".join(_colorize_diff_line(line) for line in diff_lines)


def _colorize_diff_line(line: str) -> str:
    if not sys.stdout.isatty():
        return line
    if line.startswith("-"):
        return f"\x1b[31m{line}\x1b[0m"
    if line.startswith("+"):
        return f"\x1b[32m{line}\x1b[0m"
    if line.startswith("@@") or line.startswith("---") or line.startswith("+++"):
        return f"\x1b[36m{line}\x1b[0m"
    return line


def _colorize_error_line(line: str) -> str:
    if not sys.stdout.isatty():
        return line
    return f"\x1b[31m{line}\x1b[0m"


def _print_labeled_value(label: str, value: str) -> None:
    lines = value.splitlines() or [""]
    if len(lines) == 1:
        print(f"  {label}: {lines[0]}")
        return
    print(f"  {label}:")
    for line in lines:
        print(f"    {line}")


def _relative_to_workspace(path: Path, workspace_root: Path) -> str:
    try:
        return str(path.relative_to(workspace_root))
    except ValueError:
        return str(path)


def _format_value(value: Any) -> str:
    if value is None:
        return "None"
    value = _yaml_safe_value(value)
    if isinstance(value, (dict, list)):
        return (yaml.safe_dump(value, sort_keys=False) or "").strip()
    return str(value)


def _yaml_safe_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {_yaml_safe_key(k): _yaml_safe_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, UserList)):
        return [_yaml_safe_value(v) for v in value]
    if isinstance(value, set):
        return [_yaml_safe_value(v) for v in value]
    if isinstance(value, UserString):
        return str(value)
    return value


def _yaml_safe_key(value: Any) -> Any:
    value = _yaml_safe_value(value)
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    return str(value)


def _discover_workspace_root(target: Path) -> Path:
    current = target if target.is_dir() else target.parent
    for folder in [current, *current.parents]:
        if (folder / CONFIG_FILENAME).exists():
            return folder
    return current


def _discover_workspace_root_for_targets(targets: Sequence[Path]) -> Path:
    if not targets:
        return Path(".")
    roots = [target if target.is_dir() else target.parent for target in targets]
    common = Path(os.path.commonpath([str(root) for root in roots]))
    for folder in [common, *common.parents]:
        if (folder / CONFIG_FILENAME).exists():
            return folder
    return common


def _discover_test_files_for_targets(targets: Sequence[Path], *, patterns: Sequence[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for target in targets:
        for test_file in discover_test_files(target, patterns=patterns):
            if test_file in seen:
                continue
            seen.add(test_file)
            files.append(test_file)
    return files


def _format_test_targets(targets: Sequence[Path]) -> str:
    return ", ".join(str(target) for target in targets)


def _is_gvar_test_file(path: Path) -> bool:
    return path.name.endswith(".gvar-test") or path.name.endswith(".gvartest")


def _print_diagnostics(path: Path, diagnostics: Iterable[types.Diagnostic]) -> None:
    diags = list(diagnostics)
    if not diags:
        print(f"{path}: no issues found")
        return

    for diag in diags:
        start = diag.range.start
        severity = _severity_label(diag.severity)
        source = diag.source or "avrae-ls"
        print(f"{path}:{start.line + 1}:{start.character + 1}: {severity} [{source}] {diag.message}")


def _severity_label(severity: types.DiagnosticSeverity | None) -> str:
    if severity is None:
        return "info"
    try:
        return types.DiagnosticSeverity(severity).name.lower()
    except Exception:
        return str(severity).lower()


if __name__ == "__main__":
    main()
