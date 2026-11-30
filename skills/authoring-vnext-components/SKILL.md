---
name: authoring-vnext-components
description: >-
  Create, edit, and validate vNext workflow domain components (Schemas, Workflows,
  Tasks, Views, Functions, Extensions) in a @burgan-tech/vnext-template project.
  Use whenever the user wants to add or change a component JSON file under the
  domain directory, asks about the required component fields (key/version/domain/
  flow/flowVersion/tags/attributes), or hits schema-validation errors from
  `npm run validate`.
---

# Authoring vNext components

This repo is a **@burgan-tech/vnext-template** project: a single *domain* made of
JSON component files that are validated against JSON Schemas shipped in
`@burgan-tech/vnext-schema`. Your job in this skill is to add or modify those
component files so they pass `npm run validate` and build cleanly.

## Project layout

Components live under the domain directory (the placeholder `{{DOMAIN_NAME}}/` in the
template, or the real domain name once `npm run setup <name>` has run). Subfolders
map 1:1 to component types via `paths` in [vnext.config.json](vnext.config.json):

| Folder        | Component type | `flow` value     | Schema file in vnext-schema        |
|---------------|----------------|------------------|------------------------------------|
| `Schemas/`    | schema         | `sys-schemas`    | `schema-definition.schema.json`    |
| `Workflows/`  | workflow       | `sys-flows`      | `workflow-definition.schema.json`  |
| `Tasks/`      | task           | `sys-tasks`      | `task-definition.schema.json`      |
| `Views/`      | view           | `sys-views`      | `view-definition.schema.json`      |
| `Functions/`  | function       | `sys-functions`  | `function-definition.schema.json`  |
| `Extensions/` | extension      | `sys-extensions` | `extension-definition.schema.json` |
| `Mappings/`   | mapping        | `sys-mappings`   | `mapping-definition.schema.json`   |
| `Agents/`     | agent          | `sys-agents`     | `agent-definition.schema.json`     |

`Agents/` (experimental, runtime ≥ 0.0.107 / schema ≥ 0.0.62) needs `paths.agents` and `exports.agents`,
which the npm template (≤ 0.0.8) does not create yet — add them by hand (`references/concepts/ai-agent-state.md` §1).

**Always read the authoritative schema before writing or editing a component.**
They are the source of truth and may change with the schema version pinned in
[package.json](package.json) (`@burgan-tech/vnext-schema`). Find them at:

```
node_modules/@burgan-tech/vnext-schema/schemas/<schema-file>.json
```

If `node_modules` is absent, run `npm install` first, or read the schema via
`npm pack @burgan-tech/vnext-schema && tar -xzf *.tgz`.

This toolkit is aligned to **runtime 0.0.106 / schema 0.0.61**. When the workspace pins older
`runtimeVersion` / `schemaVersion` values in `vnext.config.json`, check a feature's since-version in
`references/runtime-feature-matrix.md` before using it.

## Knowledge access — fetch docs only when needed

Resolve questions in this order; **stop at the first source that answers it**:

1. **This skill + the pinned local schema + existing components.** The
   `node_modules/@burgan-tech/vnext-schema/schemas/*.json` are the **source of truth for
   what `npm run validate` enforces** — always trust them over prose docs when they
   disagree (schema versions drift).
2. **Context7 MCP** (semantic, low token) — only if the above is insufficient. Query the
   docs directly by library ID, no resolve step needed:
   - `/burgan-tech/vnext-docs` — platform/component documentation
   - `/burgan-tech/vnext-example` — a fully built reference domain
   (Context7 may be rate-limited or absent in headless/CI runs — fall back to WebFetch.)
3. **WebFetch** deterministic doc URLs when you know the page:
   - `https://burgan-tech.github.io/vnext-docs/docs/components/{workflow|view|schema|extension|mappings|interfaces}`
   - `https://burgan-tech.github.io/vnext-docs/docs/components/tasks/{http|script|trigger|get-instances|notification|dapr-service|dapr-pubsub|dapr-binding|dapr-http-endpoint|soap}`
   - `https://burgan-tech.github.io/vnext-docs/docs/components/functions/{built-in|custom}`
   - `https://burgan-tech.github.io/vnext-docs/docs/how-to/view-consept/{tasarimci-rehberi|view-yapisi|schema-tanimi|data-akisi}`
   - `https://burgan-tech.github.io/vnext-docs/docs/api-reference/rest-api`
   - `https://burgan-tech.github.io/vnext-docs/sitemap.xml` (full URL list)

