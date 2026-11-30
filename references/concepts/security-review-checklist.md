# Security review checklist

Use this checklist when the `security-audit` skill or the `security-reviewer` agent reviews a
vNext domain. Each category lists what to check, concrete patterns to hunt for in this
component model, and what is **not** a finding. Findings should cite the matching OWASP/CWE
reference from the mapping table at the end and pass the verification rubric before being
reported.

## 1. Secrets and sensitive data

- Check for hardcoded credentials, tokens, API keys, connection strings, and private keys in
  component JSON, `.csx`, seed data, and config files.
- Verify that sample payloads and mock data do not expose real user data or credentials.
- Ensure logs and debug output do not contain secrets or PII.

Hunt patterns:

- Grep the domain for `password`, `secret`, `token`, `apikey`/`api_key`/`api-key`,
  `authorization`, `bearer`, `connectionstring`, `BEGIN RSA/EC/PRIVATE KEY`, and
  base64-looking literals in task `headers`, task config, and `.csx` string constants.
- Static `Authorization` headers in HTTP/SOAP task definitions.
- Credentials committed in `docker-compose.yml`, `.env`, or CI files.

Not a finding:

- Reads of environment variables or secret stores at runtime (a reference to a secret is the
  correct pattern, not a leak).
- Obvious placeholders (`<your-api-key>`, `changeme`, `dummy`, `example.com`) and MockLab
  seed values that are clearly synthetic — downgrade to Info at most.
- Never reprint a real secret value in any output; cite file and field only.

## 2. Authentication and authorization

- Review against the **authorize-function model** (runtime ≥ 0.0.95, see
  [roles-and-authorization.md](roles-and-authorization.md)): the runtime does **not** 403 on
  built-in reads (`state`, `data`, `view`, `schema`, `master`, `tasks`, `actions`, `incidents`),
  on `POST …/longpoll/ack`, on `PATCH …/transitions/{key}` or on custom function calls. Admission is
  the Internal Gateway's `authorize` pre-flight. Only the `file` function (403/404) and the human-task
  list (fail-closed) enforce in process. A design or test that relies on an in-process 403
  is a finding; a role grant is only as good as the gateway that consults `authorize`.
- Review transition `roles`, `availableIn[].roles`, state/flow `queryRoles`, function `roles`,
  `interaction.longPoll.roles`, schema `x-roles`, exported visibility, and component-level
  exposure for over-broad access.
- Apply the grant semantics when judging a set: deny is AND-ed across the caller's **whole** role
  set and wins over any allow; allows are OR-ed; a deny-only set is a **blacklist** (allowed unless
  denied); an empty set allows. Since 0.0.99 evaluation is three-valued: a role-bound leaf is
  *Unknown* for a role-less caller, a deny fires on Yes **or** Unknown, an allow admits only on Yes
  (`allOf` / `anyOf` fold with Kleene logic).
- Identity is **self-asserted** (`sub`, `act_sub`, `role`, `position`, `client_id`); the runtime
  validates no token. Every identity-based grant is only as strong as the gateway that owns those
  headers.
- Look for broken access control patterns such as IDOR or privilege escalation paths.

Hunt patterns:

- Privileged transitions (approve, cancel, override, admin-ish actions) with missing or
  wildcard `roles`.
- States holding sensitive data whose `queryRoles` (parent-stamped SubFlow override → state →
  flow-level `attributes.queryRoles`) allow broader read access than the actor model intends —
  remember the runtime only *describes* this via `authorize?queryRoles=true`; it does not enforce it.
- Human states (`subType: 6`) with no `queryRoles` at state or root: the human-task list is
  **fail-closed** and silently drops them (log 20459) — a functional finding, not an exposure.
- A deny-only grant set where the author meant "block everyone" (it is a blacklist: everyone else
  passes); or an allow that is expected to rescue a role the same set also denies (deny wins).
- Shared/well-known transitions whose `availableIn` should narrow roles per state but list bare
  state strings, or list the same state twice (only the first entry applies; publish rejects it).
- `grant` values not lowercase (`"ALLOW"`, `"Deny"`) — schema enum rejects them; docs examples
  using uppercase are stale.
- Dynamic grants whose path does not start with the case-sensitive literal `$.context.`.
- Under `CallerRoleProvider:Provider=morph-idm` (0.0.97+): a non-blank `role` header, or
  `authorize?role=`, **replaces** the identity service's answer. Confirm the gateway strips or owns
  the `role` header on every inbound request; a client that can set it asserts its own roles.
