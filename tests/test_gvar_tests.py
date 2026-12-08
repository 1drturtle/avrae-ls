import pytest

from avrae_ls.__main__ import _format_value, _run_alias_tests
from avrae_ls.config import AvraeLSConfig, ContextProfile
from avrae_ls.runtime.context import ContextBuilder
from avrae_ls.runtime.runtime import InstructionBudget, MockExecutor
from avrae_ls.testing.gvar_tests import GVarTestError, parse_gvar_tests, run_gvar_tests


def _profile_like(config: AvraeLSConfig, name: str, *, character_name: str, hp: str | None = None) -> ContextProfile:
    vars = config.profiles["default"].vars
    return ContextProfile(
        name=name,
        ctx=dict(config.profiles["default"].ctx),
        combat=dict(config.profiles["default"].combat),
        character={
            **config.profiles["default"].character,
            "name": character_name,
            **({"max_hp": int(hp)} if hp is not None else {}),
        },
        vars=vars,
        description="",
    )


@pytest.mark.asyncio
async def test_runs_simple_gvar_test(tmp_path):
    gvar_path = tmp_path / "simple.gvar"
    gvar_path.write_text("constant = 'Constant Gvar value'\n")
    test_path = tmp_path / "simple.gvar-test"
    test_path.write_text("return simple.constant\n---\nConstant Gvar value\n")

    config = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    case = parse_gvar_tests(test_path)[0]
    result = (await run_gvar_tests([case], builder, executor))[0]

    assert result.passed
    assert result.actual == "Constant Gvar value"


@pytest.mark.asyncio
async def test_gvar_test_counts_imported_module_in_instruction_budget(monkeypatch, tmp_path):
    class TinyInstructionBudget(InstructionBudget):
        def __init__(self):
            super().__init__(compatibility_limit=2, hard_limit=30)

    monkeypatch.setattr("avrae_ls.testing.gvar_tests.InstructionBudget", TinyInstructionBudget)
    (tmp_path / "module.gvar").write_text("answer = 42\n")
    test_path = tmp_path / "module.gvar-test"
    test_path.write_text("return module.answer\n---\n42\n")
    config = AvraeLSConfig.default(tmp_path)

    result = (await run_gvar_tests(parse_gvar_tests(test_path), ContextBuilder(config), MockExecutor()))[0]

    assert not result.passed
    assert result.instruction_count > 2
    assert "Instruction limit exceeded" in (result.error or "")


@pytest.mark.asyncio
async def test_gvar_test_counts_imported_module_loops(monkeypatch, tmp_path):
    class TinyLoopBudget(InstructionBudget):
        def __init__(self):
            super().__init__(loop_compatibility_limit=1, loop_hard_limit=3)

    monkeypatch.setattr("avrae_ls.testing.gvar_tests.InstructionBudget", TinyLoopBudget)
    (tmp_path / "module.gvar").write_text("for i in range(2):\n    pass\nanswer = 42\n")
    test_path = tmp_path / "module.gvar-test"
    test_path.write_text("return module.answer\n---\n42\n")
    config = AvraeLSConfig.default(tmp_path)

    result = (await run_gvar_tests(parse_gvar_tests(test_path), ContextBuilder(config), MockExecutor()))[0]

    assert not result.passed
    assert result.loop_count == 2
    assert "Loop limit exceeded: 2 / 1" in (result.error or "")


def test_parses_multiple_gvar_tests_in_one_file(tmp_path):
    gvar_path = tmp_path / "sample.gvar"
    gvar_path.write_text("answer = 42\n")
    test_path = tmp_path / "sample.gvar-test"
    test_path.write_text("return sample.answer\n---\n42\n---\n\nreturn sample.answer + 1\n---\n43\n")

    cases = parse_gvar_tests(test_path)

    assert len(cases) == 2
    assert cases[0].binding_name == "sample"


def test_parse_gvar_test_requires_sibling_gvar_file(tmp_path):
    test_path = tmp_path / "missing.gvar-test"
    test_path.write_text("return missing.value\n---\n1\n")

    with pytest.raises(GVarTestError):
        parse_gvar_tests(test_path)