**Lazy-load rule:** do **not** re-fetch a page/topic already retrieved earlier in this
conversation — reuse what's in context. Only fetch when the answer isn't already known
from this skill, the schema files, or an earlier fetch this chat. A docs claim that
contradicts the pinned schema does not win — the schema does (note the discrepancy).

## Common envelope (every component)

All component types share the core envelope from `core-schema.schema.json`.
Required top-level fields: `key`, `version`, `domain`, `flow`, `flowVersion`,
`tags`, `attributes`.

Components normally **omit** a `$schema` field (validation maps folder → schema
automatically); only add one if you mirror an existing component that has it.

```jsonc
{
  "key": "my-component",          // pattern ^[a-z0-9-]+$
  "version": "1.0.0",             // ^\d+\.\d+\.\d+(-[a-zA-Z]+\.\d+)?$
  "domain": "<the-project-domain>",// pattern ^[a-z0-9-]+$ (matches vnext.config.json domain)
  "flow": "sys-flows",            // fixed per component type — see table above
  "flowVersion": "1.0.0",
  "tags": ["..."],
  "attributes": { /* type-specific — see below */ }
}
```

- `domain` must match the `domain` in [vnext.config.json](vnext.config.json).
- Keep the JSON filename consistent with `key` — `referenceResolution.schemaValidationRules.enforceFilenameConsistency` is on.
- `allowUnknownProperties` is **false**: do not add fields the schema doesn't define.

### Conventions

- **kebab-case** for all `key`s and file names; **PascalCase** for C# `.csx` class names.
- JSON: **2-space indentation**, double quotes, no trailing commas.
- `version`/`flowVersion` are semver; bump appropriately for breaking vs. non-breaking changes.
- A `.meta` folder may sit next to components — it is ignored by validation; don't put components there.

### Cross-component references

Reference another component with the nested shape (target component's own `flow`):

```json
{ "key": "create-bank-account", "domain": "core", "flow": "sys-tasks", "version": "1.0.0" }
```

With `strictMode` on, every reference must resolve to an existing key+version of the
right type. Workflow `startTransition.target` and each transition `target` must name a
defined state.

## Type-specific `attributes`

Confirm the exact shape against the schema each time; this is the gist:

- **workflow** — required `type`, `states`, `startTransition`, `labels`. `type` is a
  letter (`"S"`, `"F"`, `"P"`, `"C"`, …). Also supports `timeout`, `functions`,
  `features`, `sharedTransitions`, `extensions`, `errorBoundary`, `cancel`, `exit`,
  `updateData`, `schema`, `queryRoles`. States may carry `subType` (6 = human task),
  `interaction.longPoll`, and for `stateType: 4` a `subFlow` with optional `overrides`;
  transitions, `cancel`/`exit`/`updateData` and `timeout` may carry `annotations`
  (see `references/concepts/{human-task,long-poll-interaction,subflow-overrides,transition-pipeline}.md`).
  Transitions have a `triggerType`
  (`0` manual, `1` auto/rule, `2` timer, `3` event); auto transitions must cover every
  branch — mutually exclusive rules, a single always-true rule, or `priority`-ordered overlapping rules
  plus a `triggerKind: 10` default (0.0.102).
  **Domain rule — every workflow MUST declare a master payload schema** at
  `attributes.schema.schema` (a nested reference `{ key, domain, flow: "sys-schemas",
  version }`), even though the JSON schema marks it optional. `npm run validate`
  enforces this. Author the referenced schema component first, and normally point the
  `startTransition.schema` at the same schema so the start payload is validated. A transition
  whose body shape varies may instead declare rule-based `schemas` (runtime ≥ 0.0.105 / schema
  ≥ 0.0.60: `[{ rule?, schema }]`, first match wins, rule-less fallback last, not on auto/timer;
  no match → 400 `Transition:100025` — `references/concepts/transition-pipeline.md` §1.1).
  A transition that touches a resource shared by other instances may carry `resourceLock`
  (`keyExpression` = `ITransitionMapping` returning the key, `action`, `ttlSeconds` > 0,
  `onConflict`): ask what losing the race means — `Abort` (instance faults, `409 Execution:200010`),
  `Reject` (runtime ≥ 0.0.106 / schema ≥ 0.0.61: instance untouched, `409 Execution:200014`, client
  repeats the call) or Abort + an `errorBoundary` rule for `Execution:200010` with a `transition`
  (0.0.106: reroute to a parking state). Never `Retry` on the lock codes (publish error) —
  `references/concepts/resource-lock.md`.
  An **AiAgent** state (`stateType: 6`, runtime ≥ 0.0.107 / schema ≥ 0.0.62, experimental) carries an
  `agent` block (`agent` reference, `prompt`, `output.path`, `decision` with a required `fallback`);
  its rule-less automatic transitions are the model's candidates (give each a `description`) —
  `references/concepts/ai-agent-state.md`, `component-agent` skill.
- **task** — required `type` (string number; schema 0.0.59 validates `"1"`–`"23"`
  (`"22"` ExternalHttp, deprecated; `"23"` Python = a `handler` reference into the domain's Python
  runtime image, runtime ≥ 0.0.103 — never `script`/`executionMode`) — e.g. `"6"`=HTTP, `"7"`=Script, `"15"`=GetInstances, `"18"`=CacheAside,
  `"21"`=FanOut, `"24"`=Mcp (schema 0.0.62, experimental); full catalog and default execution location in `references/concepts/task-types.md`)
  and `config`.
- **view** — required `type` (integer) and `content`; optional `labels`, `display`.
- **function** — required `scope` (enum `D`/`F`/`I`) and `task` (object with
  `order`, `task`, and `mapping` — or declarative `input`/`output` blocks instead, the default on runtime
  0.0.107+ (version gate: `references/concepts/declarative-task-mappings.md` § Version gate); the same holds for every
  workflow task binding); optional `labels`, `roles`. A rule-based `inputSchema` needs a
  rule-less last entry unless unmatched bodies should get `400 Function:800006` (runtime 0.0.105,
  breaking). Slot, view and schema rules can select by role with `await context.Caller.HasRoleAsync("x")`
  (0.0.105, `references/concepts/csx-contracts.md` § Caller roles) — never by parsing `Headers.role`.
- **extension** — required `type` (integer), `scope` (integer), `task`; optional `labels`.
- **schema** — required `schema`; optional `labels`. Since schema 0.0.56 `attributes.type` is the
  schema's **role**, which selects the vocabulary it is validated against: `master` (a flow's master
  schema — the only role that allows `x-indexed`), `transition` (a transition body), `function` (a
  function input), `component` (an embedded view's dataSchema), or absent/`""` (no role vocabulary — last
  resort; prefer one schema per role). The legacy values (`workflow`, `task`, `view`, `headers`, …) are
  rejected by the 0.0.56 package. Per-role keywords: `references/concepts/schema-vocabularies.md`;
  sensitive fields (`x-roles` / `x-masking` / `x-encryption`): `references/concepts/field-protection.md`;
  file fields (`x-storage`): `references/concepts/file-fields.md`. Use the `schema-design` skill.