- **`queryRoles` only at the root/parent of a SubFlow while the leaf declares none** — open since
  0.0.99: `authorize?queryRoles=true` and the human-task list decide at the leaf only, so the root no
  longer restricts. Fix: `queryRoles` on the leaf, or `subFlow.overrides.states.<s>.queryRoles`.
- **Combinator shape:** a grant with more than one of `role` / `allOf` / `anyOf`, a nested combinator,
  a child carrying `grant` or extra members, an empty child list, or a combinator inside
  `x-masking.roles` / `x-encryption.roles` (allow-only exemption lists). Combinators published before
  every pod and every override-stamping domain runs ≥ 0.0.99 (known issue
  `role-grant-combinators-rollback-floor`). "(A or B) and C" written as one grant cannot be expressed
  at depth 1 — expect two `allOf` allows.
- An **allow `$role.$.context…` grant expected to admit role-less callers** — it does not since 0.0.99
  (Unknown never admits). Functional finding, not an exposure.
- **`$Everyone` (0.0.105).** `allow $Everyone` on a transition, function, `queryRoles` or `x-roles`
  opens that surface to **every** caller, role-less included — confirm it is intended and not a
  shortcut for "authenticated users" (write the real role). `$Everyone` in `x-masking.roles` /
  `x-encryption.roles` or a row-security rule is a publish error (it would exempt every caller); a
  miscased `$everyone` too. A field that must be hidden from every caller written as `[]` (= visible to <!-- lint:allow -->
  all) or as `allow <role nobody holds>` (claimable through the `role` header under the `default`
  provider) is a finding — expect `deny $Everyone`. `$Everyone` on a workspace whose runtime is
  < 0.0.105 is a finding too: the old runtime reads it as a static role nobody holds, so a
  `deny $Everyone` hides nothing from callers with roles.
- **`startTransition.roles` (0.0.105).** Gated only by the gateway's workflow-scoped
  `authorize?type=instance` rule on `POST …/instances/start` — the runtime never checks it. A flow that
  restricts who may start must say so in its design and the deployment must carry that rule. Instance-bound
  leaves (`$InstanceStarter`, behalf-of, `$PreviousUser`, `$user.` / `$userBehalfOf.` / `$role.` references)
  never match there: `allow $InstanceStarter` alone closes the flow; a `deny` of one never fires.
- **Start without `act_sub`** (client, gateway route, test, or a Start/SubProcess task mapping that
  blanks it): `Instance.CreatedBy` stays empty and `$InstanceStarter` / `$PreviousUser` grants never
  match — an allow silently refuses, a deny silently never fires.
- `$user.$.context.Instance.Data.CreatedBy` (wrong path — `CreatedBy` is an instance property; the
  grant is inert). Use `$.context.Instance.CreatedBy`.
- Mappings or docs treating `x-roles`, `user_reference` or `x-device-id` as **role headers** — the <!-- lint:allow -->
  runtime reads roles only from `role` (or morph-idm); those headers are plain, client-settable values.
  A `$.context.Headers.*` grant on them trusts whatever the client sends unless the gateway owns them.
- Outbound task mappings that set a **privileged `role` / `sub` / `act_sub`** (service identity) and
  copy the response into instance data: the copy is then served to callers the target's `x-roles`
  would have filtered (credential forwarding and `SystemRead` removal, 0.0.99).
- Sensitive schema fields (national ID, salary, limits) without restrictive `x-roles` — see §5.
- Functions with instance scope that accept an instance key but never constrain which caller
  may query it (IDOR via instance enumeration) — note `function.roles` is not a call gate since
  0.0.88; the constraint must exist in the gateway's `authorize?functionKey=` pre-flight.
- A change that widens `roles`/`queryRoles`/exports beyond what the change itself needs.

Not a finding:

- Public-by-design entry transitions of a public workflow, when the rest of the flow is
  properly constrained.
- A local runtime returning 200 on a read the caller "should not" see: that is the documented
  gateway model, not a runtime defect. Verify with `authorize` instead and report only if the
  grants themselves are wrong.

### 2.x Data tampering between steps (measured 24.11.2026)

