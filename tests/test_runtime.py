import httpx
import pytest
import yaml

from avrae_ls.runtime.argparser import InvalidArgument
from avrae_ls.config import AvraeLSConfig, VarSources
from avrae_ls.runtime.context import ContextBuilder, ContextData, GVarResolver
from avrae_ls.runtime.runtime import (
    AVRAE_INSTRUCTION_LIMIT,
    AVRAE_LOOP_LIMIT,
    TEST_HARD_INSTRUCTION_LIMIT,
    TEST_HARD_LOOP_LIMIT,
    FunctionRequiresCharacter,
    InstructionBudget,
    MockExecutor,
    _dump_yaml,
    _parse_coins,
)


def _ctx():
    return ContextData(vars=VarSources())


def _ctx_with_character(data: dict | None = None):
    return ContextData(character=data or {"name": "Aelar"}, vars=VarSources())


def _resolver(tmp_path):
    from avrae_ls.config import AvraeLSConfig

    cfg = AvraeLSConfig.default(tmp_path)
    res = GVarResolver(cfg)
    res.reset({"foo": "bar", "mod": "answer = 'module-value'"})
    return res


@pytest.mark.parametrize(
    ("args", "include_total", "expected"),
    [
        ("+10", True, {"pp": 0, "gp": 10, "ep": 0, "sp": 0, "cp": 0, "total": 10}),
        ("-10.47", True, {"pp": 0, "gp": 0, "ep": 0, "sp": 0, "cp": -1047, "total": -10.47}),
        ("+10.388888", False, {"pp": 0, "gp": 10, "ep": 0, "sp": 3, "cp": 8}),
        ("10.388888", True, {"pp": 0, "gp": 10, "ep": 0, "sp": 3, "cp": 8, "total": 10.38}),
        ("+10cp +10gp -8ep", True, {"pp": 0, "gp": 10, "ep": -8, "sp": 0, "cp": 10, "total": 6.1}),
        ("+10cp10gp", True, {"pp": 0, "gp": 10, "ep": 0, "sp": 0, "cp": 10, "total": 10.1}),
        ("10cp-10   gp", False, {"pp": 0, "gp": -10, "ep": 0, "sp": 0, "cp": 10}),
        ("10     cp10    gp", True, {"pp": 0, "gp": 10, "ep": 0, "sp": 0, "cp": 10, "total": 10.1}),
        ("+1,001GP -50SP", True, {"pp": 0, "gp": 1001, "ep": 0, "sp": -50, "cp": 0, "total": 996.0}),
    ],
)
def test_parse_coins_parity(args, include_total, expected):
    assert _parse_coins(args, include_total=include_total) == expected


@pytest.mark.parametrize("invalid", ["", "abc", "10xp", "++10gp"])
def test_parse_coins_invalid(invalid):
    with pytest.raises(InvalidArgument):
        _parse_coins(invalid)


@pytest.mark.asyncio
async def test_character_requires_active_character(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run("character()", ctx, resolver)
    assert result.error is not None
    assert isinstance(getattr(result.error, "__cause__", None), FunctionRequiresCharacter)


@pytest.mark.asyncio
async def test_mock_executor_runs_code(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run("x = 1\nx + 2", ctx, resolver)
    assert result.error is None
    assert result.value == 3
    assert result.stdout == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("'text'", "text"),
        ("{'key': 'value'}", {"key": "value"}),
        ("['text']", ["text"]),
        ("{'nested': ['', 'yes', 'a: b', 'café']}", {"nested": ["", "yes", "a: b", "café"]}),
    ],
)
async def test_dump_yaml_serializes_draconic_strings(tmp_path, expression, expected):
    result = await MockExecutor().run(f"dump_yaml({expression})", _ctx(), _resolver(tmp_path))

    assert result.error is None
    assert yaml.safe_load(result.value) == expected