def test_parse_gvar_tests_reads_profile_metadata(tmp_path):
    gvar_path = tmp_path / "ctxcheck.gvar"
    gvar_path.write_text("answer = 5\n")
    test_path = tmp_path / "ctxcheck.gvar-test"
    test_path.write_text("return ctxcheck.answer\n---\n5\n---\nname: ctxcheck\nprofile: gm\n")

    case = parse_gvar_tests(test_path)[0]

    assert case.name == "ctxcheck"
    assert case.profile == "gm"


def test_parse_gvar_tests_reads_time_metadata(tmp_path):
    gvar_path = tmp_path / "clock.gvar"
    gvar_path.write_text("value = time()\n")
    test_path = tmp_path / "clock.gvar-test"
    test_path.write_text("return clock.value\n---\n123.5\n---\ntime: 123.5\n")

    case = parse_gvar_tests(test_path)[0]

    assert case.time == 123.5


@pytest.mark.asyncio
async def test_gvar_test_time_metadata_overrides_profile_time(tmp_path):
    gvar_path = tmp_path / "clock.gvar"
    gvar_path.write_text("value = time()\n")
    test_path = tmp_path / "clock.gvar-test"
    test_path.write_text("return clock.value\n---\n123.5\n---\ntime: 123.5\n")

    config = AvraeLSConfig.default(tmp_path)
    config.profiles["default"].time = 456.0
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    case = parse_gvar_tests(test_path)[0]
    result = (await run_gvar_tests([case], builder, executor))[0]

    assert result.passed


@pytest.mark.asyncio
async def test_gvar_tests_normalize_hyphenated_binding_name(tmp_path):
    gvar_path = tmp_path / "foo-bar.gvar"
    gvar_path.write_text("answer = 42\n")
    test_path = tmp_path / "foo-bar.gvar-test"
    test_path.write_text("return foo_bar.answer\n---\n42\n")

    config = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    case = parse_gvar_tests(test_path)[0]
    result = (await run_gvar_tests([case], builder, executor))[0]

    assert result.passed
    assert case.binding_name == "foo_bar"


@pytest.mark.asyncio
async def test_gvar_tests_normalize_digit_prefixed_binding_name(tmp_path):
    gvar_path = tmp_path / "123mod.gvar"
    gvar_path.write_text("answer = 7\n")
    test_path = tmp_path / "123mod.gvar-test"
    test_path.write_text("return gvar_123mod.answer\n---\n7\n")

    config = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    case = parse_gvar_tests(test_path)[0]
    result = (await run_gvar_tests([case], builder, executor))[0]

    assert result.passed
    assert case.binding_name == "gvar_123mod"


@pytest.mark.asyncio
async def test_gvar_tests_allow_empty_expected(tmp_path):
    gvar_path = tmp_path / "noop.gvar"
    gvar_path.write_text("value = 'ok'\n")
    test_path = tmp_path / "noop.gvar-test"
    test_path.write_text("return noop.value\n---\n\n")

    config = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    case = parse_gvar_tests(test_path)[0]
    result = (await run_gvar_tests([case], builder, executor))[0]

    assert result.passed


@pytest.mark.asyncio
async def test_gvar_tests_support_regex_and_partial_structures(tmp_path):
    gvar_path = tmp_path / "stats.gvar"
    gvar_path.write_text(
        "title = 'Report'\nfields = [\n  {'name': 'HP', 'value': '42'},\n  {'name': 'MP', 'value': '7'},\n]\n"
    )
    test_path = tmp_path / "stats.gvar-test"
    test_path.write_text(
        "return {'title': stats.title, 'fields': stats.fields}\n"
        "---\n"
        "title: /Rep.*/\n"
        "fields:\n"
        "  - name: HP\n"
        "    value: '/\\d+/'\n"
    )

    config = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    case = parse_gvar_tests(test_path)[0]
    result = (await run_gvar_tests([case], builder, executor))[0]

    assert result.passed