- A manual transition with `schema: null` and no `mapping` merges **any** request body into instance data. On a
  confirm → execute pair this lets a caller change the amount / target after the confirm screen. Require a closed
  empty schema on input-less moves, a whitelisting `ITransitionMapping` on a transition that must stay schema-less,
  and a snapshot compare in the executing mapping (`client-forms-and-transitions.md` §4).
- A money-moving or record-creating flow with no `roles` / `queryRoles` lets anyone who reaches the gateway start,
  approve and read it; maker = checker unless a separate approver role (and a `$InstanceStarter` deny) exists.

## 3. Injection and unsafe execution

- Review task/function `.csx` mappings for unvalidated instance data reaching SQL, command
  execution, template rendering, or dynamic code execution.
- Check for unsafe deserialization, unsafe eval/exec patterns, or data flowing into
  interpreters or system calls.
- Validate that external data is normalized before use.

Hunt patterns in `.csx` (mappings receive untrusted data via `ScriptContext` — treat
`context.Instance.Data`, transition payloads, and headers as attacker-influenced):

- `Process.Start`, `System.Diagnostics`, shell invocation.
- SQL built by string concatenation/interpolation with instance data instead of parameters.
- `CSharpScript.EvaluateAsync`, `Activator.CreateInstance` on user-derived type names,
  reflection driven by instance data.
- String-concatenated XML/JSON/HTML bodies sent downstream without encoding.
- `JsonConvert.DeserializeObject` with `TypeNameHandling` other than `None`.
- Python handlers (`python-runtime/handlers/*.py`, task type 23): `eval` / `exec` / `pickle.loads` /
  `subprocess` / `os.system` on handler input, SQL or shell strings built from it. The input is raw
  instance data; the handler is trusted code running inside the domain's runtime pod.

Not a finding:

- Parameterized queries, typed serializer usage, or values validated against the schema
  before use.

## 4. SSRF, traversal, and file handling

- Review HTTP tasks and outbound integrations for untrusted URLs or weak allow-listing.
- Check for path traversal or unrestricted file reads/writes.
- Inspect upload handling and file storage flows for validation and access control gaps.

Hunt patterns:

- Task URLs or `.csx` `HttpClient` destinations built from instance data (webhook URLs,
  callback URLs, "fetch this document" fields) — the core SSRF shape is *user-influenced
  input reaching the destination of an outbound call*.
- Hosts outside `referenceResolution.allowedHosts`, or code that follows redirects from an
  untrusted first hop.
- File paths in `.csx` composed from instance data (`../` reachable), archive extraction,
  or uploads stored without type/size checks.
- `ScriptBase.GetFileAsync(domain, flow, instance, file)` called with ids taken from the request or
  instance data and **no authorization check** in the script — that path evaluates neither
  `queryRoles` nor `x-roles` and works cross-domain (`file-fields.md` §3). Returning the bytes or
  copying them into data exposes another instance's documents.
- A custom function with the key `file` — shadowed by the reserved system function (0.0.100), so the
  author's own gate never runs.
- **Streamed uploads (`x-storage.transport: stream|any`, 0.0.102):** `POST …/workflows/{flow}/files` has no
  runtime authorization — the gateway must gate it like `start` (and size-limit it); `PutFileAsync` writing
  caller-controlled bytes or names without validation; a DaprBinding `delete`/`list` mapping whose object key
  comes from request data instead of a stored handle (`FileObjectKey(handle.file)`).
- **Remote validation functions** (`x-validation.rule: "remote"`): the function is a public client call —
  enumeration oracle ("is this IBAN/username taken?") without `authorize` and rate limiting at the gateway.
- `x-storage` fields holding identity documents without `queryRoles` on the states and `x-roles` on
  the field path (the `file` function enforces both in process: 403 / 404).

Not a finding:

- Fully hardcoded outbound URLs with no user influence (may still be flagged under
  category 8 if the host is untrusted).
- `localhost` / MockLab URLs in development seeds and test configs.
- Note: an IP/host **blocklist** is weak protection (bypassable via rebinding, encoding,
  redirects) — only a strict allow-list counts as mitigation.

### 4.x AI agents and MCP servers (runtime 0.0.107, experimental — `ai-agent-state.md`)

Hunt patterns:

- An Mcp task (type `"24"`) whose `auth` / `headers` carry anything but a `secretRef` — a plain-text value
  is a publish error, but a token copied into `arguments`, the task's `.csx` or a declarative block is not
  caught. Treat it as a hardcoded credential (§1).