- **agent** (`sys-agents`, experimental) — required `provider` (a profile name, never an endpoint or
  key), `instructions`, `output.schema` (`type: object`), `policy`; optional `model`, `tools[]`
  (kind 1 task / 2 script / 3 mcp), `memory`, `audit`. Use the `component-agent` skill;
  contract in `references/concepts/ai-agent-state.md`.
- **mapping** (`sys-mappings`) — a reusable C# class shared via `scripts.helpers` / `REF`. Required
  `name` (the C# class name, e.g. `RsaCryptoHelper`), `code`, `encoding`; optional `location`.
  `encoding` is **`B64` or `NAT` only** — a mapping can't be `REF` (it's the ref target). See
  `references/concepts/mappings-and-scripts.md` and the `component-mapping` skill.

## C# scripts (`.csx`) — the `scriptCode` shape

On `runtimeVersion` >= 0.0.107 the default is a declarative block or an inline Dynamic Expresso
expression wherever the site takes one (`references/concepts/declarative-task-mappings.md` § Version gate); a `.csx` is the
fallback there and the only form below 0.0.107. Workflows transform data, evaluate conditions, and compute schedules with C# scripts
kept in a `src/` folder next to the workflow JSON. Every script reference (`mapping`,
`rule`, `timer`) uses the same **`scriptCode`** object:

```json
{ "type": "L", "location": "./src/CreateBankAccountMapping.csx", "code": "<base64>", "encoding": "B64" }
```

- `type`: `"L"` Local (default) or `"G"` Global. `location`: path to the `.csx`.
  `encoding`: `"B64"` (default), `"NAT"`, or `"REF"`. `code`: the encoded script body — **except** when
  `encoding` is `"REF"`, where `code` is a `sys-mappings` reference
  `{ "key", "version", "domain", "flow": "sys-mappings" }` instead of an inline string.