@pytest.mark.asyncio
async def test_gvar_strict_matching_and_run_only(tmp_path):
    (tmp_path / "stats.gvar").write_text("value = {'nested': [{'name': 'HP', 'extra': 1}, {'name': 'MP'}]}\n")
    path = tmp_path / "stats.gvar-test"
    path.write_text(
        "return stats.value\n---\nnested:\n  - name: /H.*/\n---\nname: partial\n\n"
        "return stats.value\n---\nnested:\n  - name: /H.*/\n---\ncheck_strict: true\n\n"
        "return stats.value\n---\nnested:\n  - name: /H.*/\n    extra: 1\n  - name: MP\n"
        "---\ncheck_strict: true\n\n"
        "return stats.value\n---\n---\ncheck_strict: true\n"
    )
    config = AvraeLSConfig.default(tmp_path)
    cases = parse_gvar_tests(path)
    results = await run_gvar_tests(cases, ContextBuilder(config), MockExecutor(config.service))
    assert [result.passed for result in results] == [True, False, True, True]
    assert [case.check_strict for case in cases] == [False, True, True, True]


def test_gvar_rejects_non_boolean_check_strict(tmp_path):
    (tmp_path / "stats.gvar").write_text("value = 1\n")
    path = tmp_path / "stats.gvar-test"
    path.write_text('return stats.value\n---\n1\n---\ncheck_strict: "true"\n')
    with pytest.raises(GVarTestError, match="check_strict.*boolean"):
        parse_gvar_tests(path)


@pytest.mark.asyncio
async def test_gvar_tests_allow_metadata_overrides(tmp_path):
    gvar_path = tmp_path / "ctxcheck.gvar"
    gvar_path.write_text("answer = 5\n")
    test_path = tmp_path / "ctxcheck.gvar-test"
    test_path.write_text(
        "return [ctxcheck.answer, get('hp'), character().name]\n"
        "---\n"
        "- 5\n"
        "- 99\n"
        "- Tester\n"
        "---\n"
        "character:\n"
        "  max_hp: 99\n"
        "  name: Tester\n"
    )

    config = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    case = parse_gvar_tests(test_path)[0]
    result = (await run_gvar_tests([case], builder, executor))[0]

    assert result.passed


@pytest.mark.asyncio
async def test_gvar_tests_support_per_case_profiles(tmp_path):
    gvar_path = tmp_path / "ctxcheck.gvar"
    gvar_path.write_text("answer = character().name\n")
    test_path = tmp_path / "ctxcheck.gvar-test"
    test_path.write_text(
        "return ctxcheck.answer\n---\nDefault Hero\n---\nprofile: default\n\nreturn ctxcheck.answer\n---\nGM Hero\n---\nprofile: gm\n"
    )

    config = AvraeLSConfig.default(tmp_path)
    config.profiles["default"].character["name"] = "Default Hero"
    config.profiles["gm"] = _profile_like(config, "gm", character_name="GM Hero")
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    cases = parse_gvar_tests(test_path)
    results = await run_gvar_tests(cases, builder, executor)

    assert len(results) == 2
    assert all(result.passed for result in results)
    assert [result.actual for result in results] == ["Default Hero", "GM Hero"]


@pytest.mark.asyncio
async def test_gvar_tests_profile_overrides_still_apply_on_selected_profile(tmp_path):
    gvar_path = tmp_path / "ctxcheck.gvar"
    gvar_path.write_text("answer = character().name\n")
    test_path = tmp_path / "ctxcheck.gvar-test"
    test_path.write_text(
        'return [ctxcheck.answer, get("hp")]\n---\n- Tester\n- "99"\n---\nprofile: gm\ncharacter:\n  max_hp: 99\n  name: Tester\n'
    )

    config = AvraeLSConfig.default(tmp_path)
    config.profiles["gm"] = _profile_like(config, "gm", character_name="GM Hero", hp="7")
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    case = parse_gvar_tests(test_path)[0]
    result = (await run_gvar_tests([case], builder, executor))[0]

    assert case.profile == "gm"
    assert result.passed


@pytest.mark.asyncio
async def test_gvar_tests_support_nested_using_dependencies(tmp_path):
    gvar_path = tmp_path / "main.gvar"
    gvar_path.write_text('using(inner="inner")\nvalue = inner.answer\n')
    test_path = tmp_path / "main.gvar-test"
    test_path.write_text('return main.value\n---\n42\n---\nvars:\n  gvars:\n    inner: "answer = 42"\n')

    config = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    case = parse_gvar_tests(test_path)[0]
    result = (await run_gvar_tests([case], builder, executor))[0]

    assert result.passed