- `Mcp:AllowedHosts` expected to be `*` (any host) or an MCP `endpoint` / agent tool destination built
  from instance data (SSRF through the agent). An **empty** allow-list denies every call — a functional
  failure, not a mitigation to rely on; ask operations for the exact hosts.
- A `kind: 3` tool whose `binding.allow` exposes write or admin tools of the server, or a `kind: 1` tool
  bound to a side-effecting task (transfer, create, delete). The model chooses the arguments; tool calls
  carry no `Idempotency-Key` yet and tool approval (`requiresApproval`) is not available on this runtime.
  Expect read-only tools, and side effects in ordinary transition tasks after the decision.
- Prompt injection: customer-supplied text templated into `agent.prompt` without delimiting tags, or a
  design where the agent's decision alone authorises a sensitive step (pay, approve, unblock). The model's
  `decision` is input, not authorization — a sensitive candidate needs a rule, a human step, or a
  role-gated transition after it.
- Protected fields in the prompt: the prompt reads instance data **as stored** — `x-masking` is not applied
  to what the provider sees. Flag `{{ data.<x-masking / x-encryption / x-roles field> }}` or a prompt
  mapping that reads them, unless sending them to the provider is approved.
- The agent's `output.path` not declared in the master schema, or declared without the `x-roles` /
  `x-masking` its content needs; `audit.transcript: "full"` or `persistToolResults: true` on an agent that
  sees personal data without `audit.redact`.
- `AiAgent:DryRun:Roles` granting a broad role — dry-run runs the agent on caller-supplied data.

Not a finding:

- `provider` names (profile names such as `bank-llm`, `local`) — they are not endpoints or keys.
- The `local` provider in tests and local runs.

## 5. Weak crypto and data protection

- Search for weak hashing (MD5/SHA-1 for security purposes), homegrown encryption, plaintext
  secret storage, or insecure transport assumptions (`http://` endpoints for real services).
- Verify that sensitive data is handled with appropriate protections and that cryptographic
  choices are documented.
- Check that `.csx` logging and view labels/content do not emit tokens, credentials, or PII.

Hunt patterns for schema field protection (details: [field-protection.md](field-protection.md)):

- **PII without `x-roles`, `x-masking` or `x-encryption`** on a master schema (national ID, IBAN,
  card/account numbers, phone, e-mail, address, salary, health). Report as a **warning (Medium)** by
  default; **Critical** when the field is a regulated identifier or credential-grade value readable by
  every caller.
- **Encrypted values copied into transition or task records** — `encrypt` covers `InstancesData` only;
  transition bodies, task request/response, outbox/job payloads and the human-task cache hold the
  plaintext (known issue `field-encryption-plaintext-copies`). Flag designs that pass `encrypt` fields
  through transition payloads or task bodies and claim "encrypted at rest".
- **`x-roles`-hidden fields that are filterable or sortable** (`x-filterOperators` / `x-sortable`) —
  list filters run on raw JSON and can probe the hidden value (known issue
  `list-filter-probes-guarded-fields`).
- **`x-encryption` `type: "hash"` on low-entropy values** (national IDs, phone numbers, birth dates):
  pseudonymisation, brute-forceable from the per-instance salt (known issue
  `field-hash-low-entropy-values`).
- Scripts that `DecryptAsync` a value and write it to another field, a log line or a view label; PII in
  `humanTask.title` / `description` (never field-protected).
