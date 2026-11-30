---
name: component-agent
description: Use when the user wants an AI agent in a vNext flow — a sys-agents component (provider profile, instructions, inline task/script/MCP tools, memory, output schema, policy) and the AiAgent state (stateType 6) that runs it and lets it pick the next automatic transition. Fetches agent-definition.schema.json first, gates on runtime 0.0.107 / schema 0.0.62 (experimental), and scaffolds the component, its tools and the state's decision.
---

# Component Agent

An **agent** (`sys-agents`) is a reusable AI agent: a provider profile, instructions, inline tools,
memory, an output schema and a budget. An **AiAgent state** (`stateType: 6`) runs it when the instance
enters the state, merges its structured output into instance data, and lets its decision pick one of the
state's automatic transitions. Contract, publish rules and limits: `references/concepts/ai-agent-state.md`
— read it before writing anything.

## Version gate (mandatory, first)

Read `runtimeVersion` and `schemaVersion` from `vnext.config.json`. The feature is **experimental** and
needs **runtime ≥ 0.0.107 and schema ≥ 0.0.62**. Below either, say so and stop: older schemas reject the
`sys-agents` flow, `stateType: 6`, transition `description` and task type `"24"`, and older runtimes have
no agent step. Offer a version bump through `/vnext-ai-toolkit:vnext-update` instead.

Then ask the one question that decides whether an agent is right: **can a rule decide this?** A decision a
rule can express (amount thresholds, enum fields, flags) stays an automatic transition with a `rule` — cheaper,
deterministic, testable. An agent is for judgement over unstructured input (classify a message, extract
fields from free text or a document, draft a reply).

## Canonical schema-first (mandatory pre-step)

> **Before asking about tools, memory or policy, load `agent-definition.schema.json` for the workspace's
> `schemaVersion`.** Tool kinds, memory modes, policy members and required fields live there — never
> hardcode them.

```
1. Read vnext.config.json → schemaVersion, runtimeVersion, domain, paths.agents, paths.tasks
2. Load node_modules/@burgan-tech/vnext-schema/schemas/agent-definition.schema.json
   (missing → `npm install`; version/fallback rules → references/concepts/component-schemas.md)
   and, for the state, workflow-definition.schema.json #/definitions/agentStateBinding / agentDecision
3. Parse: attributes.required, definitions.agentTool (kind enum + per-kind required),
   agentMemory, agentPolicy, output.schema
4. Drive AskUserQuestion options + skeleton from these schemas.
```

Schema 0.0.62 also describes fields this runtime does **not** run — tool `requiresApproval`,
`decision.onApprovalRequest`, team `mode` / `agents[]`, `prompt.messages` / `prompt.context`,
`memory.compaction` (`ai-agent-state.md` §9). Never offer them.

## Steps

### 1. Resolve paths

`paths.agents` (and `exports.agents`) are missing in workspaces made from the npm template (≤ 0.0.8).
If absent, propose adding `"agents": "Agents"` to `paths` and `"agents": []` to `exports` in
`vnext.config.json` and wait for a yes. Target: `{componentsRoot}/{paths.agents}/{group}/{agent-key}.json`
(`group` = the workflow folder name for a flow-specific agent, else a meaningful grouping).

### 2. Purpose and output

Ask, in prose:
- **What does the agent decide or produce?** One sentence.
- **Which fields must it return?** → `output.schema` (root `type: object`; every field the flow reads is
  `required`; prefer `enum` for categories). Keep it minimal — it is merged into instance data under the
  state's `output.path`, and the master schema must declare (and, for personal data, protect) it.

### 3. Provider and instructions

- `provider`: the **profile name** operations configure per environment (`AiAgent:Providers:<name>`).
  Never an endpoint, model name or key. Use `local` for tests and local runs (deterministic, no network).
  If nobody has named the profile yet, write `local` and list "provider profile per environment" as an
  open item for operations.
- `instructions.text`: the system prompt — role, rules, what not to do. No instance data in it (that goes
  in the state's prompt). A long prompt may live in a file (`instructions.location` + `code`, inlined at
  package time).
- `model`: sampling only (`temperature` — 0 for classification, `maxOutputTokens`, `topP`).

### 4. Tools (optional)

Ask whether the agent needs to look something up. For each tool pick the kind (enum from the schema):

| Kind | When | Scaffold |
|---|---|---|
| `1` task | reuse an existing `sys-tasks` component (HTTP lookup, GetInstance) | `name`, `description` (the model chooses by it), `parameters` (object schema), `binding.task`; shape the call with declarative `binding.input` / `binding.output` blocks (`declarative-task-mappings.md`) **or** an `IMapping` `.csx` — not both |
| `2` script | a pure computation | `binding.code` = `{ "location": "dynamicExpresso", "encoding": "NAT", "code": "<expression over args, data, now>" }`, or a C# `IToolHandler` `.csx` (`Task<object?> Handler(JsonElement args, ScriptContext context)`) |
| `3` mcp | expose some tools of a remote MCP server | an Mcp task (type `"24"`, create it with `component-task`) in `binding.task`, a **minimal** `binding.allow` list, optional `prefix` |

