from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from dataclasses import dataclass, field
from functools import partial
from os.path import abspath
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Tuple, cast

import httpx

from avrae_ls.config import AvraeLSConfig, ContextProfile, VarSources
from avrae_ls.runtime.cvars import derive_character_cvars

log = logging.getLogger(__name__)
_SKIP_GVAR = object()
GVAR_VALUE_KEY = "value"
GVAR_SCRIPT_WRITABLE_KEY = "scriptWritable"
GVAR_SOURCE_PATH_KEY = "sourcePath"


class _GVarRecord(dict[str, Any]):
    """A normalized record whose source path is already canonical."""

    def copy(self) -> _GVarRecord:
        record = _GVarRecord(self)
        record[GVAR_VALUE_KEY] = _fast_clone(self[GVAR_VALUE_KEY])
        return record


@dataclass(frozen=True)
class _GVarSource:
    path: Path
    content: str | OSError | UnicodeError | RuntimeError


def _read_gvar_source(path: Path, *, cached_contents: dict[Path, _GVarSource] | None = None) -> _GVarSource:
    canonical_path = path
    try:
        canonical_path = path.resolve()
        if cached_contents is not None and canonical_path in cached_contents:
            return cached_contents[canonical_path]
        return _GVarSource(canonical_path, canonical_path.read_text())
    except (OSError, UnicodeError, RuntimeError) as exc:
        return _GVarSource(canonical_path, exc.with_traceback(None))


def make_gvar_record(value: Any, *, script_writable: bool = False, source_path: Path | None = None) -> _GVarRecord:
    record = _GVarRecord({GVAR_VALUE_KEY: value, GVAR_SCRIPT_WRITABLE_KEY: bool(script_writable)})
    if source_path is not None:
        record[GVAR_SOURCE_PATH_KEY] = str(source_path.resolve())
    return record


_SILENT_GVAR_FAILURE = make_gvar_record(None)


def gvar_value(entry: Any) -> Any:
    if isinstance(entry, dict) and GVAR_VALUE_KEY in entry:
        return entry.get(GVAR_VALUE_KEY)
    return entry


def gvar_script_writable(entry: Any) -> bool:
    if isinstance(entry, dict) and GVAR_VALUE_KEY in entry:
        return bool(entry.get(GVAR_SCRIPT_WRITABLE_KEY, False))
    return False


def gvar_source_path(entry: Any) -> Path | None:
    if not isinstance(entry, dict):
        return None
    raw_path = entry.get(GVAR_SOURCE_PATH_KEY)
    if not isinstance(raw_path, str) or not raw_path:
        return None
    return Path(raw_path)


def normalize_gvar_entry(
    key: Any,
    value: Any,
    *,
    relative_to: Path | None = None,
    source_label: Path | None = None,
    load_source: Callable[[Path], _GVarSource] = _read_gvar_source,
) -> Dict[str, Any] | object:
    if isinstance(value, _GVarRecord):
        return value.copy()
    if isinstance(value, dict):
        script_writable = bool(value.get(GVAR_SCRIPT_WRITABLE_KEY, False))
        file_path = value.get("filePath")
        if file_path is None:
            file_path = value.get("path")
        if file_path is not None:
            if not isinstance(file_path, str) or not file_path.strip():
                log.warning("Invalid gvar file path for '%s' in %s; expected a non-empty string.", key, source_label)
                return _SKIP_GVAR
            gvar_path = Path(file_path)
            if not gvar_path.is_absolute() and relative_to is not None:
                gvar_path = relative_to / gvar_path
            source = load_source(gvar_path)
            if isinstance(source.content, FileNotFoundError):
                log.warning("Gvar content file not found for '%s': %s", key, gvar_path)
                return _SKIP_GVAR
            if not isinstance(source.content, str):
                log.warning("Failed to read gvar content file for '%s' (%s): %s", key, gvar_path, source.content)
                return _SKIP_GVAR
            record = make_gvar_record(source.content, script_writable=script_writable)
            record[GVAR_SOURCE_PATH_KEY] = str(source.path)
            return record
        if GVAR_VALUE_KEY in value or GVAR_SCRIPT_WRITABLE_KEY in value:
            return make_gvar_record(
                value.get(GVAR_VALUE_KEY),
                script_writable=script_writable,
                source_path=gvar_source_path(value),
            )
    return make_gvar_record(value, script_writable=False)


