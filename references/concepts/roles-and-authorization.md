# Roles & Authorization

> **Design rule: roles are opt-in and require explicit user confirmation.** When designing or
> scaffolding a flow, always ask the user first whether roles should be configured at all — they
> add real complexity, especially for vNext newcomers. Default to *no roles* unless the user
> explicitly confirms.

vNext evaluates **role grants** against the caller's resolved role set, the caller's identity
(`act_sub` / `sub`) and the instance's lineage. A grant is `{ "role": "...", "grant": "allow" | "deny" }`
or, since 0.0.99, a combinator `{ "allOf" | "anyOf": [ { "role": "..." }, … ], "grant": … }`. Grants
live on transitions (`roles`), `availableIn` entries, states and the workflow root (`queryRoles`),
custom functions (`roles`), `interaction.longPoll` (`roles`), state aliases, SubFlow overrides and
master-schema properties (`x-roles`). One evaluator (`RoleGrantEvaluator` / `RoleGrantMatcher`)
serves every surface, so the rules below hold everywhere. `grant` values are **lowercase**.
Runtime 0.0.105, schema 0.0.60 (`$Everyone` and the workflow-scoped start `authorize` since 0.0.105;
the leaf-missing `queryRoles` fallback since 0.0.104).

## The decision model since 0.0.95

