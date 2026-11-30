# AI Agent State — `stateType: 6`, the `sys-agents` component and the Mcp task (type 24)

> An **AiAgent** state runs an AI agent when the instance enters it. The agent may call tools, returns
> structured output into instance data, and its decision picks one of the state's **automatic**
> transitions. **Experimental** (vnext #1105, #1197; vnext-meta features `aiAgentState`, `mcpTask`,
> `agentRunsFunction`). Version gate: **runtime ≥ 0.0.107 and schema package ≥ 0.0.62**. Below either,
> do not scaffold it: older schemas reject `stateType: 6`, `agent`, transition `description`, task type
> `"24"` and the `sys-agents` flow, and older runtimes have no agent step.

The instance stays Busy while the agent runs, exactly as for an `onEntry` task. Use an agent for a
judgement over unstructured input (classify a message, extract fields from free text, draft a reply)
that a rule cannot express. A decision a rule **can** express stays a rule: it is cheaper, deterministic
and testable.

## 1. Pieces

| Piece | Where | What it is |
|---|---|---|
| `sys-agents` component | `{componentsRoot}/{paths.agents}/…/{key}.json`, schema `agent-definition.schema.json` | Reusable agent: provider profile name, instructions, inline tools, memory, output schema, policy, audit (§2) |
| State `agent` block | on a `stateType: 6` state of a workflow | Which agent, the prompt, where the output lands, how the next transition is chosen (§3) |
| Transition `description` | any transition | Optional "when" text the model reads for a candidate; never evaluated as a rule |
| Mcp task, type `"24"` | `{paths.tasks}`, schema `task-definition.schema.json` | Calls one operation of a remote MCP server (§6); also the binding of a `kind: 3` tool |

**Workspace setup.** The template on npm (`@burgan-tech/vnext-template` 0.0.8) has no `paths.agents`;
the template's master does. Add `"agents": "Agents"` under `paths` and `"agents": []` under `exports`
in `vnext.config.json`, and create the folder. An older `validate.js` does not walk `Agents/`, so
check an agent file against `node_modules/@burgan-tech/vnext-schema/schemas/agent-definition.schema.json`
by hand until the template is updated. Publish order: tasks → **agents** → workflows (an agent refers
to tasks, a workflow refers to the agent).

## 2. The `sys-agents` component

```jsonc
{
  "key": "triage-agent", "flow": "sys-agents", "flowVersion": "1.0.0", "version": "1.0.0",
  "domain": "core", "tags": ["support"],
  "attributes": {
    "provider": "bank-llm",                       // a profile name (AiAgent:Providers:bank-llm) — never an endpoint or key
    "instructions": { "text": "You classify customer messages." },
    "model": { "temperature": 0, "maxOutputTokens": 1024 },
    "tools": [
      { "kind": 1, "name": "get_customer", "description": "Customer by id.",
        "parameters": { "type": "object", "properties": { "customerId": { "type": "string" } }, "required": ["customerId"] },
        "binding": { "task": { "key": "get-customer", "domain": "core", "flow": "sys-tasks", "version": "1.0.0" } } },
      { "kind": 2, "name": "days_since", "description": "Days since an ISO date.",
        "parameters": { "type": "object", "properties": { "date": { "type": "string" } }, "required": ["date"] },
        "binding": { "code": { "location": "dynamicExpresso", "encoding": "NAT",
                               "code": "(now - DateTime.Parse(args.date)).TotalDays" } } },
      { "kind": 3, "binding": { "task": { "key": "crm-mcp", "domain": "core", "flow": "sys-tasks", "version": "1.0.0" },
                                "allow": ["search_customer"], "prefix": "crm_" } }
    ],
    "memory": { "mode": "state", "storage": "local", "maxMessages": 40, "retentionDays": 30 },
    "output": { "schema": { "type": "object", "properties": { "category": { "type": "string" } }, "required": ["category"] } },
    "policy": { "maxIterations": 6, "maxToolCalls": 10, "maxTokens": 30000, "timeoutSeconds": 60,
                "retry": { "maxAttempts": 2, "backoffMs": 500, "on": ["429", "5xx", "timeout"] },
                "onProviderError": "fallback" },
    "audit": { "transcript": "none", "persistToolResults": true }
  }
}
```