def normalize_gvars(
    gvars: Dict[str, Any] | None,
    *,
    relative_to: Path | None = None,
    source_label: Path | None = None,
    load_source: Callable[[Path], _GVarSource] = _read_gvar_source,
) -> Dict[str, Dict[str, Any]]:
    normalized: dict[str, Dict[str, Any]] = {}
    for key, value in (gvars or {}).items():
        parsed = normalize_gvar_entry(
            key, value, relative_to=relative_to, source_label=source_label, load_source=load_source
        )
        if parsed is _SKIP_GVAR:
            continue
        normalized[str(key)] = cast(Dict[str, Any], parsed)
    return normalized


def gvar_values_snapshot(gvars: Dict[str, Any] | None) -> Dict[str, Any]:
    return {str(key): gvar_value(value) for key, value in (gvars or {}).items()}


@dataclass
class ContextData:
    ctx: Dict[str, Any] = field(default_factory=dict)
    combat: Dict[str, Any] = field(default_factory=dict)
    character: Dict[str, Any] = field(default_factory=dict)
    vars: VarSources = field(default_factory=VarSources)
    time: float | None = None

    def initial_names(self) -> Dict[str, Any]:
        names = dict(self.vars.uvars)
        if self.character:
            names.update(self.character.get("cvars") or {})
            names.update(derive_character_cvars(self.character))
        return names


@dataclass(frozen=True)
class _BaselineCacheEntry:
    context: ContextData
    sources: set[Path]