- `x-masking` / `x-encryption` exemption `roles` broader than the audience that really needs clear text.
- **Caller roles in scripts (0.0.105, #1299).** A rule that decides by role from `context.Headers.role`
  instead of `context.Caller` (under `morph-idm` the header is not the role set). A role rule treated as a
  security boundary — selecting a view/schema/contract by role protects nothing; the gateway's `authorize`
  and `x-roles` / `queryRoles` do. A **negative** role test (`!HasRoleAsync("restricted")`) or a rule-less
  fallback that is the *richest* contract: an unidentified or newly added role then gets the privileged
  entry. An automatic rule / timer reading `context.Caller` without an `IsAvailable` guard where a System hop
  can run it (fired timer, SubFlow resume) — it throws and faults the step.
- **Rule-based payload schemas (0.0.105).** A transition `schemas` list or a function rule-based
  `inputSchema` whose rules read **headers** a client can set picks the validation schema the client
  wants — a rule is a routing choice, never an authorization check. A function `inputSchema` that ends
  with a permissive rule-less fallback re-opens what the stricter entries closed; one without a fallback
  refuses unmatched bodies (`Function:800006`, fail closed — the safe default).

Not a finding: MD5/CRC used for non-security checksums or cache keys.

## 6. Dependency and supply-chain risk

- Review `package.json` dependencies for known risky, unpinned, or abandoned choices.
- Check build and deployment scripts for leaking secrets or trusting unverified artifacts.
- Verify `scripts.helpers` / `encoding: "REF"` sources and `allowedAssemblies` point only to
  trusted, allow-listed origins — externally referenced code executes inside the runtime.
- Ensure third-party integrations are scoped and validated.
- Python runtime image (`python-runtime/`): base image `ghcr.io/burgan-tech/vnext/python-runtime` pinned
  to a runtime version (not `latest`), `requirements.txt` hash-locked and installed with
  `--require-hashes --only-binary :all:`, `USER 65532:65532` kept after the install. Unpinned packages
  or a final `USER root` are findings (Medium).

## 7. Misconfiguration and deployment hygiene

- Confirm `referenceResolution.allowedHosts`, `strictMode`, and
  `validateReferenceConsistency` are not weakened without a documented reason.
- Review Docker, Dapr, and other environment files for permissive settings (exposed ports,
  privileged containers, default credentials, debug flags).
- Validate that `exports` and their `visibility` are intentionally scoped — internal
  components must not leak cross-domain.
- Confirm the deployment's gateway attaches the `authorize` pre-flight (`?queryRoles=true` for
  reads, `?ack=true` for `longpoll/ack`, `?transitionKey=`/`?functionKey=` for writes, and since 0.0.105
  the workflow-scoped `…/functions/authorize?type=instance` for `POST …/instances/start` — never for the
  internal `sub/instances/start`) on the `/workflows` routes, and that the configured `CallerRoleProvider` is known — an unrecognised
  value silently degrades to `default` (header-trusting).
- Confirm the gateway owns **every** credential header (`sub`, `act_sub`, `role`, `position`,
  `client_id`) — not only `role` — and that `CallerRoleProvider:MorphIdm:GetRolesPath` is set
  explicitly (code default `/api/1/…`, orchestration appsettings `/api/v1/…`).
- **SubFlow carried headers (0.0.102):** a domain header carrying a secret under a name the deny floor
  does not catch (`x-api-key`, `x-client-secret` is caught, `x-signature` is not) travels from the child's
  settling request into the outbox row, the Inbox body and the parent's output mapping unless the
  environment lists it in `Workflow:SubFlow:CarriedHeaders:AdditionalDenied`. Also flag parent
  `OutputHandler`s that copy `context.Headers` into instance data, and onEntry tasks after a SubFlow that
  assume they still run with the **starter's** credential (they run with the settling caller's).
- **Row security (`attributes.rowSecurity`, 0.0.102):**
  - a rule parameter on `$.context.QueryParameters.*` presented as a restriction — client-controlled, never
    a boundary (High when it guards personal data);
  - a rule header the gateway does not strip/overwrite (append = the caller widens its own scope);
  - rowSecurity treated as the access control for instance-addressed routes — `functions/data|state|view`,
    history and transitions still serve excluded instances by id (known issue
    `row-security-instance-surfaces-unfiltered`, existence oracle GET 404 vs data 200): those routes need
    `authorize` at the gateway;
  - a flow with SubFlow states whose children carry no rules of their own (RS-W7);
  - a `GetInstances` / `GetInstance` task mapping that sets `role` / `sub` or a rule header to read
    another domain wider than its caller could;
  - a deployment plan that may roll the runtime back below 0.0.102 (older runtimes serve every row).
- Keep the internal tooling routes off the public edge: `…/instances/{id}/data/history` (0.0.100,
  hidden from Swagger but not blocked) and `internal/*` routes.
- Confirm MockLab and other test surfaces are not wired into production configuration.
- Type-23 tasks: no secrets in `config.input` (secrets come from the Dapr secret store or the pod
  environment); handlers do not log their input. Local Python overlays keep `read_only`, `cap_drop: ALL`
  and `no-new-privileges`; shared environments use the Helm `pythonRuntime` block, whose NetworkPolicy
  admits only the Orchestration pods.