| Field | Notes |
|---|---|
| `provider` | Profile name configured per environment by operations (§8). `local` is the deterministic, network-free profile for tests and local runs. |
| `runtime` | only `maf` (default). |
| `instructions` | The system prompt: `text`, or a file inlined at package time (`location` + `code`, `encoding` `B64`/`NAT`). Never a template over instance data. |
| `model` | `temperature`, `maxOutputTokens`, `topP` — sampling only; the model name lives in the provider profile. |
| `tools[]` | Inline tools (table below). Names must be unique across the agent (MCP names after the prefix). |
| `memory` | `mode`: `none` (every entry starts clean) · `state` (per instance and state) · `flow` (per instance, shared by the flow's agent states) · `key` (across instances, keyed by the rendered `memory.key` — required with `key`, forbidden otherwise). `storage`: `local` (the runtime stores the messages, trimmed to `maxMessages`) or `provider` (only the provider's conversation id is kept). `retentionDays`, `resetOn` (`agentVersionChange` default, `instructionsChange`). |
| `output.schema` | JSON schema with root `"type": "object"`. In `model` decision mode the runtime adds a required `decision` enum and a `reason`. |
| `policy` | Budgets: `maxIterations`, `maxToolCalls` (0 disables tools), `maxTokens`, `timeoutSeconds`, `toolTimeoutSeconds`, `resultMaxChars`, `maxEntries` (state entries before `decision.onExhausted`), `retry` (`maxAttempts` 1–5, `backoffMs`, `on` ⊂ `429`/`5xx`/`timeout`), `onProviderError` (`fallback` default, or `fault` → the transition fails and the error boundary decides). All capped by the environment ceilings. |
| `audit` | `transcript` (`none` / `summary` / `full`), `persistToolResults`, `redact` (JSON paths masked before anything is kept). |

**Tool kinds**

| `kind` | Runs | Required | Notes |
|---|---|---|---|
| `1` task | an existing `sys-tasks` component through the task engine | `name`, `description`, `parameters`, `binding.task` | The arguments become the task's body; reshape them with an `IMapping` (`binding.mapping`) **or** declarative `binding.input` / `binding.output` blocks — not both. A tool **never writes instance data**. Each call writes an `InstanceTasks` journal row. A FanOut task cannot be a tool; a `sync: true` SubProcess task is how a tool starts a child flow. |
| `2` script | `binding.code`: `location: "dynamicExpresso"` + `encoding: "NAT"` expression over `args`, `data` (read-only latest data) and `now`; or a C# `IToolHandler` (`.csx`) | `name`, `description`, `parameters`, `binding.code` | The return value is serialized for the model. |
| `3` mcp | an Mcp task (type 24): the runtime lists the server's tools and calls them through the task engine | `binding.task`, non-empty `binding.allow` | Only names in `allow` are exposed, prefixed by `prefix`; `discoveryCacheMinutes` (default 10). Name collisions are skipped and logged (30010). `name` / `description` / `parameters` are not used. |

Per-tool `timeoutSeconds`, `resultMaxChars` and `roles` (caller roles that may see the tool; empty =
every caller) are optional. `IToolHandler`:

```csharp
public class DaysSinceTool : ScriptBase, IToolHandler
{
    public Task<object?> Handler(JsonElement args, ScriptContext context)
        => Task.FromResult<object?>((DateTime.UtcNow - DateTime.Parse(args.GetProperty("date").GetString()!)).TotalDays);
}
```

**Publish rules (runtime `AgentComponentValidator`)** — besides the schema: `provider` and
`instructions` required; `runtime` must be `maf`; `output.schema` and every tool `parameters` must be
`type: object`; tool names `^[a-zA-Z0-9_-]{1,64}$` and unique (MCP: prefix + name); a task tool needs
`binding.task` and not both `mapping` and blocks; a script tool needs decodable `binding.code`
(a `dynamicExpresso` expression has a length limit); an MCP tool needs `binding.task` and a non-empty
`allow`; policy values positive and within the environment ceilings (`retry.maxAttempts` 1–5);
memory `key` only with mode `key`; **`requiresApproval: true` is rejected** (§9). Task references are
**not** resolved at publish — an unresolvable task fails the tool call at run time.