class ContextBuilder:
    def __init__(self, config: AvraeLSConfig):
        self._config = config
        self.remote_gvars = RemoteGVarCache(config)
        self._baseline_cache: dict[str, _BaselineCacheEntry] = {}
        self._manifest_signature: Tuple[tuple[str, int, int], ...] | None = None
        self._gvar_sources: dict[Path, _GVarSource] = {}
        self._gvar_contents: dict[Path, _GVarSource] = {}
        self._source_aliases: dict[Path, set[Path]] = {}

    def create_resolver(self, context: ContextData) -> GVarResolver:
        resolver = GVarResolver(self._config, self.remote_gvars)
        resolver.seed(context.vars.gvars)
        return resolver

    def build(self, profile_name: str | None = None) -> ContextData:
        baseline = self.build_baseline(profile_name)
        return self.build_from_baseline(baseline)

    def build_baseline(self, profile_name: str | None = None) -> ContextData:
        started = time.perf_counter()
        profile = self._select_profile(profile_name)
        cache_key = profile.name
        var_file_sig = self._var_file_signature()
        if var_file_sig != self._manifest_signature:
            self._manifest_signature = var_file_sig
            self._baseline_cache.clear()
            self._gvar_sources.clear()
            self._gvar_contents.clear()
            self._source_aliases.clear()
        cached = self._baseline_cache.get(cache_key)
        if cached is not None:
            return cached.context

        # Clone profile payload once; per-run contexts are cloned from this baseline.
        profile_character = _fast_clone(profile.character)
        profile_combat = _fast_clone(profile.combat)
        profile_ctx = _fast_clone(profile.ctx)

        combat = self._ensure_me_combatant(profile_combat, profile_character, profile_ctx.get("author"))
        sources: set[Path] = set()
        load_source = partial(self._load_gvar_source, dependencies=sources)
        merged_vars = self._load_var_files(load_source).merge(profile.vars)
        merged_vars.gvars = normalize_gvars(
            merged_vars.gvars,
            relative_to=self._config.workspace_root,
            source_label=self._config.workspace_root,
            load_source=load_source,
        )
        baseline = ContextData(
            ctx=profile_ctx,
            combat=combat,
            character=profile_character,
            vars=merged_vars,
            time=profile.time,
        )
        self._baseline_cache[cache_key] = _BaselineCacheEntry(context=baseline, sources=sources)
        log.debug(
            "Context baseline built for profile '%s' in %.2fms",
            profile.name,
            (time.perf_counter() - started) * 1000,
        )
        return baseline

    def build_from_baseline(
        self,
        baseline: ContextData | None = None,
        profile_name: str | None = None,
    ) -> ContextData:
        started = time.perf_counter()
        if baseline is None:
            baseline = self.build_baseline(profile_name)
        vars_copy = VarSources(
            uvars=dict(baseline.vars.uvars),
            svars=dict(baseline.vars.svars),
            gvars={
                key: value.copy() if isinstance(value, _GVarRecord) else value
                for key, value in baseline.vars.gvars.items()
            },
        )
        ctx_data = ContextData(
            ctx=_fast_clone(baseline.ctx),
            combat=_fast_clone(baseline.combat),
            character=_fast_clone(baseline.character),
            vars=vars_copy,
            time=baseline.time,
        )
        log.debug("Context clone built in %.2fms", (time.perf_counter() - started) * 1000)
        return ctx_data

    def _select_profile(self, profile_name: str | None) -> ContextProfile:
        if profile_name and profile_name in self._config.profiles:
            return self._config.profiles[profile_name]
        if self._config.default_profile in self._config.profiles:
            return self._config.profiles[self._config.default_profile]
        return next(iter(self._config.profiles.values()))

    def invalidate_var_file(self, path: Path) -> bool:
        absolute_path = abspath(path)
        if not any(absolute_path == abspath(var_file) for var_file in self._config.var_files):
            return False
        self._manifest_signature = None
        return True

    def invalidate_gvar_source(self, path: Path) -> bool:
        if not path.is_absolute():
            path = Path.cwd() / path
        source = self._gvar_sources.get(path)
        canonical_paths = {path} if source is None else {path, source.path}
        affected: set[Path] = set()
        for canonical_path in canonical_paths:
            affected.update(self._source_aliases.pop(canonical_path, set()))
            self._gvar_contents.pop(canonical_path, None)
        if not affected:
            return False

        for configured_path in affected:
            del self._gvar_sources[configured_path]
        self._baseline_cache = {
            name: entry for name, entry in self._baseline_cache.items() if entry.sources.isdisjoint(affected)
        }
        return True

    def _load_gvar_source(self, path: Path, *, dependencies: set[Path]) -> _GVarSource:
        if not path.is_absolute():
            path = Path.cwd() / path
        dependencies.add(path)
        source = self._gvar_sources.get(path)
        if source is None:
            source = _read_gvar_source(path, cached_contents=self._gvar_contents)
            self._gvar_sources[path] = source
            self._gvar_contents[source.path] = source
            self._source_aliases.setdefault(source.path, set()).add(path)
        return source

    def _load_var_files(self, load_source: Callable[[Path], _GVarSource]) -> VarSources:
        merged = VarSources()
        for path in self._config.var_files:
            data = _read_json_file(path)
            if data is None:
                continue
            parsed = VarSources.from_data(data, source=f"var file {path}")
            parsed.gvars = normalize_gvars(
                parsed.gvars, relative_to=path.parent, source_label=path, load_source=load_source
            )
            merged = merged.merge(parsed)
        return merged

    def _var_file_signature(self) -> Tuple[tuple[str, int, int], ...]:
        sig: list[tuple[str, int, int]] = []
        for path in self._config.var_files:
            try:
                stat = path.stat()
                sig.append((str(path), stat.st_mtime_ns, stat.st_size))
            except OSError:
                sig.append((str(path), -1, -1))
        return tuple(sig)

    def _ensure_me_combatant(
        self,
        profile_combat: Dict[str, Any],
        character: Dict[str, Any],
        ctx_author: Dict[str, Any] | None,
    ) -> Dict[str, Any]:
        combat = dict(profile_combat or {})
        combatants = list(combat.get("combatants") or [])
        me = combat.get("me")
        author_id = (ctx_author or {}).get("id")

        def _matches_author(combatant: Dict[str, Any]) -> bool:
            try:
                return author_id is not None and str(combatant.get("controller")) == str(author_id)
            except Exception:
                return False

        def _same_combatant(lhs: Dict[str, Any], rhs: Dict[str, Any]) -> bool:
            lhs_id = lhs.get("id")
            rhs_id = rhs.get("id")
            if lhs_id is None or rhs_id is None:
                return False
            return str(lhs_id) == str(rhs_id)

        # Use an existing combatant controlled by the author if me is missing.
        if me is None:
            for existing in combatants:
                if _matches_author(existing):
                    me = existing
                    break

        # If still missing, synthesize a combatant from the character sheet.
        if me is None and character:
            me = {
                "name": character.get("name", "Player"),
                "id": "cmb_player",
                "controller": author_id,
                "group": None,
                "race": character.get("race"),
                "monster_name": None,
                "is_hidden": False,
                "init": character.get("stats", {}).get("dexterity", 10),
                "initmod": 0,
                "type": "combatant",
                "note": "Mock combatant for preview",
                "effects": [],
                "stats": character.get("stats") or {},
                "levels": character.get("levels") or character.get("class_levels") or {},
                "skills": character.get("skills") or {},
                "saves": character.get("saves") or {},
                "resistances": character.get("resistances") or {},
                "spellbook": character.get("spellbook") or {},
                "attacks": character.get("attacks") or [],
                "max_hp": character.get("max_hp"),
                "hp": character.get("hp"),
                "temp_hp": character.get("temp_hp"),
                "ac": character.get("ac"),
                "creature_type": character.get("creature_type"),
            }

        if me is not None:
            combat["me"] = me
            if not any((c is me) or _same_combatant(c, me) for c in combatants) and not any(
                _matches_author(c) for c in combatants
            ):
                combatants.insert(0, me)
            combat["combatants"] = combatants
            if "current" not in combat or combat.get("current") is None:
                combat["current"] = me
        else:
            combat["combatants"] = combatants

        return combat