- **Mocks in shared namespaces.** MockLab's admin API (`/_admin/*`) is unauthenticated: anyone who can reach the
  Service can rewrite answers (e.g. fake a successful transfer). ClusterIP only, no Route; restrict it with a
  NetworkPolicy to the execution pod when the namespace is shared; remove it when the mocked phase ends. Locally,
  publish its port on `127.0.0.1` only.
- **Browser automation evidence.** A recorder that logs request bodies captures the client's background token
  renewals (refresh tokens). Never log bodies of identity/token/login calls; redact `*token*`, `password`, `otp`,
  `secret` fields; delete capture files after use.

## Verification rubric

Raw pattern matches are candidates, not findings. Before reporting, score each candidate:

1. **Reachability** — is the component exported/referenced and the code path reachable from a
   real transition or function call? Unreferenced/dead config drops confidence sharply.
2. **Mitigation** — does schema validation, an allow-list, or role enforcement already cover
   every path to the sink?
3. **Context** — test fixtures, MockLab seeds, examples, and generated files are usually
   informational only.

Assign a **confidence score (0–100)**: Confirmed 90+, High probability 70–89, Probable 50–69,
Possible 30–49, Informational <30. Cap severity by confidence (<30 → Info; 30–49 → max
Medium; 50–69 → max High). Merge duplicates that share a root cause into one finding listing
all locations.

If the root cause is the **runtime** (a documented guarantee it breaks, not the domain's grants or
schema), report it as such and point the user to `/vnext-ai-toolkit:report-issue`; never recommend
editing the vnext / vnext-example repositories.

Common false positives in this toolkit:

- MockLab seed data and integration-test fixtures flagged as secrets or PII
- `localhost`/`host.docker.internal` URLs in dev config flagged as SSRF or untrusted hosts
- Environment-variable or secret-store references flagged as hardcoded secrets
- Schema-validated fields flagged as injection sources (validation is the mitigation —
  verify the constraint actually restricts the dangerous characters)
- Sample domains (`example.com`, `acme`) in docs and templates

## Severity and OWASP/CWE mapping

| Severity | Meaning in a vNext domain | Typical examples |
|----------|---------------------------|------------------|
| Critical | Direct compromise of the runtime or another domain's data, no auth required | Real credentials in committed config; untrusted `REF` code source; unauthenticated privileged transition |
| High | Sensitive data exposure or privilege gain with minor preconditions | Over-broad or blacklist-by-accident `queryRoles` on sensitive states; root-only `queryRoles` over a role-less SubFlow leaf; credential headers not owned by the gateway; `GetFileAsync` without an auth check; SSRF from instance data; SQL built from instance data |
| Medium | Exploitable with user interaction or unusual conditions | PII without `x-roles` / `x-masking` / `x-encryption` (Critical for regulated identifiers); `x-roles` field that is filterable; `hash` on low-entropy values; PII in logs; weakened `strictMode` |
| Low | Hardening gaps, best-practice violations | `http://` internal endpoint; unpinned dependency without known CVE |
| Info | Confidence <30, positive observations, defense-in-depth advice | Placeholder secrets in seeds; documentation gaps |

| Checklist category | OWASP Top 10 (2021) | Common CWE |
|--------------------|---------------------|------------|
| 1. Secrets | A05 Security Misconfiguration / A02 Cryptographic Failures | CWE-798 |
| 2. AuthN/AuthZ | A01 Broken Access Control / A07 Identification & Auth Failures | CWE-284, CWE-639 |
| 3. Injection / unsafe execution | A03 Injection | CWE-89, CWE-78, CWE-94, CWE-502 |
| 4. SSRF / traversal / files | A10 SSRF / A01 | CWE-918, CWE-22, CWE-434 |
| 5. Crypto / data protection | A02 Cryptographic Failures | CWE-327, CWE-319, CWE-532 |
| 6. Dependencies / supply chain | A06 Vulnerable & Outdated Components / A08 Software & Data Integrity Failures | CWE-1104, CWE-829 |
| 7. Misconfiguration | A05 Security Misconfiguration | CWE-16 |

For function/API surfaces, the OWASP API Security Top 10 (2023) analogues apply: BOLA
(API1) for instance-key access without caller constraints, and broken function-level
authorization (API5) for missing transition/function role grants — keeping in mind that the
runtime evaluates those grants only through `authorize`; the enforcing component is the gateway.