## 3. The state `agent` block

```jsonc
{
  "key": "classifying", "stateType": 6, "subType": 5, "versionStrategy": "Major",
  "labels": [{ "language": "en-US", "label": "Classifying" }],
  "agent": {
    "agent": { "key": "triage-agent", "domain": "core", "flow": "sys-agents", "version": "1.0.0" },
    "prompt": { "template": "<message>{{ data.message }}</message>" },
    "output": { "path": "$.triage" },
    "memory": { "mode": "flow" },                 // overlays the component's memory
    "tools": { "exclude": ["days_since"] },
    "decision": {
      "mode": "model",                            // model (default) | rules | script
      "fallback": "classify-failed",              // required
      "onExhausted": "too-many",
      "hints": { "is-question": "The customer asks for information." }
    },
    "policy": { "maxEntries": 2 }                 // narrows only
  },
  "transitions": [
    { "key": "is-question",     "target": "answered",  "triggerType": 1, "versionStrategy": "Minor", "labels": [...] },
    { "key": "is-fraud",        "target": "escalated", "triggerType": 1, "versionStrategy": "Minor", "labels": [...],
      "description": "The customer reports fraud." },
    { "key": "classify-failed", "target": "failed",    "triggerType": 1, "versionStrategy": "Minor", "labels": [...] },
    { "key": "too-many",        "target": "exhausted", "triggerType": 1, "versionStrategy": "Minor", "labels": [...] }
  ]
}
```

- `subType` must be `0` (None) or `5` (Busy); no `subFlow`. An `agent` block on any other state type is
  a publish error.