class RemoteGVarCache:
    """Workspace-owned successful responses. Local values and writes never enter this cache."""

    def __init__(self, config: AvraeLSConfig):
        self._config = config
        self._records: dict[str, _GVarRecord] = {}
        self._generation = 0
        self._pending: dict[str, asyncio.Task[None]] = {}
        self._limit = asyncio.Semaphore(5)

    def clear(self) -> None:
        self._generation += 1
        self._records.clear()
        self._pending.clear()

    def get(self, key: str) -> dict[str, Any] | None:
        record = self._records.get(key)
        return record.copy() if record is not None else None

    def _request_target(self, key: str) -> tuple[str, dict[str, str]]:
        base_url = self._config.service.base_url.rstrip("/")
        return f"{base_url}/customizations/gvars/{key}", {"Authorization": str(self._config.service.token)}

    def _store(self, key: str, response: httpx.Response, generation: int) -> None:
        if generation != self._generation:
            return
        if response.status_code != 200:
            if not self._config.silent_gvar_fetch:
                log.warning("GVAR fetch returned %s for %s", response.status_code, key)
            return
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("value") is None:
            if not self._config.silent_gvar_fetch:
                log.error("GVAR %s payload missing value", key)
            return
        self._records[key] = make_gvar_record(payload["value"], script_writable=bool(payload.get("script_writable")))

    def fetch_blocking(self, key: str) -> None:
        if key in self._records or not self._config.enable_gvar_fetch or not self._config.service.token:
            return
        url, headers = self._request_target(key)
        generation = self._generation
        try:
            with httpx.Client(timeout=5) as client:
                self._store(key, client.get(url, headers=headers), generation)
        except Exception as exc:
            if not self._config.silent_gvar_fetch:
                log.error("GVAR fetch failed for %s: %s", key, exc)

    async def _fetch(self, key: str, client: httpx.AsyncClient, generation: int) -> None:
        try:
            async with self._limit:
                if generation != self._generation or key in self._records:
                    return
                url, headers = self._request_target(key)
                self._store(key, await client.get(url, headers=headers), generation)
        except Exception as exc:
            if not self._config.silent_gvar_fetch:
                log.error("GVAR fetch failed for %s: %s", key, exc)
        finally:
            if generation == self._generation:
                self._pending.pop(key, None)

    async def fetch_many(self, keys: list[str]) -> None:
        if not self._config.enable_gvar_fetch or not self._config.service.token:
            return
        missing = [key for key in keys if key not in self._records]
        if missing:
            # The batch owns its HTTP client even if the requesting document is closed.
            await asyncio.shield(self._batch(missing, self._generation))

    async def _batch(self, keys: list[str], generation: int) -> None:
        if generation != self._generation:
            return
        waiting = [self._pending[key] for key in keys if key in self._pending]
        new = [key for key in keys if key not in self._pending and key not in self._records]
        if new:
            async with httpx.AsyncClient(timeout=5) as client:
                if generation != self._generation:
                    return
                for key in new:
                    if key not in self._pending and key not in self._records:
                        self._pending[key] = asyncio.create_task(self._fetch(key, client, generation))
                    if key in self._pending:
                        waiting.append(self._pending[key])
                await asyncio.gather(*waiting)
                return
        await asyncio.gather(*waiting)