@pytest.mark.asyncio
async def test_gvar_tests_reuse_nested_gvar_fetches_across_cases(monkeypatch, tmp_path):
    gvar_path = tmp_path / "main.gvar"
    gvar_path.write_text('using(inner="inner")\nvalue = inner.answer\n')
    test_path = tmp_path / "main.gvar-test"
    test_path.write_text("return main.value\n---\n42\n---\n\nreturn main.value\n---\n42\n")

    config = AvraeLSConfig.default(tmp_path)
    config.enable_gvar_fetch = True
    config.service.token = "token"
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    calls: list[str] = []

    class DummyResponse:
        status_code = 200

        def json(self):
            return {"value": "answer = 42\n"}

    class DummyClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, headers=None):
            calls.append(url.rsplit("/", 1)[-1])
            return DummyResponse()

    monkeypatch.setattr("avrae_ls.runtime.context.httpx.AsyncClient", DummyClient)

    cases = parse_gvar_tests(test_path)
    results = await run_gvar_tests(cases, builder, executor)

    assert all(result.passed for result in results)
    assert calls == ["inner"]


@pytest.mark.asyncio
async def test_gvar_tests_reuse_nested_gvar_fetches_across_profiles(monkeypatch, tmp_path):
    gvar_path = tmp_path / "main.gvar"
    gvar_path.write_text('using(inner="inner")\nvalue = inner.answer\n')
    test_path = tmp_path / "main.gvar-test"
    test_path.write_text(
        "return main.value\n---\n42\n---\nprofile: default\n\nreturn main.value\n---\n42\n---\nprofile: gm\n"
    )

    config = AvraeLSConfig.default(tmp_path)
    config.enable_gvar_fetch = True
    config.service.token = "token"
    config.profiles["gm"] = _profile_like(
        config, "gm", character_name=str(config.profiles["default"].character["name"])
    )
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    calls: list[str] = []

    class DummyResponse:
        status_code = 200

        def json(self):
            return {"value": "answer = 42\n"}

    class DummyClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, headers=None):
            calls.append(url.rsplit("/", 1)[-1])
            return DummyResponse()

    monkeypatch.setattr("avrae_ls.runtime.context.httpx.AsyncClient", DummyClient)

    cases = parse_gvar_tests(test_path)
    results = await run_gvar_tests(cases, builder, executor)

    assert all(result.passed for result in results)
    assert calls == ["inner"]


@pytest.mark.asyncio
async def test_gvar_test_target_module_does_not_leak_into_later_tests(tmp_path):
    gvar_path = tmp_path / "math.gvar"
    gvar_path.write_text("answer = 42\n")
    math_test_path = tmp_path / "math.gvar-test"
    math_test_path.write_text("return math.answer\n---\n42\n")

    other_gvar_path = tmp_path / "other.gvar"
    other_gvar_path.write_text("value = 1\n")
    other_test_path = tmp_path / "other.gvar-test"
    other_test_path.write_text("return get_gvar('math')\n---\nnull\n")

    config = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    cases = [parse_gvar_tests(math_test_path)[0], parse_gvar_tests(other_test_path)[0]]
    results = await run_gvar_tests(cases, builder, executor)

    assert all(result.passed for result in results)


@pytest.mark.asyncio
async def test_gvar_test_metadata_gvars_override_is_local_to_one_case(monkeypatch, tmp_path):
    gvar_path = tmp_path / "main.gvar"
    gvar_path.write_text('using(inner="inner")\nvalue = inner.answer\n')
    test_path = tmp_path / "main.gvar-test"
    test_path.write_text(
        'return main.value\n---\n99\n---\nvars:\n  gvars:\n    inner: "answer = 99\\n"\n\nreturn main.value\n---\n42\n'
    )

    config = AvraeLSConfig.default(tmp_path)
    config.enable_gvar_fetch = True
    config.service.token = "token"
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    calls: list[str] = []

    class DummyResponse:
        status_code = 200

        def json(self):
            return {"value": "answer = 42\n"}

    class DummyClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, headers=None):
            calls.append(url.rsplit("/", 1)[-1])
            return DummyResponse()

    monkeypatch.setattr("avrae_ls.runtime.context.httpx.AsyncClient", DummyClient)

    cases = parse_gvar_tests(test_path)
    results = await run_gvar_tests(cases, builder, executor)

    assert all(result.passed for result in results)
    assert calls == ["inner"]