- `prompt` (required) is one of: `template` with `{{ data.* }}` (latest data), `{{ body.* }}`
  (transition payload), `{{ instance.id }}`, `{{ instance.key }}`, `{{ state }}` (strings render as-is,
  other values as JSON); a C# `IAgentPromptMapping` (`location` + `code`, `Task<string>
  Handler(ScriptContext)`); or `location: "dynamicExpresso"` + `encoding: "NAT"` — an expression whose
  string result is the prompt (variables `data`, `input`, camelCase `instance`, `now`, `user`,
  `context`; `declarative-task-mappings.md` § Dynamic Expresso). Wrap untrusted text in tags
  (`<message>…</message>`) so the model reads it as data.
- `output.path` (required, `$.`-prefixed) receives the structured output **plus** a `$agent` summary (§5).
- `memory`, `tools.exclude` and `policy` adjust the component per state; `policy` can only **lower**
  budgets.

## 4. Candidates and the decision

**Candidates** = the state's own automatic transitions (`triggerType: 1`) **without a rule**, minus the
reserved exits (`fallback`, `onApprovalRequest`, `onExhausted`) and `decision.exclude`. An automatic
transition **with** a rule is never a candidate and keeps its rule (mixed mode). Shared transitions are
never candidates.

The model sees only `{ key, when }` per candidate, never the target. "When" text, first found wins:
`hintsMapping` result → `decision.hints` → transition `description` → first label → key. Write a
`description` (or a hint) for every candidate — a label or a key is a poor instruction.

| `mode` | Who decides | Publish rule |
|---|---|---|
| `model` (default) | The model: its output gains a required `decision` enum of candidate keys and a `reason` | **at least two candidates** (else use `rules`) |
| `script` | `decision.mapping`: a C# `IAgentDecisionMapping` (`Task<string?> Handler(AgentRunOutcome outcome, IReadOnlyList<AgentCandidate> candidates, ScriptContext context)`) or a `dynamicExpresso` expression with extra variables `outcome`, `candidates`. Returns a candidate key; `null` or a non-candidate → fallback | `decision.mapping` required |
| `rules` | The transitions' own rules over the data the agent wrote; the agent only produces data | **no candidates** — every non-reserved automatic transition carries a rule (or is excluded) |

`hintsMapping` is C# only (`IAgentDecisionHintMapping`, returns `IDictionary<string, string>` keyed by
transition key).

**Reserved exits** — every one must be an automatic transition of the state **without** a rule
(publish error otherwise):

- `fallback` (**required**): taken when the run fails, times out, exceeds a budget, returns a decision
  that is not a candidate, or finds no free slot in the bulkhead (`AiAgent:MaxConcurrentRuns`). There is
  no silent default. With `policy.onProviderError: "fault"` a provider failure fails the transition
  instead, and the error boundary decides.
- `onExhausted`: taken without a provider call once the state was entered more than
  `policy.maxEntries` times — the loop guard for "re-classify after the customer answers".
- `onApprovalRequest`: reserved for tool approval, which this runtime rejects at publish (§9).

A `DefaultAutoTransition` (`triggerKind: 10`) on an AiAgent state may only be the `fallback` — it would
otherwise fire whenever no agent ran.

**Without an in-hop decision nothing the agent decides fires.** The agent step runs at pipeline order 65
and leaves its decision for the automatic-transition step (80) of the same hop. `updateData` does not run
the agent (the self-target profile skips order 65), so an `updateData` on an AiAgent state takes no
candidate and no fallback. Rule-bearing transitions and candidates are evaluated in their usual order,
reserved exits last; a failed run whose decision is a reserved exit is taken alone.

## 5. Output, `$agent` and persistence

`output.path` gets the structured output and `$agent`: `runId`, `status`, `decision`, `decisionSource`,
`reason`, `stopReason`, `iterations`, `attempts`, `toolCalls[{name, ok, durationMs}]`, `usage`,
`session{scope, resumed}`. Every run rewrites every `$agent` field with a non-null value (`""`, `[]`,
`session.scope: "none"`). In `rules` mode `$agent.decision` is `""` (the winner is chosen after the
write; it lands on the decision row). A run that produced no output (failed, fallback, exhausted) leaves
the output keys of an earlier run in place — read `$agent.status` / `$agent.runId` before trusting them.
Rules and later scripts read `$agent` (there is no `ScriptContext.Agent`).

Put the output under its own key and describe it in the **master schema** (and protect it with
`x-roles` / `x-masking` like any other field — `field-protection.md`), because it is ordinary instance
data that every reader of the instance sees.

The runtime journals one `InstanceAgentRuns` row per state entry, one `InstanceAgentToolCalls` row per
tool call, one `InstanceAgentDecisions` row per run and an `AgentSessions` row per memory scope
(encrypted, expires `retentionDays` after its last write). They cascade with the instance and are not
read by instance GET/list or the state function. The rows are **not** atomic with the data write: a crash
after the provider call and before the commit loses them and leaves the instance Busy (stranded-Busy
recovery applies).

## 6. Mcp task (type `"24"`)

Calls one operation of a remote MCP server over streamable HTTP, **in-process on the orchestration
host** (no Execution hop). Usable standalone (`onEntries`, `onExits`, functions) and as the binding of a
`kind: 3` tool (the runtime then drives `listTools` / `callTool` itself).

```jsonc
{
  "key": "crm-mcp", "flow": "sys-tasks", "flowVersion": "1.0.0", "version": "1.0.0", "domain": "core", "tags": ["crm"],
  "attributes": {
    "type": "24",
    "config": {
      "transport": "http",
      "endpoint": "https://crm-mcp.internal/mcp",
      "auth": { "header": "Authorization", "scheme": "Bearer", "secretRef": "vault/workflow-secret/CRM_MCP_TOKEN" },
      "headers": { "X-Tenant": { "secretRef": "CRM_TENANT" } },
      "operation": "callTool",        // callTool | listTools | readResource | listResources | getPrompt | listPrompts
      "tool": "search_customer",      // callTool; readResource → "uri"; getPrompt → "prompt"
      "arguments": { "q": "x" },      // static; an input mapping replaces them (task.SetArguments)
      "timeoutSeconds": 20            // 1..120, default 20
    }
  }
}
```

| Rule | Where it bites |
|---|---|
| `transport` is `http` only; `endpoint` is an absolute http(s) URL (required) | schema + publish |
| The endpoint host must be in `Mcp:AllowedHosts` (`*` allows any; **empty denies all**) | publish and every call (403) |
| Credentials only through `secretRef` (`auth.secretRef`, every `headers.{name}.secretRef`); a plain-text header value is a publish error | schema + publish |
| `readResource` needs `uri`, `getPrompt` needs `prompt`; `callTool` without `tool` fails the call (400) | schema / call |

`secretRef` forms: `store/bundle/key` reads the Dapr secret store; anything else reads configuration
(`/` mapped to `:`). Result: `callTool` → the tool's `structuredContent`, else `{ "text": … }` of its
text blocks; a tool reporting `isError` fails the task with **422**; list operations → arrays
(`listTools` → `[{ name, description, inputSchema }]`). Timeout → **408**, transport failure → **502**,
unresolvable secret → **500**, MCP not available on the host → **503**. Input and output follow the
standard `IMapping` contract (or declarative blocks, `declarative-task-mappings.md`). Give the calling
state an error boundary for the codes it can handle.

## 7. Read and try surfaces

- `GET {domain}/workflows/{wf}/instances/{id}/functions/agent-runs` — runs newest first with their
  decision; `?state=`, `?skip=`, `?take=` (≤ 100); `?runId=` returns one run with its tool calls.
  Metadata only: prompts, outputs, tool payloads, transcripts and sessions are never served. Errors
  `Instance:100054` (404, run not found), `Instance:100055` (400, bad `runId`). No role gate of its own
  (like `tasks`) — the gateway decides who reaches it.
- `POST {domain}/definitions/agents/{key}/dry-run` — runs the agent once on sample data: no instance,
  no journal, no session, **stub tools**. Body: `{ "domain", "key", "version"?, "prompt", "data"?,
  "candidates"?: [{ key, when, whenSource }], "headers"? }`; `prompt` may use `{{ data.* }}` over `data`.
  Allowed only for callers holding a role in `AiAgent:DryRun:Roles` (empty disables it →
  `Agent:100004`, 403). An invalid agent → `Agent:100005`; unknown agent → `Agent:100001`; a provider
  profile the host does not know → `Agent:100002`.

## 8. Host configuration (ask operations — not a domain file)

```jsonc
"AiAgent": {
  "Providers": {
    "bank-llm": { "Kind": "openai-compatible", "Endpoint": "https://llm.internal/v1", "Model": "…",
                  "ApiKeySecretRef": "vault/workflow-secret/LLM_KEY", "StructuredOutput": "jsonSchema" },
    "local":    { "Kind": "local", "Model": "local" }
  },
  "MaxRunSeconds": 120, "MaxIterations": 12, "MaxToolCalls": 20, "MaxTokens": 100000,
  "MaxConcurrentRuns": 32, "SessionSweepIntervalMinutes": 60, "DryRun": { "Roles": [] }
},
"Mcp": { "AllowedHosts": ["crm-mcp.internal"] }
```

A domain names a profile; the profile (endpoint, model, key) is environment configuration. The ceilings
cap every `policy`. A host without the agents module answers every run with its fallback and every MCP
call with 503. The `local` provider calls every offered tool once with schema-derived arguments, then
answers with an object built from the output schema (`const` → `default` → first `enum` → empty) — a
`model`-mode decision therefore resolves to the **first** candidate. That makes integration tests
deterministic: order the transitions so the first candidate is the path the test expects, or use
`script` mode with a data field (vnext-example `ai-agent-lab-script`).

Spans `Agent.Run/{state}` (+ one `gen_ai` span per model call), logs **30001–30014** (30012
`McpCallFailed`), task-engine spans per kind-1/kind-3 tool call (`observability.md`).

## 9. Schema 0.0.62 vs runtime — what the schema accepts that this runtime does not run

vnext-schema 0.0.62 already carries the fields of the agent "phase 2" work (vnext #1198: tool approval,
agent teams, prompt seeding, memory compaction). That PR was merged into the branch of #1197 **after**
#1197 had been merged, so it never reached vnext master: the runtime model has none of these members.
Until a runtime ships them:

| Field (valid in schema 0.0.62) | Runtime behaviour |
|---|---|
| tool `requiresApproval: true` | **publish error** ("Tool approval (requiresApproval) is not available yet") |
| `decision.onApprovalRequest` | accepted as a reserved exit, but no tool can request approval — it never fires |
| state `agent.mode` (`sequential` / `concurrent` / `handoff`) and `agent.agents[]` (teams) | not read — only the lead `agent` runs |
| `agent.prompt.messages` (seed messages), `agent.prompt.context` (labelled data blocks) | not read |
| `memory.compaction: "summarize"` | not read — sessions are trimmed |

Do not scaffold these fields; flag them in review. The vnext docs page `docs/domain/ai-agent-state.md`
still says vnext-schema does not know `stateType: 6` — stale since schema 0.0.62.

## 10. Known limits

- The prompt reads instance data **as stored**: `x-masking` is **not** applied to what the model sees.
  Do not template protected fields into a prompt unless sending them to the provider is approved.
- Tool calls carry no `Idempotency-Key` header yet — a side-effecting kind-1 tool can repeat on a
  provider retry. Prefer read-only tools; keep writes in ordinary transition tasks after the decision.
- Tool-call rows do not link to their `InstanceTasks` row; the journal key `agent:{runId}:{tool}:{callId}`
  correlates them.
- `ScriptContext.Agent` does not exist; scripts and rules read `$agent` from data.

## 11. Design checklist

1. A rule cannot express the decision (else: no agent).
2. Provider profile name agreed with operations per environment; `local` for tests.
3. Output schema minimal, every field the flow reads is `required`, stored under its own `output.path`
   and declared (and protected) in the master schema.
4. Decision mode chosen: `model` with ≥ 2 described candidates, `script`, or `rules`.
5. `fallback` routes to a state a person or a retry can recover from; `policy.maxEntries` +
   `onExhausted` on any loop back into the state.
6. Tools read-only where possible; a side-effecting tool justified and idempotent on the target side.
7. MCP: host in `Mcp:AllowedHosts`, credentials only via `secretRef`, minimal `allow` list.
8. No protected field in the prompt; `audit.transcript` / `persistToolResults` / `redact` decided.
9. Tests on the `local` provider (deterministic) cover every candidate, the fallback and `onExhausted`.

## Sources

- Runtime `vnext` master @ `c79ba65` (2026-12-01, milestone v0.0.107): `docs/domain/ai-agent-state.md`,
  `docs/runtime/mcp-task.md`; `src/BBT.Workflow.Domain/Definitions/Agents/{Agent,AgentSettings,AgentStateBinding}.cs`,
  `src/BBT.Workflow.Domain/Scripting/Contracts/IAgentMappings.cs`,
  `src/BBT.Workflow.Application/Definitions/Validators/AgentComponentValidator.cs`,
  `src/BBT.Workflow.Domain/Definitions/Validators/WorkflowValidator.cs` (`ValidateAiAgentStates`),
  `src/BBT.Workflow.Application/Agents/AgentDryRunAppService.cs`
- vnext-meta `unreleased/ai-agent-state.json` (features `aiAgentState`, `mcpTask`, `agentRunsFunction`, experimental)
- vnext handoffs `docs/integration/vnext-ai-toolkit/ai-agent-state.md`, `docs/integration/vnext-template/ai-agent-state.md`
- vnext-schema 0.0.62: `agent-definition.schema.json`, `workflow-definition.schema.json`
  (`#/definitions/agentStateBinding`, `agentDecision`, `agentPrompt`), `task-definition.schema.json` (type `"24"`)
- vnext-example `core/Workflows/ai-agent-lab/` (model, rules and script decision flows),
  `core/Agents/ai-agent-lab/ai-triage-agent.json`
- PRs: vnext #1197 (merged to master), #1198 (merged into #1197's branch only — not on master), issue #1105;
  vnext-template #16 (`paths.agents`, not yet on npm)