- **`scripts` block (optional)** — any mapping object, and the workflow `attributes.scripts`, may carry
  `{ "helpers": [sys-mappings refs], "allowedAssemblies": ["Newtonsoft.Json", ...] }`. `helpers` makes a
  shared helper's static class callable in the script (e.g. `JsonHelper.Serialize(x)`);
  `allowedAssemblies` whitelists the .NET assemblies the script may use. See
  `references/concepts/mappings-and-scripts.md`.
- **Validation rule (verified):** if `type` is `"L"` *or set explicitly*, `code` is
  **required**. If you **omit `type`**, a `location`-only object validates (`code` may be
  empty). So a freshly hand-authored script is `{ "location": "./src/X.csx" }` — valid,
  but with no runnable code yet.
- **Never hand-edit `code` / manually base64-encode.** The vNext VS Code extension
  encodes the `.csx` into `code` on save. Author the `.csx`; leave `code` to the tool.
  This is why scaffolded `mapping`/`rule`/`timer` objects look "empty" — the logic lives
  in the `.csx`; `code` fills in on first save in the extension.
- Interfaces: mappings implement `IMapping` (`InputHandler`/`OutputHandler` →
  `ScriptResponse`); auto-transition rules implement `IConditionMapping`
  (`Handler` → `bool`); scheduled-transition timers implement `ITimerMapping`
  (`Handler` → `TimerSchedule`). **Class names are PascalCase.** `InputHandler`'s return value
  never stops a task — validate before the task or `throw`. Encrypted fields, file reads, the
  cancellation token and outbound header filling: `references/concepts/csx-contracts.md`.

## Transitions: triggers, rules, and timers

A transition's `triggerType` decides what carries its logic (enum, verified):

| `triggerType` | Meaning | Logic field | Carried by |
|---------------|---------|-------------|-----------|
| `0` | Manual (user fires it) | — (may have a `view`) | user action |
| `1` | Automatic (rule-evaluated) | `rule` | a `.csx` `IConditionMapping` → `bool` |
| `2` | Scheduled (timer) | `timer` | a `.csx` `ITimerMapping` → `TimerSchedule` |
| `3` | Event (external signal) | — | external event |

- **There is no cron string.** A scheduled transition's fire-time is **computed in C#**:
  the `timer` `.csx` returns `TimerSchedule.FromDateTime(...)` (e.g. derived from an
  instance field like `scheduledDate`, with a fallback). The schedule is *not* a JSON
  field on the transition.
- **Auto transitions** must cover every branch: complementary, mutually-exclusive `rule`s, a
  single always-true rule, or overlapping rules ordered by **`priority`** (0.0.102; integer ≥ 1,
  absent = 100, lower first, ties in declaration order — first satisfied wins). `triggerKind: 10`
  ("default auto") makes the `rule` optional and is always evaluated last; it may not carry
  `priority`, and neither may manual/timer/event, shared or start transitions.
- **`rule`/`timer` are `scriptCode`** (see above) — so `{ "location": "./src/X.csx" }`
  validates and the extension fills `code` later. `triggerType` 1/2 transitions must have
  `view: null` (the runtime fires them without user interaction).
- **Don't confuse with timeouts.** A *transition* `timer` is a `scriptCode` (`.csx`). The
  **workflow `timeout`** is declarative:
  `{ "key", "target", "versionStrategy", "timer": { "reset": "N", "duration": "PT30M" }, "annotations"? }`
  (`timer.reset` is required by the schema but not read by the runtime). It does **not**
  validate as a transition `timer`. Always check your pinned schema.

## Workflow

1. Identify the component type and read the matching schema file (and any examples
   already present in the domain folder — mirror existing conventions).
2. Write the JSON into the correct subfolder, filename == `key`. For a workflow,
   author any referenced `.csx` mappings/rules under its `src/` folder, and provide a
   `.http` test file alongside it that exercises start → transitions → state queries.
3. Register exports if the component is meant to be shared cross-domain: add the
   filename to the right array under `exports` in [vnext.config.json](vnext.config.json).
4. Validate: `npm run validate`. It prints clickable `file://path:line` links for
   each failure and a failed-files summary.
5. Fix reported errors against the schema and re-run until clean.
6. If the change is for cross-domain consumption, sanity-check `npm run build:reference`.

## Validation notes

- `npm run validate` checks package structure, `vnext.config.json`, domain dirs,
  JSON syntax, and every component against its schema.
- Errors include a JSON pointer (e.g. `/attributes/states/0/transitions/1`) — use
  it to locate the offending node.
- Common failures: `key`/`domain`/`flow` not matching the `^[a-z0-9-]+$` pattern,
  non-semver `version`, unknown extra properties, missing required `attributes`.