class GVarResolver:
    """A single execution or editor view over shared remote data."""

    def __init__(self, config: AvraeLSConfig, remote: RemoteGVarCache | None = None):
        self._config = config
        self._remote = remote or RemoteGVarCache(config)
        self._cache: Dict[str, Any] = {}

    def reset(self, gvars: Dict[str, Any] | None = None) -> None:
        self.load_snapshot(gvars)

    def seed(self, gvars: Dict[str, Any] | None = None) -> None:
        """Merge provided gvars into the cache without dropping fetched values."""
        if not gvars:
            return
        for k, v in gvars.items():
            normalized = normalize_gvar_entry(
                k, v, relative_to=self._config.workspace_root, source_label=self._config.workspace_root
            )
            if normalized is _SKIP_GVAR:
                continue
            self._cache[str(k)] = normalized if isinstance(v, _GVarRecord) else copy.deepcopy(normalized)

    def get_local(self, key: str) -> Any:
        return gvar_value(self._cache.get(str(key)))

    def discard(self, key: str) -> None:
        self._cache.pop(key, None)

    def get_record(self, key: str) -> Dict[str, Any] | None:
        entry = self._cache.get(str(key))
        if entry is None:
            return None
        normalized = normalize_gvar_entry(
            key,
            entry,
            relative_to=self._config.workspace_root,
            source_label=self._config.workspace_root,
        )
        if normalized is _SKIP_GVAR:
            return None
        return cast(Dict[str, Any], normalized)

    def is_script_writable(self, key: str) -> bool:
        return gvar_script_writable(self._cache.get(str(key)))

    def set_value(self, key: str, value: Any, *, script_writable: bool | None = None) -> Dict[str, Any]:
        record = self.get_record(key) or make_gvar_record(None, script_writable=False)
        record[GVAR_VALUE_KEY] = value
        if script_writable is not None:
            record[GVAR_SCRIPT_WRITABLE_KEY] = bool(script_writable)
        self._cache[str(key)] = record
        return record

    def _resolve(self, key: str) -> bool:
        # A local override may have arrived while the HTTP request was pending.
        if key not in self._cache:
            record = self._remote.get(key)
            if record is not None:
                self._cache[key] = record
            elif self._config.silent_gvar_fetch:
                self._cache[key] = _SILENT_GVAR_FAILURE
        return key in self._cache

    async def ensure(self, key: str) -> bool:
        return (await self.ensure_many([str(key)]))[str(key)]

    async def ensure_many(self, keys: Iterable[str]) -> Dict[str, bool]:
        unique = dict.fromkeys(map(str, keys))
        for key in unique:
            if self._cache.get(key) is _SILENT_GVAR_FAILURE:
                self.discard(key)
        missing = [key for key in unique if key not in self._cache]
        if missing:
            await self._remote.fetch_many(missing)
        return {key: self._resolve(key) for key in unique}

    def ensure_blocking(self, key: str) -> bool:
        key = str(key)
        if key not in self._cache:
            self._remote.fetch_blocking(key)
        return self._resolve(key)

    def snapshot(self) -> Dict[str, Any]:
        return {
            str(key): value.copy() if isinstance(value, dict) else make_gvar_record(value, script_writable=False)
            for key, value in self._cache.items()
        }

    def value_snapshot(self) -> Dict[str, Any]:
        return gvar_values_snapshot(self._cache)

    def load_snapshot(self, gvars: Dict[str, Any] | None = None) -> None:
        self._cache = {}
        if gvars:
            self.seed(gvars)

    async def refresh(self, seed: Dict[str, Any] | None = None, keys: Iterable[str] | None = None) -> Dict[str, Any]:
        self._remote.clear()
        self.reset(seed)
        if keys:
            await self.ensure_many(keys)
        return self.snapshot()


def _read_json_file(path: Path) -> Dict[str, Any] | None:
    try:
        text = path.read_text()
    except FileNotFoundError:
        log.debug("Var file not found: %s", path)
        return None
    except OSError as exc:
        log.warning("Failed to read var file %s: %s", path, exc)
        return None

    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        log.warning("Failed to parse var file %s: %s", path, exc)
        return None


def _fast_clone(value: Any) -> Any:
    """Clone nested container primitives faster than copy.deepcopy for context payloads."""
    if isinstance(value, (str, int, float, bool, type(None), bytes)):
        return value
    if type(value) is dict:
        return {k: _fast_clone(v) for k, v in value.items()}
    if type(value) is list:
        return [_fast_clone(v) for v in value]
    if type(value) is tuple:
        return tuple(_fast_clone(v) for v in value)
    if type(value) is set:
        return {_fast_clone(v) for v in value}
    return copy.deepcopy(value)
