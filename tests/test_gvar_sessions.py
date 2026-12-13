import ast
import asyncio
from pathlib import Path

import httpx
import pytest
from lsprotocol import types
from pygls.workspace import Workspace

from avrae_ls.config import ContextProfile, VarSources
from avrae_ls.lsp.server import (
    AvraeLanguageServer,
    _prefetch_modules,
    _publish_diagnostics,
    refresh_gvars,
    run_alias,
)
from avrae_ls.runtime.runtime import _ensure_literal_gvars
from avrae_ls.testing.alias_tests import parse_alias_tests, run_alias_tests

URI = "file:///session.alias"


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    server = AvraeLanguageServer()
    server.load_workspace(tmp_path)
    server.protocol._workspace = Workspace(None, sync_kind=types.TextDocumentSyncKind.Incremental)
    server.state.config.enable_gvar_fetch = True
    server.state.config.service.token = "token"
    monkeypatch.setattr(server, "text_document_publish_diagnostics", lambda params: None)
    return server


def _document(server: AvraeLanguageServer, text: str, version: int = 1):
    server.workspace.put_text_document(types.TextDocumentItem(uri=URI, language_id="avrae", version=version, text=text))


def _resolver(server: AvraeLanguageServer):
    builder = server.state.context_builder
    return builder.create_resolver(builder.build())


@pytest.mark.asyncio
async def test_overlapping_profiles_and_diagnostics(server, monkeypatch):
    config = server.state.config
    config.profiles["default"].vars.gvars["local"] = "default"
    config.profiles["other"] = ContextProfile(name="other", vars=VarSources(gvars={"local": "other"}))
    started, release = asyncio.Event(), asyncio.Event()

    async def get(self, url, **kwargs):
        started.set()
        await release.wait()
        return httpx.Response(200, json={"value": "remote"})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    _document(server, 'echo {{get_gvar("local")}}')
    payload = {"profile": "other", "text": 'echo {{get_gvar("remote")}} {{get_gvar("local")}}'}
    pending = asyncio.create_task(run_alias(server, payload))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await _publish_diagnostics(server, URI)
        assert (await run_alias(server, {"text": 'echo {{get_gvar("local")}}'}))["command"] == "echo default"
    finally:
        release.set()
    assert (await pending)["command"] == "echo remote other"


@pytest.mark.asyncio
async def test_edits_previews_and_module_prefetch_share_successes(server, monkeypatch):
    calls = []
    both_started = asyncio.Event()

    async def get(self, url, **kwargs):
        calls.append(url.rsplit("/", 1)[-1])
        if len(calls) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), 2)
        return httpx.Response(200, json={"value": "answer = 42"})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    text = 'echo <drac2>using(lib="a")</drac2>{{get_gvar("b")}}'
    for version in range(1, 5):
        _document(server, text + " " * version, version)
        await asyncio.gather(_publish_diagnostics(server, URI), _prefetch_modules(server, text))
    for _ in range(2):
        assert (await run_alias(server, {"text": text}))["command"] == "echo answer = 42"
    assert sorted(calls) == ["a", "b"]
    await refresh_gvars(server, {"keys": ["a"]})
    assert calls.count("a") == 2
    await _publish_diagnostics(server, URI)
    assert calls.count("b") == 2


@pytest.mark.asyncio
async def test_cancelling_first_of_ten_waiters_preserves_shared_request(server, monkeypatch):
    calls = 0
    started, release = asyncio.Event(), asyncio.Event()

    async def get(self, url, **kwargs):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return httpx.Response(200, json={"value": "ok"})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    tasks = [asyncio.create_task(_resolver(server).ensure("same")) for _ in range(10)]
    await asyncio.wait_for(started.wait(), 2)
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    release.set()
    assert all(await asyncio.gather(*tasks[1:]))
    assert calls == 1


@pytest.mark.asyncio
async def test_refresh_during_fetch_ignores_previous_generation(server, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def get(self, url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return httpx.Response(200, json={"value": "stale"})
        return httpx.Response(200, json={"value": "fresh"})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    pending = asyncio.create_task(server.state.module_resolver.ensure("key"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(refresh_gvars(server, {"keys": ["key"]}), 2)
    finally:
        release.set()
    await pending
    resolver = _resolver(server)
    assert await resolver.ensure("key")
    assert resolver.get_local("key") == server.state.module_resolver.get_local("key") == "fresh"
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("silent", [False, True])
async def test_failed_requests_retry_and_local_overrides_win(server, monkeypatch, silent):
    server.state.config.silent_gvar_fetch = silent
    calls = 0

    async def get(self, url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadError("offline")
        return httpx.Response(200, json={"value": "remote", "script_writable": True})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    resolver = _resolver(server)
    assert await resolver.ensure("id") is silent
    assert await resolver.ensure("id")
    assert resolver.is_script_writable("id")
    resolver.set_value("id", "changed")
    other = _resolver(server)
    assert other.ensure_blocking("id")
    assert other.get_local("id") == "remote"
    override = _resolver(server)
    override.seed({"id": "local"})
    assert await override.ensure("id")
    assert override.get_local("id") == "local"
    assert calls == 2


@pytest.mark.asyncio
async def test_workspace_concurrency_limit_and_reachable_dependencies(server, monkeypatch):
    calls = []
    active = peak = 0

    async def get(self, url, **kwargs):
        nonlocal active, peak
        key = url.rsplit("/", 1)[-1]
        calls.append(key)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        values = {"a": 'using(b="b")', "b": 'using(a="a")', "data": 'get_gvar("unreachable")'}
        return httpx.Response(200, json={"value": values.get(key, "ok")})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    await asyncio.gather(*(_resolver(server).ensure(str(i)) for i in range(10)))
    assert peak == 5
    resolver = _resolver(server)
    resolver.seed({"unused": 'using(x="unreachable")'})
    await _ensure_literal_gvars(ast.parse('using(a="a")\nget_gvar("data")'), resolver)
    assert sorted(calls[10:]) == ["a", "b", "data"]


@pytest.mark.asyncio
async def test_suite_reuses_only_original_remote_values(server, tmp_path, monkeypatch):
    calls = 0

    async def get(self, url, **kwargs):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"value": "original", "script_writable": True})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    (tmp_path / "write.alias").write_text('echo <drac2>set_gvar("key", "modified")</drac2>{{get_gvar("key")}}')
    (tmp_path / "read.alias").write_text('echo {{get_gvar("key")}}')
    suite = tmp_path / "suite.alias-test"
    suite.write_text("!write\n---\nmodified\n\n!read\n---\noriginal\n")
    results = await run_alias_tests(parse_alias_tests(suite), server.state.context_builder, server.state.executor)
    assert [case.actual for case in results] == ["modified", "original"]
    assert calls == 1


@pytest.mark.asyncio
async def test_dynamic_lookup_populates_cache_and_workspace_reload_clears_it(server, monkeypatch):
    calls = 0

    def get(self, url, **kwargs):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"value": f"result {calls}"})

    monkeypatch.setattr(httpx.Client, "get", get)
    text = 'echo <drac2>address = "dynamic"\nreturn get_gvar(address)</drac2>'
    assert (await run_alias(server, {"text": text}))["command"] == "echo result 1"
    resolver = _resolver(server)
    assert await resolver.ensure("dynamic")
    assert resolver.get_local("dynamic") == "result 1"
    server.load_workspace(server.workspace_root)
    server.state.config.enable_gvar_fetch = True
    server.state.config.service.token = "token"
    assert (await run_alias(server, {"text": text}))["command"] == "echo result 2"
    assert calls == 2
