# Configuration

The language server reads a workspace-level `.avraels.json` file to shape diagnostics, hover/completion context, and gvar fetching. The file is optional; defaults are provided if absent.

## Full `.avraels.json` example (all options)

```json
{
  "enableGvarFetch": true,
  "avraeService": {
    "baseUrl": "https://api.avrae.io",
    "token": "YOUR_AVRAE_TOKEN"
  },
  "diagnostics": {
    "semanticLevel": "warning",
    "runtimeLevel": "error"
  },
  "testing": {
    "logInstructionCounts": false,
    "logLoopCounts": false
  },
  "varFiles": [
    ".avrae-vars.json",
    "profiles/gm-vars.json"
  ],
  "profiles": {
    "default": {
      "description": "Everyday adventuring profile for Aelar.",
      "time": 1735689600.5,
      "ctx": {
        "guild": { "id": 123456789012345678, "name": "Fabled Realms" },
        "channel": {
          "id": 234567890123456789,
          "name": "tavern-rp",
          "topic": "Adventuring party chat",
          "category": { "id": 9876543210, "name": "Adventures" },
          "parent": null
        },
        "author": {
          "id": 345678901234567890,
          "name": "AelarW",
          "discriminator": "0420",
          "display_name": "Aelar Wyn",
          "roles": [{ "id": 4567, "name": "DM" }, { "id": 4568, "name": "Player" }]
        },
        "prefix": "!",
        "alias": "hunter",
        "message_id": 456789012345678901
      },
      "combat": {
        "name": "Goblin Ambush",
        "round_num": 2,
        "turn_num": 15,
        "me": "cmb_aelar"
      },
      "character": {
        "name": "Aelar Wyn",
        "race": "Half-Elf",
        "stats": { "strength": 16, "dexterity": 14, "constitution": 15, "intelligence": 10, "wisdom": 12, "charisma": 13, "prof_bonus": 3 },
        "levels": { "Fighter": 3, "Rogue": 2 },
        "attacks": [{ "name": "Longsword", "verb": "swings", "activation_type": 1, "raw": { "name": "Longsword", "bonus": "+7", "damage": "1d8+4 slashing" } }],
        "spellbook": { "dc": 14, "sab": 6, "caster_level": 5, "slots": { "1": 4, "2": 2 }, "max_slots": { "1": 4, "2": 2 }, "spells": [{ "name": "Cure Wounds", "prepared": true }] },
        "skills": { "perception": { "value": 5, "prof": 1, "bonus": 0, "adv": null } },
        "saves": { "dex": 4 },
        "resistances": { "resist": [], "vuln": [], "immune": [], "neutral": [] },
        "consumables": { "Hit Dice": { "name": "Hit Dice", "value": 5, "max": 5, "reset_on": "long" } },
        "cvars": { "favorite_enemy": "goblinoids", "fighting_style": "defense", "role": "scout" },
        "coinpurse": { "gp": 47, "sp": 12, "cp": 34 },
        "max_hp": 44,
        "hp": 38,
        "temp_hp": 3,
        "ac": 17,
        "passive_perception": 15,
        "speed": 30
      },
      "vars": {
        "uvars": { "party": ["Aelar", "Kerris", "Mythe"], "favored_enemy": "goblins" },
        "svars": { "campaign": "Emerald Enclave" }
      }
    },
    "gm": {
      "description": "DM view with admin vars and different alias prefix.",
      "ctx": { "prefix": ";" },
      "character": { "cvars": { "role": "dm" } }
    }
  },
  "defaultProfile": "default"
}
```

### Included fields
- `enableGvarFetch`: Opt-in to fetch gvars from Avrae using `avraeService.token` when diagnostics/commands encounter `get_gvar`. When disabled, only locally provided gvars are used.
- `avraeService.baseUrl` / `token`: Host and bearer token for gvar fetches.
- `diagnostics.semanticLevel` / `runtimeLevel`: How LSP diagnostics are reported (`error`, `warning`, `information`, `hint`).
- `testing.logInstructionCounts`: When true, `--run-tests` prints the instruction count for every alias and gvar test. Tests always enforce Avrae's 100,000-instruction limit; test execution uses a 200,000-instruction safety cap so over-limit failures can report useful usage.
- `testing.logLoopCounts`: When true, `--run-tests` prints the loop count for every alias and gvar test. Tests always enforce Avrae's 10,000-loop compatibility limit; test execution uses a 20,000-loop safety cap so over-limit failures can report useful usage.
- `varFiles`: Additional JSON files merged into `vars` for the active profile; workspace-relative unless absolute. Each file uses the same shape as `vars` below. For `gvars`, values can be inline strings, `{ "value": "..." }`, or `{ "filePath": "..." }` / `{ "path": "..." }` to load content from another file (relative to the var file). Add `"scriptWritable": true` to either object form to allow `set_gvar(...)` in the mock runtime.
- `profiles`: Named context profiles. Each profile can override `ctx`, `combat`, `character`, `vars`, and optionally `description` and `time`. `time`'s value replaces the output of `time()` (float)
- `defaultProfile`: Which profile is selected when the server starts.

### Var file example
Place additional vars in any file referenced by `varFiles`. Local gvars here override remote fetches:

```json
{
  "uvars": { "patron": "The Raven Queen" },
  "svars": {},
  "gvars": {
    "xyz789": "answer = 12",
    "abc123": { "filePath": "gvars/abc123.drac2", "scriptWritable": true },
    "inlineWritable": { "value": "answer = 99", "scriptWritable": true }
  }
}
```

## GVAR caching

Diagnostics, module navigation, and previews share successful remote lookups for the workspace session. Editing, saving, running a preview, or changing profiles preserves the cache. Local files and profile overrides take precedence. Failed lookups can retry on the next request.

Use **Refresh GVARs** after changing a remote value. Reloading workspace configuration or restarting the server also clears cached responses. Mock writes stay within one alias execution or test case, including its imported modules. CLI tests share remote responses only for the current invocation.

## Commands
- `avrae.runAlias`: Execute the active alias with the current profile.
- `avrae.reloadConfig`: Reload `.avraels.json` and rebuild the mock context.
- `avrae.refreshGvars`: Clear the gvar cache and optionally prefetch gvars. Payload example:
  ```json
  { "profile": "default", "keys": ["abc123", "xyz789"] }
  ```
  When `enableGvarFetch` is true and a token is set, the keys are fetched from Avrae; otherwise only locally configured gvars are cached.

## Defaults
When no profiles are defined, the built-in `default` profile is fully populated with realistic sample `ctx`, `combat`, `character`, and vars to make hover/completion/runtime features work out of the box.

### Migrating cvars

Custom cvars belong in `profiles.<name>.character.cvars`. Move cvars from var files or `profiles.<name>.vars.cvars` there; removed entries are ignored with a warning. In test metadata, use `character.cvars` instead of `vars.cvars`. Built-in cvars such as `hp` come from character properties such as `max_hp`.