**`authorize` is the single decision point.** Since runtime 0.0.95 (PR #1027) the runtime itself does
not refuse reads on role grounds: the built-in read functions and the long-poll acknowledge endpoint
carry **no in-process `queryRoles` gate**. Roles still shape *what the caller sees* (visibility
filtering); *whether a request is admitted* is decided by the **Internal Gateway** ("middle tier") in
front of the runtime, which identifies the caller, calls
`GET …/instances/{id}/functions/authorize` and forwards or refuses on the answer.

- A **local runtime without a gateway does not 403** on `state`, `data`, `view`, `schema`, `master`,
  `tasks`, `actions`, `incidents`, `incidents/active`, `data/history` or `POST …/longpoll/ack`. A 200
  there proves nothing about `queryRoles` — ask `authorize` instead (checklist below).
- `PATCH …/transitions/{key}` **never enforced roles** and still does not (by design: `roles` decides
  what to *offer*). It **does** enforce the `availableIn` state gate (`Transition:100021`).
- A direct **custom function call** has had no role gate since 0.0.88 (PR #927): `FunctionAccessPolicy`
  checks scope (D/F/I) only. `function.roles` is evaluated by `authorize?functionKey=` and by the
  discovery surfaces (`/info`, `catalog`).

| Surface | What the runtime still does | Who decides admission |
|---|---|---|
| `state`, `data`, `view`, `schema`, `master` | filters `transitions[]`, state aliases, `x-roles` fields; `CallerScopeHash` in ETag/cache key; no 403 | Gateway → `authorize?queryRoles=true` |
| `tasks`, `actions`, `incidents`, `incidents/active`, `data/history` (0.0.100) | serves the payload (`data/history` with the same field pass as `data`); no 403 | Gateway → `authorize?queryRoles=true` |
| `POST …/longpoll/ack` | resumes the pause; no 403 | Gateway → `authorize?ack=true` |
| `POST …/instances/start` | never checks `startTransition.roles` | Gateway → workflow-scoped `authorize?type=instance` (0.0.105; before that nothing could gate a start by role) |
| `PATCH …/transitions/{key}` | `availableIn` state gate (`Transition:100021`); never a role check | Gateway → `authorize?transitionKey=` |
| custom function call | scope check only (`FunctionScopeNotSatisfied`) | Gateway → `authorize?functionKey=` |
| `functions/file` (0.0.100) | **enforces in process**: `queryRoles` → `403`, then `x-roles` of the field path → `404` (`file-fields.md`) | runtime |
| `human-task` list | **fail-closed** filter on the leaf state's `queryRoles` (`human-task.md`) | runtime (visibility) |
| `permissions` (authorization matrix) | returns the full grant matrix, ungated | — |

## Credential headers

The runtime **validates no token**. Every identity and role value below is **self-asserted** by the
request; the **gateway is the trust boundary** — it must authenticate the caller and own (set or strip)
these headers on every inbound request. The framework (Aether `HeaderCurrentUserResolver`) maps them
onto `ICurrentUser`:

| Header | Runtime meaning | Audit column it fills | Sent to morph-idm | Outbound forwarding (0.0.99+) |
|---|---|---|---|---|
| `act_sub` | **actor** — who performs the action (`ActorUserName`) | `CreatedBy` / `ModifiedBy` (instance, transition) | yes | filled when the task mapping left it absent/empty |
| `sub` | **subject** — the user acted *for* (`UserName`) | `CreatedByBehalfOf` / `ModifiedByBehalfOf` | yes | same |
| `role` | caller role set (comma- or space-separated) | — | **never**; a non-blank `role` header means morph-idm is not called (0.0.97) | only as the caller **sent** it; roles morph-idm resolved are never forwarded |
| `position` | `ICurrentUser.Position` | — | yes | same as `sub` |
| `client_id` | read only by the morph-idm provider | — | yes | same as `sub` |

Same values for a direct customer action; for a backoffice operator acting for a customer they differ
(`act_sub` = operator, `sub` = customer).

> **Always send `act_sub` when starting an instance.** `$InstanceStarter` compares `act_sub` with
> `Instance.CreatedBy`. A start request that carries only `sub` leaves `CreatedBy` empty, and
> `$InstanceStarter` / `$user.$.context.Instance.CreatedBy` can then **never** match for that instance.
> Under morph-idm a caller with neither `act_sub` nor `client_id` also gets an empty role set.

- **Not credential headers.** `x-roles`, `user_reference`, `x-device-id`, `x-token-id` are **not read**
  by the runtime's authorization. They reach only scripts (`context.Headers`) and `$.context.Headers.*`
  grants. Never document them as "role headers".
- **Outbound credential forwarding (0.0.99, #1054).** HTTP, SOAP, Dapr service and Dapr HTTP endpoint
  tasks send the caller's `sub`, `act_sub`, `position`, `client_id` and `role` for every one the mapping
  left absent **or empty**; a non-empty mapping value always wins. Set `role` (or the whole credential) in
  the mapping to call as a service identity. Nothing else of the caller travels.
- **Instance calls: blank means "withhold" (0.0.107, #1310 — breaking).** A SubFlow start and the
  `SubProcess`, `Start`, `DirectTrigger`, `GetInstance`, `GetInstances` and `GetInstanceData` tasks follow
  one rule per credential header (`sub`, `act_sub`, `position`, `client_id`, `role`), same-domain and
  cross-domain alike:

  | The mapping… | The target sees |
  |---|---|
  | set the key to a non-blank value | the mapping's value |
  | set the key to a blank value (`""`, whitespace, `null`) | **nothing** — the caller's value is NOT added |
  | did not set the key | the caller's value (the hop's request header) |

  - **Drop hand-written forwards.** A mapping that copies `sub` / `act_sub` from `context.Headers` into a
    SubFlow input or an instance task's headers is redundant: an absent key is filled from the caller.
  - **To keep the caller's identity away from the target, write `["sub"] = ""`** — omitting the key means
    "use the caller". Before 0.0.107 a blank was refilled from the caller (instance tasks) and a same-domain
    SubFlow child saw only the mapping's headers.
  - **Same-domain SubFlow children now carry the caller's credential** (they did not before 0.0.107). A child
    state with `interaction.longPoll.roles` therefore pauses for the caller's roles unless the parent blanks
    `role` (under morph-idm also the identity headers).
  - **A same-domain call runs as its resolved credential**, not as the pipeline caller: the child row is
    stamped `CreatedBy` = `act_sub`, `CreatedByBehalfOf` = `sub`, so `$InstanceStarter` /
    `$InstanceBehalfOfStarter` and starter-keyed row-security on the child follow the mapping.
  - **Caller source is the hop's request headers only** — trace baggage no longer fills `sub` / `act_sub`. A
    hop with no caller (timer, automatic transition) adds no credential; set it in the mapping if the call
    needs one.
  - **SubFlow `Headers` shape.** `Dictionary<string, string?>`, `ExpandoObject` / `Dictionary<string, object>`
    or a JSON object; anything else (anonymous object, script class, tuple, list) **fails the SubFlow start**
    with `Instance:100023` (before 0.0.107 it was silently ignored). In a trigger task's headers a number or
    boolean is sent as text and an object/array counts as blank — write header values as strings.
  - A cross-domain SubFlow start still also forwards `userId`, `given_name`, `family_name`, `act_uid` and
    `consent_id` from the ambient user; a same-domain one does not (kept on purpose).
- **After a SubFlow (0.0.102, #1141).** The parent's resumed hop runs with the headers of the request
  that settled the child (`Workflow:SubFlow:CarriedHeaders:ApplyToResume`, default `true`) — so the
  parent's onEntry tasks forward the **settling caller's** `sub` / `act_sub` / `role`, not the original
  starter's. `role` is always carried; names containing `authorization` / `token` / `secret` / `cookie` /
  `session` never are. Timer-settled children carry nothing (the resume runs with no caller headers).
  Opt out per environment with `Workflow__SubFlow__CarriedHeaders__ApplyToResume=false`.
- **Audit:** instance GET/list `metadata` carries `createdBy`, `createdByBehalfOf`, `modifiedBy`,
  `modifiedByBehalfOf` (`state-function-response.md` §4).

## Reserved `$` roles (complete catalog)

No other `$` role exists — there is no `$CurrentUser` token; the current actor is implicit. <!-- lint:allow -->
Use these anywhere a `role` is expected, including combinator children.

| Role | Compares | Against | Bound to |
|---|---|---|---|
| `$InstanceStarter` | `act_sub` | `Instance.CreatedBy` | identity |
| `$PreviousUser` | `act_sub` | `CreatedBy` of the last **manual** transition (auto/scheduled/event ignored) | identity |
| `$InstanceBehalfOfStarter` | `sub` | `Instance.CreatedByBehalfOf` | identity |
| `$PreviousBehalfOfUser` | `sub` | `CreatedByBehalfOf` of the last manual transition | identity |
| `$user.$.context.<path>` | `act_sub` | value(s) at the path (`[*]` allowed) | identity |
| `$userBehalfOf.$.context.<path>` | `sub` | value(s) at the path | identity |
| `$role.$.context.<path>` | caller's role set | value(s) at the path | **role** |
| `$Everyone` (0.0.105) | nothing — matches **every** caller, with or without roles, with or without an instance | — | identity (always Yes) |

- **Context namespaces** (`$.context.…`): `Instance` (`Id`, `Key`, `Flow`, `Status`, `CurrentState`,
  `CreatedBy`, `CreatedByBehalfOf`, `ModifiedBy`, `ModifiedByBehalfOf`, `Data.…`), `Transition`
  (`Key`, `From`, `Target`, `TriggerType`), `Workflow`, `Headers`, `QueryParameters`, `RouteValues`.
- **Comparison:** identity values are **ordinal, case-sensitive**; role names (static and `$role.`)
  are case-insensitive.
- **Path spelling:** the literal `$.context.` is **case-sensitive** and must be followed by a
  non-empty path — `$.Context.x`, `$user.$CreatedBy`, `$role.$.context.` are **publish errors**
  (PR #859; since 0.0.99 also for schema `x-roles` and function `roles`).
- **`CreatedBy` is an instance property, not data:** `$user.$.context.Instance.CreatedBy` is right;
  `$user.$.context.Instance.Data.CreatedBy` resolves to nothing and never matches.
- **`$Everyone` (0.0.105, #1196).** `deny $Everyone` refuses everybody (hide a field, close a transition);
  `allow $Everyone` admits everybody, a role-less caller included. Accepted on every role-grant surface and
  as a combinator child. **Refused at publish** in `x-masking.roles` / `x-encryption.roles` (it would exempt
  every caller; also dropped at read time, fail closed) and in `rowSecurity.rules[].roles` (RS-E05).
  Spelling is **ordinal**: `$everyone` / `$EVERYONE` is a publish error ("predefined roles are <!-- lint:allow -->
  case-sensitive, write '$Everyone'"). A static role literally named `$Everyone` now means every caller.
  Needs runtime ≥ 0.0.105 on every pod: an older runtime treats it as a static role nobody holds, so
  `deny $Everyone` would hide nothing from callers with roles.
- **Predefined roles resolve against the grant's own instance.** In a parent-stamped SubFlow override,
  `$InstanceStarter` is the **child's** starter.
- `authorize` forwards headers, query string and route values, so `$.context.Headers.*` grants work
  there; a caller that omits them leaves the namespace empty and the grant cannot match.

```text
$user.$.context.Instance.Data.customer.ownerUserId
$userBehalfOf.$.context.Instance.CreatedByBehalfOf
$role.$.context.Instance.Data.permissions.requiredRole
```

## Grant evaluation rule

The whole caller role set is evaluated **once** against the whole grant set (never role by role):

```text
authorized   = DenyGroupOk AND AllowGroupOk
DenyGroupOk  = no deny grant fires                               (AND over denies)
AllowGroupOk = no allow grant exists (blacklist)
               OR at least one allow grant is Yes                (OR over allows)
empty grant set → allowed
```

1. **Deny group first, AND** — one firing deny refuses whatever else the caller carries (PR #860).
2. **Allow group, OR** — any allow that evaluates *Yes* admits.
3. **No allow grant = blacklist** — allowed unless denied. "Block everyone" needs an `allow`.
4. **Empty set = allowed** (except the human-task list, which is fail-closed).
5. **Rule 5 (0.0.96): a role-less caller cannot clear a role-bound deny.** Since 0.0.99 this is the
   three-valued rule below: a role-bound leaf is *Unknown* for a caller without roles, and a deny fires
   on *Yes or Unknown*. Identity leaves stay *Yes/No*. This is what makes a fail-open provider safe:
   an empty role set can only narrow.

### Three-valued evaluation (0.0.99, PR #1071)

| Leaf | Caller has roles | Caller has no roles |
|---|---|---|
| static role / `$role.…` | Yes if matched, else No | **Unknown** |
| the four predefined roles, `$user.…`, `$userBehalfOf.…` | Yes / No | Yes / No (No when there is no instance) |
| `$Everyone` (0.0.105) | **Yes** | **Yes** (also with no instance) |

| `allOf` children | Result | `anyOf` children | Result |
|---|---|---|---|
| any **No** | No | any **Yes** | Yes |
| else any **Unknown** | Unknown | else any **Unknown** | Unknown |
| all **Yes** | Yes | all **No** | No |

A **deny** fires on Yes **or** Unknown; an **allow** admits only on **Yes**.

| Grant set | Caller | Result |
|---|---|---|
| `[allow maker, allow approver, deny viewer]` | roles `[maker, viewer]` | **deny** — maker cannot rescue a hit deny |
| `[deny blocked]` | roles `[teller]` | allow (blacklist) |
| `[deny blocked]` | no roles | **deny** (Unknown fires) |
| `[deny $InstanceStarter]` | no roles, not the starter | allow (identity No) |
| `[allow $InstanceStarter, deny blocked]` | no roles, is the starter | **deny** (Unknown fires first) |
| `[allow $role.$.context.Instance.Data.role]` | no roles | **refused since 0.0.99** (was admitted when the path resolved to `""`) |

Static role names match **case-insensitively** (`Teller` = `teller`); grant *values* stay lowercase.

## Combinators — `allOf` / `anyOf` (0.0.99)

```json
{ "allOf": [ { "role": "$InstanceStarter" }, { "role": "branch-manager" } ], "grant": "allow" }
{ "anyOf": [ { "role": "$InstanceStarter" }, { "role": "$InstanceBehalfOfStarter" } ], "grant": "allow" }
```

- A grant carries **exactly one** of `role` / `allOf` / `anyOf`; `grant` stays on the outer object.
- Children are `{ "role": "..." }` only — no `grant`, no nesting (**depth 1**), at least one child, no
  extra members. A child may be static, predefined or dynamic.
- **Accepted on:** transition `roles`, `availableIn[].roles`, state/root `queryRoles`, function `roles`,
  `interaction.longPoll.roles`, SubFlow overrides, schema `x-roles`.
- **Rejected on:** `x-masking.roles` and `x-encryption.roles` — those are **allow-only exemption
  lists** of plain `{ "role", "grant": "allow" }` entries (`field-protection.md`).
- **"(A OR B) AND C"** needs two grants because depth is 1: `allow allOf[A, C]`, `allow allOf[B, C]`.

| Intent | Grant set |
|---|---|
| The starter who also holds `customer` | `allow allOf[$InstanceStarter, customer]` |
| Role **and** acting for the starter (human approval) | `allow allOf[approver, $InstanceBehalfOfStarter]`, `allow allOf[super-user, $InstanceBehalfOfStarter]` (`human-task.md`) |
| Starter or the person they act for | `allow anyOf[$InstanceStarter, $InstanceBehalfOfStarter]` |
| Four eyes: a maker acts, but not twice in a row | `allow maker`, `deny allOf[maker, $PreviousUser]` |
| Block a role only for its own starter | `deny allOf[blocked, $InstanceStarter]` |
| Hide from everyone (0.0.105) | `deny $Everyone` — replaces the `deny $InstanceStarter` + `allow $InstanceStarter` trick, which still works but hides its intent |
| Open to everyone, explicitly (0.0.105) | `allow $Everyone` — unlike an empty set it reads as a decision, and it admits role-less callers |

The four-eyes deny does not fire for a caller without `maker` (`Unknown ∧ No = No` for a role-less
caller, `No ∧ …` for others); they are refused by the allow side only.

- **`permissions` matrix:** a combinator grant is listed with `allOf`/`anyOf` and **no `role`** —
  clients reading the matrix must tolerate a grant without `role`.
- **Rollout:** author the first combinator only after **every pod** (and every domain that stamps
  overrides onto this one) runs ≥ 0.0.99; an older runtime cannot load it. Do not binary-downgrade
  after publishing one (known issue `role-grant-combinators-rollback-floor`).
- **Publish now rejects** malformed `x-roles` entries and malformed function `roles` dynamic paths it
  used to skip silently (0.0.99).

## `availableIn` with roles (PR #870, meta 0.0.80)

Shared and well-known transitions (`cancel`, `updateData`, `exit`) scope themselves with
`availableIn`. Entries may be a bare `"state"` or `{ "state", "roles" }`, **mixed in one array**:

```json
{
  "key": "record-note",
  "roles": [ { "role": "morph-idm.maker", "grant": "allow" }, { "role": "morph-idm.approver", "grant": "allow" } ],
  "availableIn": [
    "intake",
    { "state": "review", "roles": [ { "role": "morph-idm.approver", "grant": "allow" } ] }
  ]
}
```

Composition is **AND**: `transition.roles` is the global gate, the matching entry's `roles` narrows
it for that state (above: makers may `record-note` in `intake`, only approvers in `review`). A
role-less entry equals the legacy string form; an empty `availableIn` means *every state*. **Listing
a state twice is a publish error** (only the first entry would apply). State transitions carry no
`availableIn` — they are scoped to the declaring state. Fixture: `role-matrix-lab/role-matrix-lab.json`.

## `queryRoles` semantics

`queryRoles` describes who may **read** an instance while it sits in a state. Resolution at the
deciding instance, highest precedence first, always on its own `CurrentState` (never `EffectiveState`):

1. the parent-stamped SubFlow override `overrides.states.<currentState>.queryRoles` — **replaces**,
   never merges (`subflow-overrides.md`);
2. the state's own `queryRoles`;
3. the workflow root `attributes.queryRoles`.

An **empty** set at the resolved level allows — except the **human-task list, which is fail-closed**
(a leaf with no `queryRoles` at state or root is dropped, log 20459; `human-task.md`).

**The leaf is the deepest instance that exists (0.0.104, #1184).** A parent commits its SubFlow
correlation before the child's row exists (the child is created by a post-commit job). A
`queryRoles` probe landing in that window now lets the **parent** decide with its own resolution
(stamped override → state → root) — the same view the `state` function serves then — instead of
answering `false` (up to 0.0.103 the gateway turned that into a `403` on the client's state poll). The
fallback is logged as `AuthorizeLeafMissingFallback` (50046) and tagged `vnext.auth.fallback=leaf-missing`.
During it the parent's `subFlow.overrides.states.<state>.queryRoles` for the child is **not** applied (the
child's state is unknown), so the parent's own gate governs that short interval. Only `queryRoles` falls
back — a `transitionKey` / `functionKey` forwarded to a missing child stays refused.

**Leaf-only since 0.0.99 (PR #1071) — this LOOSENED access.** While an instance is inside an active
SubFlow, `authorize?queryRoles=true` is decided by the **deepest active leaf alone**; the levels above
are no longer AND-ed (the 0.0.95 every-hop AND is gone). A root that declares `queryRoles` while
the leaf declares none **no longer restricts anyone** during the SubFlow. To keep a restriction, put
`queryRoles` on the leaf state/workflow or stamp `subFlow.overrides.states.<state>.queryRoles` from the
parent (migration `query-roles-decided-at-subflow-leaf`). Fixture: `authorization-chain-lab/`.

## `authorize` contract

```text
GET /api/v1/{domain}/workflows/{workflow}/instances/{instanceId}/functions/authorize
```

On the instance route **exactly one** of the four selectors must be present; zero or two is a request
error (`AuthorizeRequiresExactlyOneTarget`), not a default. The only workflow-scoped question is the
start check below (0.0.105).

| Selector | Evaluates | Descends into the active SubFlow? |
|---|---|---|
| `transitionKey=` | offered in `CurrentState` (state transition: declared there; shared/well-known: `availableIn`) **AND** `transition.roles` **AND** `availableIn[state].roles` | only if the parent does **not** retain it — `cancel`, `exit`, `updateData` and a shared transition offered in the parent's current state are answered at the parent |
| `functionKey=` | the custom function's `roles`; **no `roles` ⇒ allowed** | yes |
| `queryRoles=true` | stamped override → state → root at the deciding instance | yes — **deepest leaf only** (0.0.99); an empty leaf allows |
| `ack=true` | the paused state's `interaction.longPoll` arm: `rule` (C# script) → else `roles` → else allow; nothing awaiting an ack ⇒ **allowed** (the endpoint is idempotent there) | the instance that `IsAwaitingLongPollAck` answers |

Optional: `role=<single role>` (composition depends on the provider — table below) and
`version=<flowVersion>` (defaults to the instance's own). Headers, query string and route values are
forwarded into `$.context.Headers` / `$.context.QueryParameters` / `$.context.RouteValues`.

Response: `200 {"allowed": true}` / `403 {"allowed": false}` — **read the body on both statuses**; a
4xx/5xx error envelope means the question could not be answered, not a denial. Since 0.0.104 a `403`
on an addressed instance that does not exist carries `"reason": "instance-not-found"` (no grant was
evaluated — the instance does not exist *yet*, the caller is not short of a role); an ordinary decision
has no `reason`. Every decision logs
`WorkflowLogs.AuthorizeRequest` (EventId **50030**: domain, workflow, instance, target, resolved
roles, verdict) and is spanned as `Auth.Decide` (source `BBT.Workflow.Authorization`).

```bash
B=http://localhost:4201/api/v1/core/workflows/role-matrix-lab/instances/$ID/functions/authorize
H='-H act_sub:u-ali -H sub:u-ali'
curl -s $H -H 'role: morph-idm.approver' "$B?transitionKey=approve"        # offered in current state + roles
curl -s $H -H 'role: chain.reader'       "$B?queryRoles=true"              # may this caller read the instance?
curl -s $H -H 'role: morph-idm.maker'    "$B?functionKey=customer-lookup"  # custom function roles (none ⇒ 200)
curl -s $H -H 'role: morph-idm.maker'    "$B?ack=true"                     # may POST …/longpoll/ack be called?
curl -s $H "$B?transitionKey=approve&role=morph-idm.approver"             # probe one role (provider table)
```

### May this caller start an instance? — `authorize?type=instance` (0.0.105, #1211)

```text
GET /api/v1/{domain}/workflows/{workflow}/functions/authorize?type=instance[&version=x][&role=r]
```

Workflow-scoped, before any instance exists: evaluates the flow's own **`startTransition.roles`** (the
route resolves the start transition — the gateway never needs its key). Until 0.0.105
`startTransition.roles` was applied nowhere.

- `type` is **required** and ordinal; `instance` is the only value. Missing / unknown → `400
  Authorization:110005` (`AuthorizeUnsupportedType`). `version` pins the definition — the gateway should
  forward the start request's own `version`. Unknown flow / version → `404`.
- Caller roles resolve exactly as on the instance route (provider, `role` parameter).
- Static roles and `$Everyone` compare as usual. **Instance-bound leaves never match** at start
  (`$InstanceStarter`, `$PreviousUser`, `$InstanceBehalfOfStarter`, `$PreviousBehalfOfUser`, `$user.` /
  `$userBehalfOf.` / `$role.` context references): they neither admit nor refuse. So
  `startTransition.roles: [allow $InstanceStarter]` alone **closes the flow to everyone**. No grants →
  allowed. `availableIn` and the state gate do not apply.
- The runtime still does **not** check `startTransition.roles` at `POST …/instances/start` — the gateway
  needs a second check-authorize rule for that route (environment-specific host; keep the internal
  `sub/instances/start` route out of it):

```text
Utils.CallApiGet("http://<orchestrator-host>/api/v1/"+path.var1+"/workflows/"+path.var2+"/functions/authorize?type=instance", header, allHeader).IsSuccessStatusCode == true
```

Audit: `AuthorizeRequest` (50030) with Target `start:<key>` and an empty instance id; span `Auth.Decide`.

```bash
S=http://localhost:4201/api/v1/core/workflows/role-matrix-lab/functions/authorize
curl -s -H act_sub:u-ali -H sub:u-ali -H 'role: morph-idm.maker' "$S?type=instance"   # may this caller start?
```

## Roles inside scripts — `context.Caller` (0.0.105, #1299)

Scripts can read the caller's role set **as the provider resolved it** (below) — the same set `authorize`
evaluates: `await context.Caller.HasRoleAsync("morph-idm.approver")`. Readable in selection rules
(transition `schemas`, function contract slots, state/transition views), automatic rules and timers on
caller-driven hops, and SubFlow output mappings (the child settler); unavailable (a read throws) in task
mappings, transition mappings, extensions, event mappings and on System hops. Full surface table, guards and
examples: `csx-contracts.md` § Caller roles.

- **Prefer it over `context.Headers.role`** — under `morph-idm` the header is not the caller's role set.
- **Fail closed:** a rule that read roles while the provider failed makes the selection fail with
  `503 Authorization:110006` (log 20519) instead of serving the fallback; an automatic rule / timer fails the
  step and the `triggerKind: 10` default is not taken.
- **Not authorization.** It picks a form or a contract; admission stays with the gateway's `authorize`.
  Positive tests only, least-privileged fallback. Plain role names — `$` roles and combinators are not
  expanded, and `HasRoleAsync` compares **ordinally** (grants compare role names case-insensitively).
- The gateway must still own the `role` header — under both providers a client-supplied one is believed.

## Caller-role providers — `default` vs `morph-idm`

The role set every surface evaluates comes from `ICallerRoleResolver`, selected once at startup,
process-wide, by `CallerRoleProvider:Provider` (0.0.88, PR #927). **An unrecognised value silently
falls back to `default`** (header-trusting).

| Provider | Role source |
|---|---|
| `default` | `ICurrentUser.Roles` (parsed from the `role` header), else the forwarded `role` header dictionary in background scopes — fallback, not merge |
| `morph-idm` | the request's non-blank `role` header if present (0.0.97, morph-idm **not** called); otherwise the identity service's operation set |

**morph-idm flow** (one resolution per DI scope, memoized; no distributed cache):

1. Non-blank `role` header → that set, no call (`vnext.auth.outcome=header`).
2. Neither `act_sub` nor `client_id` → **no call**, empty set (`skipped`, log 20464).
3. Otherwise one `GET {BaseUrl}{GetRolesPath}` with headers `act_sub`, `sub`, `position`, `client_id`
   (`role` is never sent — with it the endpoint degrades to a yes/no check for one role).
4. The body is read as `{ "roles": [...] }`, `{ "data": { "roles": [...] } }` or
   `{ "getRoles": { "data": { "roles": [...] } } }`.
5. **It never fails** (0.0.96): `204`, blank body, `roles: []` (log 20441), non-success status,
   timeout, transport error (20442), unrecognisable body (20463) → **empty role set**, the request is
   evaluated on it (allow-lists refuse, role-bound denies fire). `Authorization:110004` is no longer
   produced. Retries are exponential (`RetryDelayMilliseconds × 2^n`); the circuit breaker is
   **process-wide** — after `CircuitBreakerFailureThreshold` transient failures *every* caller
   resolves to an empty set for `CircuitBreakerTimeoutSeconds`.

```text
CallerRoleProvider:Provider                         default | morph-idm
CallerRoleProvider:MorphIdm:BaseUrl                 ""
CallerRoleProvider:MorphIdm:GetRolesPath            /api/1/morph-idm/functions/get-roles   (code default)
CallerRoleProvider:MorphIdm:TimeoutSeconds          5
CallerRoleProvider:MorphIdm:MaxRetryAttempts        1
CallerRoleProvider:MorphIdm:RetryDelayMilliseconds  200
CallerRoleProvider:MorphIdm:CircuitBreakerFailureThreshold 20
CallerRoleProvider:MorphIdm:CircuitBreakerTimeoutSeconds   30
CallerRoleProvider:MorphIdm:ValidateSsl             true
```

> **`GetRolesPath` caveat.** The code default and the execution host's appsettings use
> `/api/1/morph-idm/functions/get-roles`; the orchestration host's appsettings ships
> `/api/v1/morph-idm/functions/get-roles`. **Always set `GetRolesPath` explicitly** on every host. If the
> mismatch bites you, file it with `/vnext-ai-toolkit:report-issue`.

**Role names** are free-form strings matched case-insensitively. A grant must spell the role exactly as
`get-roles` returns it (`morph-idm.officer` is only a naming convention; the vnext-example seed returns
`chain.admin`, `idmFirstApprover`).

How `?role=` on `authorize` composes with the provider (`ICallerRoleResolver.RoleParameterMode`):

| Provider | `transitionKey` / `functionKey` / `queryRoles` | `ack` |
|---|---|---|
| `default` | **fallback** — used only when the request resolved no roles; a `role` header wins | **additive** (0.0.96) |
| `morph-idm` (0.0.97+) | **`AsRoleHeader`** — no header ⇒ `?role=X` *is* the role set `[X]`, morph-idm not asked; a real header wins | same |

Under `morph-idm` the gateway is therefore the authority for the `role` header — it must strip or own
it on every inbound request, or a client asserts its own roles.

## `x-roles`, the data function and read surfaces

- `x-roles` is a **master-schema** (`attributes.type: "master"`) property keyword. It **prunes on read
  only** — writes are never gated by it. Order on every guarded read: `x-roles` prune → `x-masking` →
  `x-encryption` (`field-protection.md`). Properties without `x-roles` are visible to everyone; a caller
  whose role set resolves empty (no header, morph-idm failure) loses every field guarded by a role-bound
  allow or deny — only identity-bound grants can still admit it.
- **Applied on:** instance GET and list, the `data` function, `data/history`, sync start/transition
  responses, and `GetInstance` / `GetInstances` / `GetInstanceData` tasks — evaluated **as the task's
  caller credential** since 0.0.99 (`SystemRead` removed).
- **Not applied:** scripts (`context.Instance.Data`), transition history, custom functions, the
  human-task text, `context.Related` (still system identity), outbox events. Copying a guarded field
  into another field removes its protection.
- **Filters are not pruned:** list `filter` / `sort` / `groupBy` run on raw JSON, so a hidden field can
  be probed (known issue `list-filter-probes-guarded-fields`) — never declare `x-filterOperators` /
  `x-sortable` on an `x-roles` field.
- **Caching:** state, data, schema/master and human-task caches key on `CallerScopeHash` (roles, actor
  `act_sub`, subject `sub` since 0.0.99, headers, version), so callers never share a filtered body.
- **Rows:** `x-roles` hides fields, never rows. Hiding whole instances from a role is `rowSecurity`
  (0.0.102, `row-security.md`) — list, GET and the `GetInstance(s)` tasks only.
- **`queryRoles` is not enforced** by any of these reads (gateway). The two in-process exceptions are
  the `file` function (`403` on `queryRoles`, `404` when `x-roles` hides the path —
  `file-fields.md`) and the human-task list (fail-closed, leaf-decided).

## Where roles are used

| Place | Field | Effect |
|---|---|---|
| Transition | `roles` | filters `transitions[]` in the state body; `authorize?transitionKey=`; never enforced at execution |
| `startTransition` | `roles` | workflow-scoped `authorize?type=instance` (0.0.105) — the gateway's start gate; static roles / `$Everyone` only (instance-bound leaves never match); never enforced at `POST …/instances/start` |
| Transition `availableIn[]` entry | `roles` | per-state narrowing, AND-ed with transition `roles` |
| Workflow root / state | `queryRoles` | read visibility; `authorize?queryRoles=true` (leaf-only); human-task list (fail-closed); `file` function (403) |
| Custom function | `roles` | `authorize?functionKey=`; discovery (`/info`, `catalog`); not a call gate since 0.0.88 |
| State `interaction.longPoll` | `roles` / `rule` | who is signalled and may ack; `authorize?ack=true` (`long-poll-interaction.md`) |
| State `alias[]` | `roles` | which role sees which localized state label (`workflow-types.md`) |
| SubFlow `overrides` | `transitions.<t>.roles`, `states.<s>.queryRoles`, `…longPoll.roles` | replace the child's grants for one hop (`subflow-overrides.md`) |
| Master schema property | `x-roles` | field-level **read** pruning (`schema-vocabularies.md`, `field-protection.md`) |
| Workflow `attributes.rowSecurity.rules[]` | `roles` (static or `$InstanceStarter` / `$InstanceBehalfOfStarter`) | **row**-level filter on the instance list, single GET and `GetInstance(s)` tasks; deny by default once declared (0.0.102, experimental — `row-security.md`). Not a boundary for a known instance id |
| `x-masking.roles`, `x-encryption.roles` | allow-only exemption list | who sees the clear value; no combinators, no deny, no `$Everyone` |
| View | — | views carry no roles; select per role through state/transition view rules — since 0.0.105 a rule reads `context.Caller` (`view-roles.md`, `csx-contracts.md` § Caller roles) |

## Authorization integration tests

Assert on **`authorize` verdicts** and on **`transitions[]`** in the state body. Do not rely on read
`200`s or `PATCH` status codes: locally there is no gateway, and transitions are never role-gated at
execution. Send `sub` **and** `act_sub` on every request.

| Scenario | Headers | Expectation |
|---|---|---|
| Role-header caller (`default`) | `role: maker`, `act_sub: u-ali`, `sub: u-ali` | grants on `maker` evaluate normally |
| morph-idm caller | `sub: idm-admin`, `act_sub: idm-admin`, **no `role`** | roles come from MockLab `get-roles` keyed on `sub`; without `act_sub` / `client_id` → empty set |
| Behalf-of | start with `act_sub: u-agent`, `sub: c-acme` (→ `CreatedBy=u-agent`, `CreatedByBehalfOf=c-acme`); approver sends `sub: c-acme` + role | `$InstanceBehalfOfStarter` matches |
| Role-less | `act_sub: u-x`, `sub: u-x`, no role | allow-lists refuse; role-bound denies refuse (deny-only `x-roles` fields disappear); identity grants match |
| Four-eyes | `[allow maker, deny allOf[maker, $PreviousUser]]` | AYŞE (`maker`, `act_sub: u-ayse`) submits → `authorize?transitionKey=approve` 403 for AYŞE, 200 for BOB (`maker`, `act_sub: u-bob`) |
| Start gate (0.0.105) | `startTransition.roles: [allow maker]` | `GET …/workflows/{wf}/functions/authorize?type=instance` 200 for `maker`, 403 for a role-less caller; no `type` → 400 `Authorization:110005` |
| Hidden from everyone (0.0.105) | `x-roles: [deny $Everyone]` | the field is absent from the data function for every caller — starter, roles, role-less, `role` header |

- The data function needs no cache bypass between callers (its cache keys on roles, actor and `sub`).
  `X-VNext-Cache-Override: true` exists for the **human-task list** only (while
  `HumanTaskFunctionCache:AllowClientOverride`).
- Lab fixtures to read: vnext-example `AuthorizationChainLab/MorphIdmProviderTests`,
  `HumanTaskChain/IdmBehalfOfGrantTests`, `CombinatorGrantTests`.

### Local morph-idm recipe

1. **MockLab seed** for `GET api/1/morph-idm/functions/get-roles`, rules on `header.sub`: one user per
   role set (`{"roles":["chain.admin"]}`), plus `204` (empty set) and `500` (failure → empty set)
   users. Format: `mocklab-spec.md`.
2. **Runtime env** on both orchestration and execution containers (Testcontainers or compose override —
   never by editing vnext-runtime):

   ```text
   CallerRoleProvider__Provider=morph-idm
   CallerRoleProvider__MorphIdm__BaseUrl=http://mocklab:<port>
   CallerRoleProvider__MorphIdm__GetRolesPath=/api/1/morph-idm/functions/get-roles
   ```

3. **Tests** send `sub` + `act_sub`, **no `role` header** (a role header would bypass the provider), and
   skip unless the suite knows the runtime was started that way (e.g. `VNEXT_CALLER_ROLE_PROVIDER=morph-idm`).

## Designing roles — checklist for authors

1. **Confirm first.** Ask whether roles are wanted at all; default to none.
2. **`roles` on transitions, `queryRoles` on human/waiting states.** Root `queryRoles` is the fallback
   audience; narrow per state where the audience changes. Inside a SubFlow only the **leaf** decides —
   repeat the restriction on the child or stamp an override.
3. **Prefer allow-lists.** A deny-only set is a blacklist, and it also refuses role-less callers — a
   deny-only `x-roles` field disappears for anonymous tokens.
4. **Combinators only when needed, and only after every pod runs ≥ 0.0.99.** Depth 1; use two
   `allOf` allows for "(A or B) and C".
5. **Use `availableIn: {state, roles}`** rather than one shared transition per state; never list a
   state twice. Human states need `queryRoles` (state or root) or they vanish from the human-task list.
6. **Clients and gateways must send `act_sub` on start** or the starter roles never match.
7. **`startTransition.roles` is a real gate since 0.0.105** — through the gateway's
   `authorize?type=instance` rule. Use static roles (or `$Everyone`) there; a starter / behalf-of /
   `$user.` grant never matches before the instance exists. Confirm with the platform team that the
   start rule is deployed before relying on it.
8. **"Nobody may see / do this" is `deny $Everyone`** (0.0.105), never `allow nobody-has-this` (the
   `default` provider lets a caller claim any role through the `role` header) and never `[]` (empty =
   visible to all).
9. **Test with `authorize`, not with 200s** (table above; `integration-test-patterns.md`).
10. **Remember the gateway.** Production admission is only as good as the gateway's `authorize`
   pre-flight on the `/workflows` routes; it must own every credential header.
11. **SubFlow overrides replace.** `overrides.states.<s>.queryRoles` / `overrides.transitions.<t>.roles`
   swap the child's grant set for one hop only (`subflow-overrides.md`).

## Sources

- Runtime `vnext` @ `f06961ec` (0.0.100): `src/BBT.Workflow.Application/Authorization/{AuthorizeAppService,TransitionAuthorizationManager,RoleGrantEvaluator,ICallerRoleResolver,DefaultCallerRoleResolver}.cs`, `src/BBT.Workflow.Domain/Definitions/Authorization/{PredefinedInstanceRoles,RoleGrantDefinitionRules}.cs`, `src/BBT.Workflow.Infrastructure/Authorization/{MorphIdmCallerRoleResolver,Configuration/CallerRoleProviderOptions,Extensions/CallerRoleResolverServiceExtensions}.cs`, `src/BBT.Workflow.Execution.Abstractions/HttpTaskInvocation.cs` (`BuildOutgoingHeaders`), `Instances/Caching/CallerScopeHash.cs`, orchestration/execution `appsettings.json` (`CallerRoleProvider`)
- Runtime docs: `docs/domain/role-grant-authorization.md` (surface table row "behind the in-process enforcement switch" is stale), `docs/domain/authorize-function.md`, `docs/domain/field-masking.md`, `docs/runtime/correlation-and-tracing.md`, `docs/runtime/file-storage.md`
- Aether: `BBT.Aether.Core/.../Users/AetherClaimTypes.cs`, `HeaderCurrentUserResolver`
- vnext-docs: `blog/2026-10-05-v0-0-99.md`, `blog-breaking-changes/2026-10-05-v0-0-99.md`, `blog/2026-10-15-v0-0-100.md`, `docs/concepts/authorization.md`
- PRs: #1299 (0.0.105, `context.Caller`); #859, #860, #870, #927, #1016, #1027, #1032, #1034, #1054 (credential forwarding, `SystemRead` removed), #1071 (combinators, leaf-only `queryRoles`), #1184 (0.0.104, leaf-missing `queryRoles` fallback, `reason`), #1196 (0.0.105, `$Everyone`), #1211 (0.0.105, `authorize?type=instance`), #1310 (0.0.107, instance-call credential rule), #1317 (0.0.107, sub-endpoint gate)
- Runtime `vnext` @ `40aad58a` (master): `docs/domain/{authorize-function,role-grant-authorization}.md`; vnext-meta fragments `everyone-predefined-role`, `start-transition-authorize`; vnext-schema #167 (`$Everyone` in the role vocabularies, 0.0.60)
- vnext-meta: migration `query-roles-decided-at-subflow-leaf`; known issues `role-grant-combinators-rollback-floor`, `list-filter-probes-guarded-fields`
- Fixtures `vnext-example`: `core/Workflows/authorization-chain-lab/`, `core/Workflows/role-matrix-lab/`, `core/Workflows/human-task-chain/ht-idm-approval.json`, `etc/docker/config/seed/morph-idm-roles-collection.json`, `tests/Core.IntegrationTests/Tests/{AuthorizationChainLab,HumanTaskChain}/`
- Related: `human-task.md`, `long-poll-interaction.md`, `subflow-overrides.md`, `state-function-response.md`, `schema-vocabularies.md`, `field-protection.md`, `file-fields.md`, `view-roles.md`, `workflow-types.md`, `integration-test-patterns.md`, `security-review-checklist.md`