Rules: tool names `^[a-zA-Z0-9_-]{1,64}$`, unique across the agent (MCP: prefix + name). A tool never
writes instance data. Prefer **read-only** tools — tool calls carry no `Idempotency-Key` yet and approval
is not available, so a side effect (transfer, create) belongs in a transition task after the decision.
A FanOut task cannot be a tool. Optional per tool: `timeoutSeconds`, `resultMaxChars`, `roles` (callers
that may see the tool).

### 5. Memory, policy, audit

- `memory.mode`: `none` (default choice for one-shot classification), `state`, `flow` (several agent
  states share the conversation), `key` (shared across instances — needs `memory.key`; ask why).
  `storage: local` unless the provider keeps sessions. `maxMessages`, `retentionDays`.
- `policy` (required by the schema): `maxIterations`, `maxToolCalls` (0 = no tools), `maxTokens`,
  `timeoutSeconds`, `retry` (`maxAttempts` 1–5, `on` 429/5xx/timeout), `onProviderError`
  (`fallback` — take the state's fallback; `fault` — fail the transition and let the error boundary decide).
  Keep values under the environment ceilings (`AiAgent:Max*`; publish rejects values above them).
- `audit`: `transcript` (`none` by default for personal data), `persistToolResults`, `redact` paths.

### 6. Generate the agent JSON

Full envelope: `key` (= filename), `flow: "sys-agents"`, `flowVersion`, `version`, `domain`, `tags`
(min 1), `attributes`. Mirror vnext-example `core/Agents/ai-agent-lab/ai-triage-agent.json` and the
example in `ai-agent-state.md` §2.

### 7. Wire the AiAgent state

Hand the state to `workflow-scaffold` (or edit the workflow directly when it exists):

- `stateType: 6`, `subType` 0 or 5, no `subFlow`.
- `agent.agent` = `{ key, domain, flow: "sys-agents", version }`; `agent.prompt.template` with
  `{{ data.* }}` / `{{ body.* }}` placeholders, untrusted text wrapped in tags (`<message>…</message>`),
  **no** `x-masking` / `x-encryption` / `x-roles` fields unless sending them to the provider is approved
  (masking is not applied to the prompt). A C# `IAgentPromptMapping` or a `dynamicExpresso` expression
  are the alternatives.
- `agent.output.path` (e.g. `$.triage`) — declare it in the master schema.
- `agent.decision`: `mode` `model` (default, ≥ 2 candidates), `script` (`decision.mapping`: an
  `IAgentDecisionMapping` `.csx` or an expression over `outcome` / `candidates`), or `rules` (every
  non-reserved automatic transition carries a rule). `fallback` is **required**. On any loop back into the
  state add `policy.maxEntries` + `onExhausted`.
- Candidates = the state's **rule-less automatic transitions** (`triggerType: 1`) minus reserved exits and
  `decision.exclude`; give each a `description` (or a `decision.hints` entry) — the model reads that, never
  the target. Reserved exits are rule-less automatic transitions too. A `triggerKind: 10` default may only
  be the fallback.

### 8. Validate and test

- `npm run validate`. A `validate.js` from the npm template (≤ 0.0.8) does not walk `Agents/` — check the
  agent file against `agent-definition.schema.json` yourself (Ajv draft-07) and say that you did.
- Hand failures to `validate-and-fix`.
- Publish order: tasks → agents → workflows (`scripts/cluster-publish.mjs` follows it when `paths.agents`
  is set).
- Tests: run on the `local` provider — it calls every offered tool once and answers with the first
  `enum` value, so a `model` decision resolves to the **first** candidate. Cover each candidate (order the
  transitions or use `script` mode with a data field), the fallback and `onExhausted`
  (`integration-test` skill). Inspect runs with `GET …/instances/{id}/functions/agent-runs`; try an agent
  on sample data with `POST {domain}/definitions/agents/{key}/dry-run` (callers in `AiAgent:DryRun:Roles`).

## Notes

- Ask operations for: the provider profile per environment, `Mcp:AllowedHosts` entries for every MCP
  host, `AiAgent:DryRun:Roles`, and the ceilings if a budget must exceed the defaults.
- The agent's decision is input, not authorization: a sensitive step after it needs its own rule,
  human step or role gate (`security-review-checklist.md` §4.x).
- Experimental feature: expect field changes between runtime releases; re-read the schema on every bump.