@pytest.mark.asyncio
async def test_gvar_tests_map_runtime_error_lines_to_test_body(tmp_path):
    gvar_path = tmp_path / "boom.gvar"
    gvar_path.write_text("answer = 42\n")
    test_path = tmp_path / "boom.gvar-test"
    test_path.write_text('a = 1\nload_json("")\n---\n\n')

    config = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    case = parse_gvar_tests(test_path)[0]
    result = (await run_gvar_tests([case], builder, executor))[0]

    assert not result.passed
    assert result.error is not None
    assert result.error_line == 2


@pytest.mark.asyncio
async def test_gvar_tests_preserve_module_execution_errors(tmp_path):
    gvar_path = tmp_path / "broken.gvar"
    gvar_path.write_text('load_json("")\n')
    test_path = tmp_path / "broken.gvar-test"
    test_path.write_text("return broken.answer\n---\n1\n")

    config = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(config)
    executor = MockExecutor(config.service)

    case = parse_gvar_tests(test_path)[0]
    result = (await run_gvar_tests([case], builder, executor))[0]

    assert not result.passed
    assert result.error is not None
    assert result.error.startswith("Error in module broken at line 1:")
    assert result.error_line == 1


def test_run_tests_discovers_alias_and_gvar_tests(tmp_path, capsys):
    (tmp_path / ".avraels.json").write_text('{"enableGvarFetch": false}')

    alias_path = tmp_path / "hello.alias"
    alias_path.write_text("!alias hello echo hi")
    alias_test_path = tmp_path / "hello.alias-test"
    alias_test_path.write_text("!hello\n---\nhi\n")

    gvar_path = tmp_path / "math.gvar"
    gvar_path.write_text("answer = 42\n")
    gvar_test_path = tmp_path / "math.gvar-test"
    gvar_test_path.write_text("return math.answer\n---\n42\n")

    exit_code = _run_alias_tests([tmp_path])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "(alias: hello)" in captured.out
    assert "(gvar: math)" in captured.out


def test_run_tests_output_formats_module_errors(tmp_path, capsys):
    (tmp_path / ".avraels.json").write_text('{"enableGvarFetch": false}')
    gvar_path = tmp_path / "broken.gvar"
    gvar_path.write_text('load_json("")\n')
    test_path = tmp_path / "broken.gvar-test"
    test_path.write_text("return broken.answer\n---\n1\n")

    exit_code = _run_alias_tests([tmp_path])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "Execution Error (line 1 col 1)" in captured.out
    assert "Error in module broken at line 1:" in captured.out


def test_run_tests_shares_gvar_cache_between_alias_and_gvar_suites(monkeypatch, tmp_path):
    (tmp_path / ".avraels.json").write_text(
        '{"enableGvarFetch": true, "avraeService": {"token": "token"}, '
        '"profiles": {"default": {"character": {"name": "Default Hero"}}, "gm": {"character": {"name": "GM Hero"}}}}'
    )

    alias_dir = tmp_path / "aliases"
    alias_dir.mkdir()
    alias_path = alias_dir / "outer.alias"
    alias_path.write_text('!alias outer echo <drac2>using(mod="remote")\nreturn mod.answer</drac2>')
    alias_test_path = alias_dir / "outer.alias-test"
    alias_test_path.write_text('!outer\n---\n"42"\n---\nprofile: gm\n')

    gvar_dir = tmp_path / "gvars"
    gvar_dir.mkdir()
    gvar_path = gvar_dir / "main.gvar"
    gvar_path.write_text('using(inner="remote")\nvalue = inner.answer\n')
    gvar_test_path = gvar_dir / "main.gvar-test"
    gvar_test_path.write_text("return main.value\n---\n42\n---\nprofile: default\n")

    calls: list[str] = []

    class DummyResponse:
        status_code = 200

        def json(self):
            return {"value": "answer = 42\n"}

    class DummyClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, headers=None):
            calls.append(url.rsplit("/", 1)[-1])
            return DummyResponse()

    monkeypatch.setattr("avrae_ls.runtime.context.httpx.AsyncClient", DummyClient)

    exit_code = _run_alias_tests([alias_dir, gvar_dir])

    assert exit_code == 0
    assert calls == ["remote"]