@pytest.mark.asyncio
async def test_dump_yaml_respects_indent(tmp_path):
    result = await MockExecutor().run("dump_yaml({'key': {'nested': 'value'}}, 4)", _ctx(), _resolver(tmp_path))

    assert result.error is None
    assert result.value == "key:\n    nested: value\n"


def test_dump_yaml_rejects_unsupported_objects():
    with pytest.raises(yaml.representer.RepresenterError):
        _dump_yaml(object())


@pytest.mark.asyncio
async def test_mock_executor_resolves_gvars(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run("get_gvar('foo')", ctx, resolver)
    assert result.error is None
    assert result.value == "bar"


@pytest.mark.asyncio
async def test_create_gvar_returns_uuid_and_is_readable_same_run(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run("gid = create_gvar('hello')\nreturn [gid, get_gvar(gid)]", ctx, resolver)

    assert result.error is None
    gid, value = result.value
    assert isinstance(gid, str)
    assert len(gid) == 36
    assert value == "hello"
    assert resolver.is_script_writable(gid) is False


@pytest.mark.asyncio
async def test_create_gvar_writable_can_be_set_in_same_run(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run(
        "gid = create_gvar('initial', True)\nset_gvar(gid, 'updated')\nreturn get_gvar(gid)", ctx, resolver
    )

    assert result.error is None
    assert result.value == "updated"


@pytest.mark.asyncio
async def test_set_gvar_missing_errors(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run("set_gvar('missing', 'value')", ctx, resolver)

    assert result.error is not None
    assert "Global variable not found" in str(result.error)


@pytest.mark.asyncio
async def test_set_gvar_requires_script_writable(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)
    resolver.seed({"locked": "initial"})

    result = await executor.run("set_gvar('locked', 'value')", ctx, resolver)

    assert result.error is not None
    assert "not writable by scripting" in str(result.error)


@pytest.mark.asyncio
async def test_set_gvar_updates_existing_writable_gvar(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)
    resolver.seed({"mod": {"value": "initial", "scriptWritable": True}})

    result = await executor.run("set_gvar('mod', 'updated')\nget_gvar('mod')", ctx, resolver)

    assert result.error is None
    assert result.value == "updated"


@pytest.mark.asyncio
async def test_gvar_write_limit_counts_distinct_addresses(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run("for i in range(51):\n    create_gvar(i)", ctx, resolver)

    assert result.error is not None
    assert "Too many gvar writes" in str(result.error)


@pytest.mark.asyncio
async def test_gvar_write_limit_allows_repeated_writes_to_same_address(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run(
        "gid = create_gvar('0', True)\nfor i in range(100):\n    set_gvar(gid, i)\nreturn get_gvar(gid)", ctx, resolver
    )

    assert result.error is None
    assert result.value == "99"


@pytest.mark.asyncio
async def test_gvar_write_size_limits(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run("create_gvar('x' * 100001)", ctx, resolver)
    assert result.error is not None
    assert "100,000" in str(result.error)

    resolver.seed({"mod": {"value": "ok", "scriptWritable": True}})
    result = await executor.run("set_gvar('mod', 'y' * 100001)", ctx, resolver)
    assert result.error is not None
    assert "100,000" in str(result.error)


@pytest.mark.asyncio
async def test_gvar_writes_do_not_persist_across_fresh_execution(tmp_path):
    executor = MockExecutor()
    cfg = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(cfg)
    baseline = builder.build_baseline()

    ctx = builder.build_from_baseline(baseline)
    resolver = builder.create_resolver(ctx)
    result = await executor.run("gid = create_gvar('hello', True)\nset_gvar(gid, 'updated')\nreturn gid", ctx, resolver)
    assert result.error is None
    gid = result.value
    assert resolver.get_local(gid) == "updated"

    fresh = builder.build_from_baseline(baseline)
    resolver = builder.create_resolver(fresh)
    assert resolver.get_local(gid) is None


@pytest.mark.asyncio
async def test_silent_gvar_fetch_raises_when_none_used(tmp_path):
    cfg = AvraeLSConfig.default(tmp_path)
    cfg.silent_gvar_fetch = True
    resolver = GVarResolver(cfg)
    ctx = _ctx()
    executor = MockExecutor()

    result = await executor.run("load_json(get_gvar('missing'))", ctx, resolver)

    assert resolver.get_local("missing") is None
    assert result.error is not None
    assert "Expecting value" in str(result.error)


@pytest.mark.asyncio
async def test_alias_block_executes(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)
    from avrae_ls.analysis.parser import primary_block_or_source

    alias_text = "!alias hello echo\n<drac2>\nx = 3\nreturn x\n</drac2>"
    code, _, _ = primary_block_or_source(alias_text)
    result = await executor.run(code, ctx, resolver)
    assert result.error is None
    assert result.value == 3


@pytest.mark.asyncio
async def test_argparse_available(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)
    result = await executor.run("pa = argparse('one two'); pa.get('one')", ctx, resolver)
    assert result.error is None


@pytest.mark.asyncio
async def test_err_raises_alias_exception(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)
    result = await executor.run("err('boom')", ctx, resolver)
    assert result.error is not None
    assert "boom" in str(result.error)


@pytest.mark.asyncio
async def test_consumables_list_safe(tmp_path):
    executor = MockExecutor()
    ctx = ContextData(character={"consumables": {"Ki": {"name": "Ki", "value": 3, "max": 5}}}, vars=VarSources())
    resolver = _resolver(tmp_path)
    result = await executor.run("x=character(); x.consumables", ctx, resolver)
    assert result.error is None
    assert result.value is not None
    first = list(result.value)[0]
    assert getattr(first, "name") == "Ki"


@pytest.mark.asyncio
async def test_actions_list_safe(tmp_path):
    executor = MockExecutor()
    ctx = ContextData(
        character={
            "actions": [
                {
                    "name": "Second Wind",
                    "activation_type": 3,
                    "activation_type_name": "BONUS_ACTION",
                    "description": "+1d10+5",
                }
            ]
        },
        vars=VarSources(),
    )
    resolver = _resolver(tmp_path)
    result = await executor.run("x=character(); x.actions", ctx, resolver)
    assert result.error is None
    actions = list(result.value)
    assert actions and actions[0].name == "Second Wind"


@pytest.mark.asyncio
async def test_character_attributes_accessible(tmp_path):
    executor = MockExecutor()
    ctx = ContextData(
        character={
            "name": "A",
            "stats": {
                "strength": 10,
                "dexterity": 10,
                "constitution": 10,
                "intelligence": 10,
                "wisdom": 10,
                "charisma": 10,
            },
            "levels": {"Fighter": 1},
            "attacks": [{"name": "Punch"}],
            "skills": {"athletics": {"value": 2}},
            "saves": {"str": 2},
            "resistances": {"resist": [], "vuln": [], "immune": [], "neutral": []},
            "ac": 10,
            "max_hp": 10,
            "hp": 10,
            "temp_hp": 0,
            "spellbook": {"spells": []},
            "creature_type": "humanoid",
            "actions": [{"name": "Action"}],
            "coinpurse": {"gp": 1},
            "csettings": {},
            "race": "Human",
            "background": "Soldier",
            "owner": 1,
            "upstream": "up",
            "cvars": {"foo": "bar"},
            "consumables": {"Ki": {"name": "Ki", "value": 1, "max": 1}},
            "death_saves": {"successes": 0, "fails": 0},
            "description": "",
            "image": "",
        },
        vars=VarSources(),
    )
    resolver = _resolver(tmp_path)
    code = "\n".join(
        [
            "x=character()",
            "x.name",
            "x.stats",
            "x.levels",
            "x.attacks",
            "x.skills",
            "x.saves",
            "x.resistances",
            "x.ac",
            "x.max_hp",
            "x.hp",
            "x.temp_hp",
            "x.spellbook",
            "x.creature_type",
            "x.actions",
            "x.coinpurse",
            "x.csettings",
            "x.race",
            "x.background",
            "x.owner",
            "x.upstream",
            "x.cvars",
            "x.consumables",
            "x.death_saves",
            "x.description",
            "x.image",
        ]
    )
    result = await executor.run(code, ctx, resolver)
    assert result.error is None


@pytest.mark.asyncio
async def test_combat_returns_none_when_missing(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run("combat()", ctx, resolver)
    assert result.error is None
    assert result.value is None


@pytest.mark.asyncio
async def test_combat_combatants_executes(tmp_path):
    from avrae_ls.config import AvraeLSConfig
    from avrae_ls.runtime.context import ContextBuilder

    cfg = AvraeLSConfig.default(tmp_path)
    ctx = ContextBuilder(cfg).build()
    resolver = _resolver(tmp_path)
    executor = MockExecutor()

    result = await executor.run("combat().combatants", ctx, resolver)
    assert result.error is None
    from collections.abc import Sequence

    assert isinstance(result.value, Sequence)
    assert len(result.value) == 2


class _EnsuringResolver(GVarResolver):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.calls: list[str] = []

    async def ensure(self, key: str) -> bool:
        self.calls.append(str(key))
        self._cache[str(key)] = f"fetched-{key}"
        return True

    async def ensure_many(self, keys):
        for key in keys:
            await self.ensure(key)
        return {str(k): True for k in keys}


@pytest.mark.asyncio
async def test_get_gvar_prefetches_literal(tmp_path):
    from avrae_ls.config import AvraeLSConfig

    cfg = AvraeLSConfig.default(tmp_path)
    resolver = _EnsuringResolver(cfg)
    ctx = _ctx()
    executor = MockExecutor()

    result = await executor.run("get_gvar('abc123')", ctx, resolver)
    assert result.error is None
    assert resolver.calls == ["abc123"]
    assert result.value == "fetched-abc123"


@pytest.mark.asyncio
async def test_using_prefetches_literal(tmp_path):
    from avrae_ls.config import AvraeLSConfig

    cfg = AvraeLSConfig.default(tmp_path)

    class _ModuleResolver(GVarResolver):
        def __init__(self, cfg):
            super().__init__(cfg)
            self.calls: list[str] = []

        async def ensure(self, key: str) -> bool:
            key = str(key)
            self.calls.append(key)
            self._cache[key] = "answer = 'ensured'"
            return True

        async def ensure_many(self, keys):
            for key in keys:
                await self.ensure(key)
            return {str(k): True for k in keys}

    resolver = _ModuleResolver(cfg)
    ctx = _ctx()
    executor = MockExecutor()

    result = await executor.run("using(mod='abc123')\nmod.answer", ctx, resolver)
    assert result.error is None
    assert result.value == "ensured"
    assert resolver.calls == ["abc123"]


@pytest.mark.asyncio
async def test_fixed_context_time_is_used_by_main_and_imported_module(tmp_path):
    cfg = AvraeLSConfig.default(tmp_path)
    resolver = GVarResolver(cfg)
    resolver.seed({"module": "value = time()"})
    ctx = _ctx()
    ctx.time = 123.5
    executor = MockExecutor()

    result = await executor.run("using(mod='module')\nreturn [time(), time(), mod.value]", ctx, resolver)

    assert result.error is None
    assert result.value == [123.5, 123.5, 123.5]


@pytest.mark.asyncio
async def test_using_missing_gvar_errors(tmp_path):
    from avrae_ls.config import AvraeLSConfig

    cfg = AvraeLSConfig.default(tmp_path)
    resolver = GVarResolver(cfg)
    ctx = _ctx()
    executor = MockExecutor()

    result = await executor.run("using(mod='missing')", ctx, resolver)
    assert result.error is not None
    assert "No gvar named 'missing'" in str(result.error)


@pytest.mark.asyncio
async def test_using_detects_circular_imports(tmp_path):
    from avrae_ls.config import AvraeLSConfig

    cfg = AvraeLSConfig.default(tmp_path)
    resolver = GVarResolver(cfg)
    resolver.seed(
        {
            "mod_a": "using(b='mod_b')",
            "mod_b": "using(a='mod_a')",
        }
    )
    ctx = _ctx()
    executor = MockExecutor()

    result = await executor.run("using(a='mod_a')", ctx, resolver)
    assert result.error is not None
    assert "Circular import" in str(result.error)


@pytest.mark.asyncio
async def test_using_rejects_builtin_shadow(tmp_path):
    from avrae_ls.config import AvraeLSConfig

    cfg = AvraeLSConfig.default(tmp_path)
    resolver = GVarResolver(cfg)
    resolver.seed({"mod": "answer = 1"})
    ctx = _ctx()
    executor = MockExecutor()

    result = await executor.run("using(len='mod')", ctx, resolver)
    assert result.error is not None
    assert "builtin" in str(result.error)


@pytest.mark.asyncio
async def test_uvar_helpers_available(tmp_path):
    executor = MockExecutor()
    ctx = ContextData(vars=VarSources(uvars={"foo": "orig"}))
    resolver = _resolver(tmp_path)
    code = "\n".join(
        [
            "set_uvar_nx('foo', 'new')",
            "set_uvar_nx('bar', 2)",
            "set_uvar('baz', 3)",
            "get_uvars()",
        ]
    )

    result = await executor.run(code, ctx, resolver)
    assert result.error is None
    uvars = result.value
    assert uvars["foo"] == "orig"
    assert uvars["bar"] == "2"
    assert uvars["baz"] == "3"


@pytest.mark.asyncio
async def test_set_cvar_binds_runtime_name(tmp_path):
    executor = MockExecutor()
    ctx = _ctx_with_character()
    resolver = _resolver(tmp_path)
    result = await executor.run("c = character(); c.set_cvar('pet', 'hawk'); pet", ctx, resolver)
    assert result.error is None
    assert result.value == "hawk"


@pytest.mark.asyncio
async def test_cvar_uvar_helpers_return_strings(tmp_path):
    executor = MockExecutor()
    ctx = _ctx_with_character({"name": "Aelar", "cvars": {"foo": 1}})
    resolver = _resolver(tmp_path)
    code = "\n".join(
        [
            "c = character()",
            "c.set_cvar('num', 5)",
            "c.get_cvar('num')",
            "set_uvar('test', 9)",
            "get_uvar('test')",
        ]
    )
    result = await executor.run(code, ctx, resolver)
    assert result.error is None
    assert result.value == "9"
    # ensure cvar stored as string
    assert ctx.character["cvars"]["num"] == "5"


@pytest.mark.asyncio
async def test_reference_helpers_available(tmp_path):
    executor = MockExecutor()
    ctx = ContextData(character={"cvars": {"foo": 1}})
    resolver = _resolver(tmp_path)
    code = "\n".join(
        [
            "exists('foo')",
            "get('foo')",
            "typeof(123)",
            "ceil(2.1)",
            "floor(2.9)",
            "sqrt(9)",
            "round(2.51, 1)",
            "randchoice([1,2,3])",
            "load_json(dump_json({'a': 1}))['a']",
            "parse_coins('1')",
            "using(mod='mod')",
            "mod.answer",
        ]
    )
    result = await executor.run(code, ctx, resolver)
    assert result.error is None
    assert result.value == "module-value"


@pytest.mark.asyncio
async def test_get_resolution_order(tmp_path):
    executor = MockExecutor()
    resolver = _resolver(tmp_path)

    ctx = ContextData(character={"cvars": {"foo": "cvar"}}, vars=VarSources(uvars={"foo": "uvar"}))
    result = await executor.run("foo = 'local'\nget('foo')", ctx, resolver)
    assert result.error is None
    assert result.value == "local"

    result = await executor.run("get('foo')", ctx, resolver)
    assert result.error is None
    assert result.value == "cvar"

    ctx_uvar = ContextData(vars=VarSources(uvars={"bar": "uvar"}))
    result = await executor.run("get('bar')", ctx_uvar, resolver)
    assert result.error is None
    assert result.value == "uvar"

    ctx_svar = ContextData(vars=VarSources(svars={"baz": "svar"}))
    result = await executor.run("get('baz', 'missing')", ctx_svar, resolver)
    assert result.error is None
    assert result.value == "missing"


@pytest.mark.asyncio
async def test_imported_module_uses_its_own_variable_scope(tmp_path):
    ctx = ContextData(character={"stats": {"prof_bonus": 3}}, vars=VarSources(uvars={"setting": "yes"}))
    resolver = _resolver(tmp_path)
    resolver.seed(
        {
            "inner": "def read():\n    return [get('proficiencyBonus', 'missing'), exists('setting')]",
            "outer": "using(inner='inner')\nvalue = inner.read()\nproficiencyBonus = 9\ndef read():\n    return proficiencyBonus",
            "bad": "def foo():\n    return proficiencyBonus",
        }
    )
    executor = MockExecutor()
    result = await executor.run("using(mod='outer')\n[mod.value, mod.read(), proficiencyBonus]", ctx, resolver)
    assert result.error is None
    assert result.value == [["missing", False], 9, 3]
    result = await executor.run("using(mod='bad')\nmod.foo()", ctx, resolver)
    assert result.error is not None
    assert "proficiencyBonus" in str(result.error)


@pytest.mark.asyncio
async def test_verify_signature_cached(monkeypatch, tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    calls: list[str] = []

    def _fake_post(url, json=None, headers=None, timeout=None):
        assert isinstance(json, dict) and isinstance(json.get("signature"), str)
        calls.append(json["signature"])
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "message_id": 1,
                    "channel_id": 2,
                    "author_id": 3,
                    "timestamp": 0.0,
                    "scope": "UNKNOWN",
                    "user_data": len(calls),
                    "workshop_collection_id": None,
                },
            },
        )

    monkeypatch.setattr("avrae_ls.runtime.runtime.httpx.post", _fake_post)

    result = await executor.run("verify_signature('sig1')\nverify_signature('sig1')", ctx, resolver)
    assert result.error is None
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_nested_using_prefetches_dependencies(monkeypatch, tmp_path):
    cfg = AvraeLSConfig.default(tmp_path)
    cfg.enable_gvar_fetch = True
    cfg.service.token = "token"
    resolver = GVarResolver(cfg)
    executor = MockExecutor(cfg.service)
    ctx = _ctx()

    values = {
        "bag": 'using(nested="inner")\nvalue = 1',
        "inner": "answer = 5",
    }

    class DummyResponse:
        status_code = 200

        def __init__(self, key: str):
            self.key = key

        def json(self):
            return {"value": values[self.key]}

    class DummyClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, headers=None):
            key = url.rsplit("/", 1)[-1]
            return DummyResponse(key)

    monkeypatch.setattr("avrae_ls.runtime.context.httpx.AsyncClient", DummyClient)

    result = await executor.run('using(bag="bag")\nreturn bag.value + bag.nested.answer', ctx, resolver)

    assert result.error is None
    assert result.value == 6
    assert resolver.get_local("inner") == values["inner"]


@pytest.mark.asyncio
async def test_using_fallback_fetches_missing_module(monkeypatch, tmp_path):
    cfg = AvraeLSConfig.default(tmp_path)
    cfg.enable_gvar_fetch = True
    cfg.service.token = "token"
    resolver = GVarResolver(cfg)
    executor = MockExecutor(cfg.service)
    ctx = _ctx()

    resolver.seed({"outer": 'using(inner="inner")\nvalue = inner.answer'})

    def fake_ensure_blocking(key: str) -> bool:
        if key == "inner":
            resolver.seed({"inner": "answer = 42"})
            return True
        return False

    async def skip_prefetch(keys):
        return {key: resolver.get_local(key) is not None for key in keys}

    # Exercise the blocking fallback without attempting real network prefetches.
    monkeypatch.setattr(resolver, "ensure_many", skip_prefetch)
    monkeypatch.setattr(resolver, "ensure_blocking", fake_ensure_blocking)

    result = await executor.run('using(outer="outer")\nreturn outer.value', ctx, resolver)

    assert result.error is None
    assert result.value == 42
    assert resolver.get_local("inner") == "answer = 42"


@pytest.mark.asyncio
async def test_get_gvar_fallback_fetches_dynamic_address(monkeypatch, tmp_path):
    cfg = AvraeLSConfig.default(tmp_path)
    cfg.enable_gvar_fetch = True
    cfg.service.token = "token"
    resolver = GVarResolver(cfg)
    executor = MockExecutor(cfg.service)
    ctx = _ctx()

    resolver.seed({"outer": 'addr = "data"\nvalue = load_yaml(get_gvar(addr))'})

    def fake_ensure_blocking(key: str) -> bool:
        if key == "data":
            resolver.seed({"data": "answer: 42"})
            return True
        return False

    async def skip_prefetch(keys):
        return {key: resolver.get_local(key) is not None for key in keys}

    # Exercise the blocking fallback without attempting real network prefetches.
    monkeypatch.setattr(resolver, "ensure_many", skip_prefetch)
    monkeypatch.setattr(resolver, "ensure_blocking", fake_ensure_blocking)

    result = await executor.run('using(outer="outer")\nreturn outer.value.answer', ctx, resolver)

    assert result.error is None
    assert result.value == 42
    assert resolver.get_local("data") == "answer: 42"


@pytest.mark.asyncio
async def test_verify_signature_does_not_retry(monkeypatch, tmp_path):
    calls: list[str] = []

    def _fake_post(url, json=None, headers=None, timeout=None):
        assert isinstance(json, dict) and isinstance(json.get("signature"), str)
        calls.append(json["signature"])
        raise httpx.TimeoutException("network timeout")

    monkeypatch.setattr("avrae_ls.runtime.runtime.httpx.post", _fake_post)

    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)
    result = await executor.run("verify_signature('will-fail')", ctx, resolver)
    assert result.error is not None
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_verify_signature_http_error(monkeypatch, tmp_path):
    def _fake_post(url, json=None, headers=None, timeout=None):
        return httpx.Response(500, json={"error": "nope"})

    monkeypatch.setattr("avrae_ls.runtime.runtime.httpx.post", _fake_post)

    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)
    result = await executor.run("verify_signature('bad')", ctx, resolver)
    assert result.error is not None
    assert "HTTP 500" in str(result.error)
    assert "nope" in str(result.error)


@pytest.mark.asyncio
async def test_load_yaml_parses(monkeypatch, tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run("load_yaml('a: 1')", ctx, resolver)

    assert result.error is None
    assert result.value == {"a": 1}


@pytest.mark.asyncio
async def test_load_yaml_invalid(monkeypatch, tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run("load_yaml('a: [')", ctx, resolver)

    assert result.error is not None


@pytest.mark.asyncio
async def test_load_json_parses(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run('load_json("{\\"a\\": 1}")', ctx, resolver)

    assert result.error is None
    assert result.value == {"a": 1}


@pytest.mark.asyncio
async def test_load_json_parses_list(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run('load_json("[1, 2, 3]")', ctx, resolver)

    assert result.error is None
    assert result.value == [1, 2, 3]


@pytest.mark.asyncio
async def test_load_json_invalid(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run('load_json("{bad")', ctx, resolver)

    assert result.error is not None


@pytest.mark.asyncio
async def test_character_cvars_do_not_persist_between_runs(tmp_path):
    cfg = AvraeLSConfig.default(tmp_path)
    builder = ContextBuilder(cfg)
    executor = MockExecutor()

    ctx1 = builder.build()
    resolver = builder.create_resolver(ctx1)

    result1 = await executor.run("character().set_cvar('temp_cvar', 'value')\nget('temp_cvar')", ctx1, resolver)
    assert result1.error is None
    assert result1.value == "value"

    ctx2 = builder.build()
    result2 = await executor.run("get('temp_cvar')", ctx2, resolver)
    assert result2.error is None
    assert result2.value is None


@pytest.mark.asyncio
async def test_load_yaml_accepts_json_input(tmp_path):
    executor = MockExecutor()
    ctx = _ctx()
    resolver = _resolver(tmp_path)

    result = await executor.run('load_yaml("[1, 2, 3]")', ctx, resolver)

    assert result.error is None
    assert result.value == [1, 2, 3]


def test_documented_builtins_present():
    executor = MockExecutor()
    ctx = _ctx()
    names = executor.available_names(ctx)
    documented = {
        "abs",
        "all",
        "any",
        "ceil",
        "enumerate",
        "float",
        "floor",
        "int",
        "len",
        "max",
        "min",
        "range",
        "round",
        "str",
        "sum",
        "time",
        "sqrt",
    }
    assert documented.issubset(names)


@pytest.mark.asyncio
async def test_instruction_budget_allows_execution_past_compatibility_limit(tmp_path):
    executor = MockExecutor()
    budget = InstructionBudget()

    result = await executor.run("x = 1\n" * 50_001, _ctx(), instruction_budget=budget)

    assert result.error is None
    assert result.instruction_count == 100_002
    assert budget.instruction_count == 100_002
    assert budget.compatibility_limit == AVRAE_INSTRUCTION_LIMIT
    assert budget.hard_limit == TEST_HARD_INSTRUCTION_LIMIT
    assert budget.compatibility_limit_exceeded


@pytest.mark.asyncio
async def test_instruction_budget_stops_at_hard_limit(tmp_path):
    executor = MockExecutor()
    budget = InstructionBudget(compatibility_limit=1, hard_limit=3)

    result = await executor.run("1 + 2", _ctx(), instruction_budget=budget)

    assert result.error is not None
    assert result.instruction_count == 4
    assert budget.instruction_count == 4
    assert budget.hard_limit_reached


@pytest.mark.asyncio
async def test_loop_budget_allows_execution_past_compatibility_limit(tmp_path):
    executor = MockExecutor()
    budget = InstructionBudget(loop_compatibility_limit=1, loop_hard_limit=3)

    result = await executor.run("for i in range(2):\n    pass", _ctx(), instruction_budget=budget)

    assert result.error is None
    assert result.loop_count == 2
    assert budget.loop_count == 2
    assert budget.loop_compatibility_limit == 1
    assert budget.loop_hard_limit == 3
    assert budget.loop_compatibility_limit_exceeded


@pytest.mark.asyncio
async def test_loop_budget_stops_at_hard_limit(tmp_path):
    executor = MockExecutor()
    budget = InstructionBudget(loop_compatibility_limit=1, loop_hard_limit=3)

    result = await executor.run("for i in range(4):\n    pass", _ctx(), instruction_budget=budget)

    assert result.error is not None
    assert result.loop_count == 4
    assert budget.loop_count == 4
    assert budget.loop_hard_limit_reached
    assert AVRAE_LOOP_LIMIT == 10_000
    assert TEST_HARD_LOOP_LIMIT == 20_000


@pytest.mark.asyncio
async def test_counter_reset_result_available_in_draconic(tmp_path):
    ctx = ContextData(character={"name": "Hero"}, vars=VarSources())
    result = await MockExecutor().run(
        'character().create_cc("Uses", maxVal="5", initial_value="2")\nr=character().cc("Uses").reset()\nreturn [r.new_value, r.old_value, r.delta]',
        ctx,
        _resolver(tmp_path),
    )
    assert result.error is None
    assert result.value == [5, 2, "+3"]