def test_run_tests_accept_repeated_targets_without_duplicate_execution(tmp_path, capsys):
    (tmp_path / ".avraels.json").write_text('{"enableGvarFetch": false}')
    alias_path = tmp_path / "hello.alias"
    alias_path.write_text("!alias hello echo hi")
    test_path = tmp_path / "hello.alias-test"
    test_path.write_text("!hello\n---\nhi\n")

    exit_code = _run_alias_tests([tmp_path, tmp_path])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.out.count("[PASS] hello.alias-test (alias: hello)") == 1


def test_run_tests_deduplicates_overlapping_roots_and_file_targets(tmp_path, capsys):
    (tmp_path / ".avraels.json").write_text('{"enableGvarFetch": false}')
    nested = tmp_path / "nested"
    nested.mkdir()
    alias_path = nested / "hello.alias"
    alias_path.write_text("!alias hello echo hi")
    test_path = nested / "hello.alias-test"
    test_path.write_text("!hello\n---\nhi\n")

    exit_code = _run_alias_tests([tmp_path, nested, test_path])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.out.count("[PASS] nested/hello.alias-test (alias: hello)") == 1


def test_run_tests_returns_two_when_any_target_is_missing(tmp_path, capsys):
    missing = tmp_path / "missing"

    exit_code = _run_alias_tests([tmp_path, missing])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert f"Test path not found: {missing}" in captured.err


@pytest.mark.asyncio
async def test_format_value_handles_draconic_safe_dict(tmp_path):
    config = AvraeLSConfig.default(tmp_path)
    executor = MockExecutor(config.service)
    ctx = ContextBuilder(config).build()

    result = await executor.run("return {'items': [{'name': 'Smith'}]}", ctx)

    assert result.error is None
    assert _format_value(result.value) == "items:\n- name: Smith"


@pytest.mark.asyncio
async def test_gvar_character_cvar_override_is_consistent_and_isolated(tmp_path):
    (tmp_path / "petmodule.gvar").write_text("answer = 1\n")
    test_path = tmp_path / "petmodule.gvar-test"
    test_path.write_text(
        "return [get('pet'), character().get_cvar('pet')]\n---\n- cat\n- cat\n---\ncharacter:\n  cvars:\n    pet: cat\n\nreturn [get('pet'), character().get_cvar('pet')]\n---\n- owl\n- owl\n"
    )
    config = AvraeLSConfig.default(tmp_path)
    config.profiles["default"].character["cvars"]["pet"] = "owl"
    results = await run_gvar_tests(parse_gvar_tests(test_path), ContextBuilder(config), MockExecutor())
    assert [result.actual for result in results] == [["cat", "cat"], ["owl", "owl"]]
    assert all(result.passed for result in results)


@pytest.mark.asyncio
async def test_legacy_test_cvars_warn_and_are_ignored(tmp_path, caplog):
    (tmp_path / "legacy.gvar").write_text("answer = 1\n")
    test_path = tmp_path / "legacy.gvar-test"
    test_path.write_text(
        "return [get('old_binding'), get('kept')]\n---\n- null\n- okay\n---\nvars:\n  cvars:\n    old_binding: ignored\n  uvars:\n    kept: okay\n"
    )
    result = (
        await run_gvar_tests(
            parse_gvar_tests(test_path), ContextBuilder(AvraeLSConfig.default(tmp_path)), MockExecutor()
        )
    )[0]
    assert result.passed
    assert str(test_path) in caplog.text and "character.cvars" in caplog.text
