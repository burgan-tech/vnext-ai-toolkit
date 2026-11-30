#!/usr/bin/env python3
"""Static scanner for a vNext domain package (the domain-check skill).

Reads vnext.config.json, walks the component folders and prints the measurements the
domain-check skill interprets against CHECKS.md. Read-only: never writes to the target.
Standard library only.

Usage:
  python3 scan.py [root] [--config FILE] [--schema-dir DIR] [--no-fetch] [--json]
                  [--runtime-version V]

  root          domain package root; default: walk up from the current directory to the
                first folder holding the config file (exit 2 if there is none)
  --config      config file name or path (default vnext.config.json; e.g.
                vnext.credit.config.json for a multi-domain repo)
  --schema-dir  folder holding the vnext-schema *-definition.schema.json files
  --no-fetch    never download schemas (offline / CI)
  --json        machine-readable output
  --runtime-version
                read the version gates as if the package were on runtime V (what-if before a
                bump); the config file is not changed

Enum labels (task types, trigger types, error actions, extension type/scope, function
scope, state type/subtype) are read from the domain's pinned @burgan-tech/vnext-schema at
run time. Lookup order: --schema-dir, <root>/node_modules, node_modules in parent folders,
then the plugin manifest's vnext.schemaFallbackUrl at the config's schemaVersion. A name
that cannot be resolved is printed as the raw value with a `!! ENUM:` warning.
"""
import argparse
import base64
import binascii
import collections
import glob
import json
import os
import re
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
PLUGIN_MANIFEST = os.path.join(PLUGIN_ROOT, ".claude-plugin", "plugin.json")
SCHEMA_PKG = os.path.join("node_modules", "@burgan-tech", "vnext-schema")
COMPONENT_TYPES = ("task", "workflow", "extension", "function", "schema")
SKIP_DIRS = (f"{os.sep}.meta{os.sep}", f"{os.sep}node_modules{os.sep}", f"{os.sep}.git{os.sep}")

ENUM_WARNINGS = []
SCHEMA_WARNINGS = []
PARSE_ERRORS = []

# ---------------------------------------------------------------------------
# Judgement sets. These are NOT enum tables: they are written as normalised label
# keys and resolved against the labels read from the pinned schema, so a renumbering
# cannot silently change what they match and a rename shows up as a warning.
# ---------------------------------------------------------------------------
# Task types whose latency belongs to a backend outside the runtime. StateStore and
# CacheAside are excluded on purpose (they are the fix for this cost), as are the
# in-process and runtime-to-runtime types.
OUTBOUND_TASKS = {"daprhttpendpoint", "daprbinding", "daprservice", "daprpubsub",
                  "http", "soap", "externalhttp", "daprconversation"}
# Runtime capabilities a domain package should be reaching for; reported when absent.
CAPABILITY_TASKS = ["getinstances", "statestore", "cacheaside", "fanout"]
TOKEN_TASK_RE = re.compile(r"token|oauth|login|auth", re.I)
LOCK_CONFLICT, LOCK_REJECTED = "Execution:200010", "Execution:200014"
LOCK_CODES = {LOCK_CONFLICT, LOCK_REJECTED}
FULL_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+-")
# Check 23: what keeps a .csx mapping from becoming a declarative block (runtime 0.0.107).
# Three buckets: `kalir` (a hard reason: a block cannot do it), `incele` (only soft reasons: a block
# usually can, the author decides), `aday` (no reason). Each entry: (reason, pattern over the text).
BLOCK_HARD = [
    ("secret okuma (GetSecret*)", re.compile(r"\bGetSecrets?(?:Async)?\b")),
    ("dosya okuma (GetFileAsync)", re.compile(r"\bGetFileAsync\b")),
    ("context.Related", re.compile(r"\bcontext\s*\.\s*Related\b")),
    ("DecryptAsync", re.compile(r"\bDecryptAsync\b")),
    ("InstanceQuery", re.compile(r"\bInstanceQuery\b")),
    ("Selector (event korelasyon filtresi)", re.compile(r"\bSelector\b")),
    ("dongu (for/foreach/while)", re.compile(r"\b(?:for|foreach|while)\s*\(|\bdo\s*\{")),
    ("throw", re.compile(r"\bthrow\b")),
    ("yardimci sinif (*Helper.)", re.compile(r"\b[A-Z]\w*Helpers?\s*\.")),
    ("binary yanit (byte[]/ScriptFile)", re.compile(r"\bbyte\s*\[\s*\]|\bScriptFile\b")),
    ("Mutations (blogu yok)", re.compile(r"\bMutations\b")),
    ("await (I/O)", re.compile(r"\bawait\s+(?!Task\.FromResult\b)")),
    ("harici kutuphane (using)", re.compile(r"^\s*using\s+(?!System\b|BBT\.)[\w.]+\s*;", re.M)),
]
BLOCK_SOFT = [
    ("log cagrisi (blok log satirini dusurur)", re.compile(r"\bLog(?:Information|Warning|Error|Debug|Critical|Trace)\s*\(")),
    ("ScriptBase guvenli erisim (GetPropertyValue/HasProperty/...; blokta eksik deger null)",
     re.compile(r"\b(?:GetPropertyValue|HasProperty|SetProperty|RemoveProperty|CreateObject|CreateList|GetList|AsList"
                r"|ToDictionary|List[A-Z]\w*)\s*[<(]")),
    ("try/catch", re.compile(r"\btry\s*\{")),
    ("LINQ / lambda", re.compile(r"=>\s*[^{;]*\b(?:Where|Select|Any|All|First|Sum|Count)\b|\.(?:Where|Select|Any|All|FirstOrDefault|Sum|OrderBy)\s*\(")),
]
BLOCK_MAX_IFS = 3          # up to this many `if (`: one ternary each; more: heavy branching (both soft)
BLOCK_MAX_LINES = 60       # effective code lines (no usings, comments or brace-only lines) — hard
CONFIG_RE = re.compile(r"\bGetConfigValue\s*\(")
# method declarations; the interface's own handlers (*Handler, Handle, ItemSelector) are not helpers
METHOD_RE = re.compile(r"^\s*(?:(?:public|private|protected|internal|static|async|override)\s+)+"
                       r"[\w<>\[\],?.\s]*?\b(\w+)\s*\(", re.M)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def ver(s):
    if not s:
        return None
    nums = re.findall(r"\d+", str(s))
    return tuple(int(n) for n in nums) if nums else None


def at_least(v, floor):
    """True / False when the runtime version is known, None when it is not."""
    if v is None:
        return None
    return v >= ver(floor)


def norm(label):
    """Comparable key for a schema label: lowercase alnum, trailing task/trigger/state dropped."""
    k = re.sub(r"[^a-z0-9]", "", str(label).lower())
    for suffix in ("task", "trigger", "state"):
        if k.endswith(suffix) and len(k) > len(suffix):
            k = k[: -len(suffix)]
    return k


def clean(desc):
    """'Retry (1) - Retry with ...' -> 'Retry'; 'GetInstance - The extension ...' -> 'GetInstance'."""
    s = str(desc or "").strip()
    s = re.split(r"\s+-\s+|\s+\(|\s+—\s+", s, maxsplit=1)[0].strip()
    return s


def labels(node):
    """{str(value): label} from enum+enumDescriptions, oneOf const+description, or x-enumNames."""
    if not isinstance(node, dict):
        return {}
    enum = node.get("enum")
    descs = node.get("enumDescriptions")
    if isinstance(enum, list) and isinstance(descs, list) and len(enum) == len(descs):
        return {str(v): clean(d) for v, d in zip(enum, descs)}
    one = node.get("oneOf")
    if isinstance(one, list) and one and all(isinstance(x, dict) and "const" in x for x in one):
        return {str(x["const"]): clean(x.get("description") or x.get("title") or "") for x in one}
    names = node.get("x-enumNames")
    if isinstance(enum, list) and isinstance(names, list) and len(enum) == len(names):
        return {str(v): clean(n) for v, n in zip(enum, names)}
    return {}


def node_at(doc, path):
    cur = doc
    for part in path.split("."):
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def walk(o):
    """Yield every (key, value) pair in a JSON tree."""
    if isinstance(o, dict):
        for k, v in o.items():
            yield k, v
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


def camel(key):
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", key or "") if p]
    return (parts[0][:1].lower() + parts[0][1:] + "".join(p[:1].upper() + p[1:] for p in parts[1:])) if parts else ""


# ---------------------------------------------------------------------------
# root / config / schema discovery
# ---------------------------------------------------------------------------
def find_root(root_arg, config_arg):
    name = config_arg or "vnext.config.json"
    if config_arg and (os.path.isabs(config_arg) or os.path.isfile(config_arg)) and not root_arg:
        p = os.path.abspath(config_arg)
        if os.path.isfile(p):
            return os.path.dirname(p), p
    start = os.path.abspath(root_arg or os.getcwd())
    if os.path.isfile(start):
        start = os.path.dirname(start)
    cur = start
    while True:
        cand = os.path.join(cur, os.path.basename(name) if not os.path.isabs(name) else name)
        if os.path.isfile(cand):
            return cur, cand
        parent = os.path.dirname(cur)
        if parent == cur:
            return None, None
        cur = parent


def read_manifest():
    try:
        with open(PLUGIN_MANIFEST, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def pkg_version(schemas_dir):
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(schemas_dir)), "package.json"),
                  encoding="utf-8") as fh:
            pj = json.load(fh)
        return pj.get("version") if pj.get("name") == "@burgan-tech/vnext-schema" else None
    except (OSError, ValueError):
        return None


def load_schemas(root, schema_dir, no_fetch, schema_version, manifest):
    """-> (schemas{type: doc}, source label, installed version or None)."""
    candidates = []
    if schema_dir:
        candidates.append(("--schema-dir", schema_dir))
    candidates.append(("node_modules", os.path.join(root, SCHEMA_PKG, "schemas")))
    cur = os.path.dirname(root)
    while True:
        candidates.append(("ust klasor node_modules", os.path.join(cur, SCHEMA_PKG, "schemas")))
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    for label, d in candidates:
        if not os.path.isfile(os.path.join(d, "workflow-definition.schema.json")):
            if label == "--schema-dir":
                SCHEMA_WARNINGS.append(f"--schema-dir icinde workflow-definition.schema.json yok: {d}")
            continue
        out = {}
        for t in COMPONENT_TYPES:
            p = os.path.join(d, f"{t}-definition.schema.json")
            try:
                with open(p, encoding="utf-8") as fh:
                    out[t] = json.load(fh)
            except (OSError, ValueError) as e:
                SCHEMA_WARNINGS.append(f"okunamadi: {p} ({e.__class__.__name__})")
        return out, f"{label}: {os.path.abspath(d)}", pkg_version(d)

    tmpl = (manifest.get("vnext") or {}).get("schemaFallbackUrl")
    if no_fetch:
        SCHEMA_WARNINGS.append("yerel vnext-schema bulunamadi ve --no-fetch verildi")
        return {}, "yok", None
    if not tmpl:
        SCHEMA_WARNINGS.append("yerel vnext-schema yok; plugin.json vnext.schemaFallbackUrl okunamadi")
        return {}, "yok", None
    if not schema_version:
        SCHEMA_WARNINGS.append("yerel vnext-schema yok ve config'te schemaVersion yok; indirilemez")
        return {}, "yok", None
    out = {}
    for t in COMPONENT_TYPES:
        url = tmpl.replace("{schemaVersion}", str(schema_version)).replace("{componentType}", t)
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                out[t] = json.loads(r.read().decode("utf-8"))
        except Exception as e:  # network errors of every flavour
            SCHEMA_WARNINGS.append(f"indirilemedi: {url} ({e.__class__.__name__})")
    if not out:
        return {}, "yok", None
    return out, f"indirildi: {tmpl.replace('{schemaVersion}', str(schema_version))}", str(schema_version)


class Enums:
    """Enum labels resolved from the loaded schemas; nothing is hardcoded."""

    SOURCES = {
        "TaskType": ("task", "properties.attributes.properties.type"),
        "TriggerType": ("workflow", "definitions.triggerType"),
        "ErrorAction": ("workflow", "definitions.errorAction"),
        "StateType": ("workflow", "definitions.stateType"),
        "StateSubType": ("workflow", "definitions.stateSubType"),
        "ExtensionType": ("extension", "properties.attributes.properties.type"),
        "ExtensionScope": ("extension", "properties.attributes.properties.scope"),
        "FunctionScope": ("function", "properties.attributes.properties.scope"),
    }

    def __init__(self, schemas):
        self.map = {}
        for name, (ctype, path) in self.SOURCES.items():
            lab = labels(node_at(schemas.get(ctype) or {}, path))
            if not lab:
                ENUM_WARNINGS.append(f"{name} çözülemedi ({ctype}-definition.schema.json#{path})")
            self.map[name] = lab
        self._seen_unknown = set()

    def label(self, name, value):
        if value is None:
            return None
        lab = self.map.get(name) or {}
        v = str(value)
        if v in lab:
            return lab[v]
        if lab and (name, v) not in self._seen_unknown:
            self._seen_unknown.add((name, v))
            ENUM_WARNINGS.append(f"{name} degeri {v!r} pinlenen semada yok")
        return "?"

    def key(self, name, value):
        lbl = self.label(name, value)
        return norm(lbl) if lbl and lbl != "?" else None

    def codes(self, name, *keys):
        """Values whose normalised label is (or, with a leading '~', contains) one of keys."""
        out = set()
        for v, lbl in (self.map.get(name) or {}).items():
            k = norm(lbl)
            for want in keys:
                if (want.startswith("~") and want[1:] in k) or k == want:
                    out.add(v)
        return out

    def require(self, name, *keys):
        vals = self.codes(name, *keys)
        if self.map.get(name) and not vals:
            ENUM_WARNINGS.append(f"{name} icinde bulunamayan etiket: {', '.join(keys)}")
        return vals


# ---------------------------------------------------------------------------
# component loading
# ---------------------------------------------------------------------------
TEXT = {}


def read_text(p):
    if p not in TEXT:
        try:
            with open(p, encoding="utf-8-sig") as fh:
                TEXT[p] = fh.read()
        except OSError:
            TEXT[p] = ""
    return TEXT[p]


def load_json(p):
    try:
        return json.loads(read_text(p))
    except ValueError as e:
        PARSE_ERRORS.append(f"{p}: {e.__class__.__name__}")
        return None


def skip(p):
    return any(s in p for s in SKIP_DIRS)


def files(base, pattern):
    return sorted(f for f in glob.glob(os.path.join(base, "**", pattern), recursive=True) if not skip(f))


def components(croot, sub):
    out = []
    for f in files(os.path.join(croot, sub), "*.json"):
        d = load_json(f)
        if isinstance(d, dict) and d.get("key") and isinstance(d.get("attributes"), dict):
            out.append((f, d))
    return out


def ref_key(ref, by_stem):
    """Task/workflow key from an explicit reference or a {ref: path} reference."""
    if not isinstance(ref, dict):
        return None
    if ref.get("key"):
        return ref["key"]
    r = ref.get("ref")
    if r:
        stem = os.path.splitext(os.path.basename(r))[0]
        return by_stem.get(stem, stem)
    return None


def state_views(state):
    v = state.get("view")
    out = [v] if isinstance(v, dict) else []
    out += [x for x in (state.get("views") or []) if isinstance(x, dict)]
    return out


def view_extensions(views):
    names = []
    for v in views:
        for k, val in walk(v):
            if k == "extensions" and isinstance(val, list):
                names += [x for x in val if isinstance(x, str)]
    return names


def transitions_of(attrs):
    """(origin, transition) for every transition a workflow defines."""
    for s in attrs.get("states") or []:
        for t in s.get("transitions") or []:
            yield s.get("key"), t
    for t in attrs.get("sharedTransitions") or []:
        yield "shared", t
    for name in ("startTransition", "cancel", "exit", "updateData"):
        t = attrs.get(name)
        if isinstance(t, dict):
            yield name, t


def hooks_of(attrs):
    """(state, hook, [entries]) for every task list a workflow defines."""
    for s in attrs.get("states") or []:
        for h in ("onEntries", "onExits", "onExecutionTasks"):
            if s.get(h):
                yield s.get("key"), h, s.get(h)
        for t in s.get("transitions") or []:
            if t.get("onExecutionTasks"):
                yield s.get("key"), f"transition:{t.get('key')}", t["onExecutionTasks"]
    for origin, t in transitions_of({k: v for k, v in attrs.items() if k != "states"}):
        if t.get("onExecutionTasks"):
            yield origin, f"transition:{t.get('key')}", t["onExecutionTasks"]


EVERYONE = "$Everyone"
# Reading the role header by hand; context.Caller (0.0.105) is the resolved set under both providers.
ROLE_HEADER_RE = re.compile(r"Headers\s*(?:\.\s*role\b|\[\s*\"role\"\s*\]|,\s*\"role\")", re.I)
CALLER_UNAVAILABLE = {"IMapping", "ITransitionMapping", "IEventMapping", "ICacheKeyMapping", "IOutputHandler"}
CALLER_RULES = {"IConditionMapping", "ITimerMapping", "ISubFlowMapping"}
# Instance-bound leaves: they never match in the workflow-scoped start check (authorize?type=instance).
INSTANCE_BOUND_RE = re.compile(r"^\$(InstanceStarter|PreviousUser|InstanceBehalfOfStarter|PreviousBehalfOfUser)$"
                               r"|^\$(user|userBehalfOf|role)\.")


def rule_entries(slot, wrapper):
    """Entries of a rule-based slot: a plain list or the wrapped {wrapper: [...]} form; [] otherwise."""
    if isinstance(slot, list):
        return [e for e in slot if isinstance(e, dict)]
    if isinstance(slot, dict) and isinstance(slot.get(wrapper), list):
        return [e for e in slot[wrapper] if isinstance(e, dict)]
    return []


def no_fallback(entries):
    """True when a rule-based list has entries and none of them is rule-less (no catch-all)."""
    return bool(entries) and all(e.get("rule") for e in entries)


def grant_roles(grant):
    """Role names a single grant names (role, or allOf/anyOf children)."""
    if not isinstance(grant, dict):
        return []
    if isinstance(grant.get("role"), str):
        return [grant["role"]]
    out = []
    for k in ("allOf", "anyOf"):
        out += [c.get("role") for c in grant.get(k) or [] if isinstance(c, dict) and isinstance(c.get("role"), str)]
    return out


# ---------------------------------------------------------------------------
# the scan
# ---------------------------------------------------------------------------
def scan(root, cfg_path, schema_dir, no_fetch, runtime_override=None):
    manifest = read_manifest()
    mv = manifest.get("vnext") or {}
    cfg = load_json(cfg_path) or {}
    configured_rt = cfg.get("runtimeVersion")
    if runtime_override:
        cfg["runtimeVersion"] = runtime_override
    paths = cfg.get("paths") or {}
    croot = os.path.join(root, paths.get("componentsRoot", "."))
    rt = ver(cfg.get("runtimeVersion"))
    schemas, source, installed = load_schemas(root, schema_dir, no_fetch, cfg.get("schemaVersion"), manifest)
    if installed and cfg.get("schemaVersion") and installed != str(cfg.get("schemaVersion")):
        SCHEMA_WARNINGS.append(f"kurulu vnext-schema {installed} != config schemaVersion {cfg.get('schemaVersion')}"
                               " — etiketler kurulu paketten okundu")
    E = Enums(schemas)
    AUTO = E.require("TriggerType", "automatic")
    EVENT = E.require("TriggerType", "event")
    FINAL = E.require("StateType", "final")
    WIZARD = E.require("StateType", "wizard")
    BLOCKING_SUB = E.require("StateSubType", "~suspended", "busy", "human")
    INSTANCE_SCOPE = E.require("FunctionScope", "instance")
    GLOBAL_EXT = E.codes("ExtensionType", "global", "globalandrequested")
    RETRY = E.require("ErrorAction", "retry")
    outbound_found = {norm(l) for l in (E.map.get("TaskType") or {}).values()}
    if E.map.get("TaskType"):
        missing = sorted(OUTBOUND_TASKS - outbound_found)
        if missing:
            ENUM_WARNINGS.append(f"TaskType icinde bulunamayan etiket: {missing} — dis cagri kumesi eksik eslesir")

    def is_auto(t):
        return str(t.get("triggerType")) in AUTO

    # task types whose config schema carries timeoutSeconds (derived, not listed)
    timeout_capable = set()
    for br in node_at(schemas.get("task") or {}, "properties.attributes.allOf") or []:
        ty = node_at(br, "if.properties.type") or {}
        vals = [ty["const"]] if "const" in ty else (ty.get("enum") or [])
        if "timeoutSeconds" in (node_at(br, "then.properties.config.properties") or {}):
            timeout_capable |= {str(v) for v in vals}

    gates = {"runtime": cfg.get("runtimeVersion"),
             "ge_0_0_94": at_least(rt, "0.0.94"), "ge_0_0_99": at_least(rt, "0.0.99"),
             "ge_0_0_100": at_least(rt, "0.0.100"), "ge_0_0_104": at_least(rt, "0.0.104"),
             "ge_0_0_105": at_least(rt, "0.0.105"), "ge_0_0_106": at_least(rt, "0.0.106"),
             "ge_0_0_107": at_least(rt, "0.0.107"),
             "schema_ge_0_0_61": at_least(ver(cfg.get("schemaVersion")), "0.0.61")}
    out = {
        "root": root, "config": os.path.relpath(cfg_path, root),
        "domain": cfg.get("domain"),
        "runtimeVersion": cfg.get("runtimeVersion"), "schemaVersion": cfg.get("schemaVersion"),
        "runtimeVersionConfigured": configured_rt, "runtimeVersionOverridden": bool(runtime_override),
        "toolkitKnownRuntimeVersion": mv.get("knownRuntimeVersion"),
        "toolkitKnownSchemaVersion": mv.get("knownSchemaVersion"),
        "schemaSource": source, "schemaInstalledVersion": installed,
        "gates": gates,
    }

    # ---- tasks -------------------------------------------------------------
    task_comps = components(croot, paths.get("tasks", "Tasks"))
    by_stem = {os.path.splitext(os.path.basename(f))[0]: d["key"] for f, d in task_comps}
    tasks, ttypes, notimeout = {}, collections.Counter(), []
    signatures = collections.defaultdict(list)
    cache_kx = []
    for f, d in task_comps:
        a = d["attributes"]
        t = str(a.get("type"))
        c = a.get("config") if isinstance(a.get("config"), dict) else {}
        k = E.key("TaskType", t)
        url = c.get("url") or c.get("methodName") or c.get("path") or ""
        tasks[d["key"]] = {"type": t, "label": E.label("TaskType", t), "norm": k, "file": f,
                           "timeout": c.get("timeoutSeconds"), "url": url,
                           "outbound": k in OUTBOUND_TASKS}
        ttypes[f"{t} {E.label('TaskType', t)}"] += 1
        if c:
            signatures[(t, json.dumps(c, sort_keys=True, ensure_ascii=False))].append(d["key"])
        if k in OUTBOUND_TASKS and t in timeout_capable and c.get("timeoutSeconds") is None:
            notimeout.append(d["key"])
        if k == "cacheaside" and "keyExpression" in c:
            cache_kx.append(d["key"])
    out["tasks"] = {"total": len(tasks), "byType": dict(ttypes), "missingTimeout": sorted(notimeout),
                    "timeoutCapableTypes": sorted(timeout_capable, key=lambda x: int(x) if x.isdigit() else 0)}
    out["duplicateTasks"] = sorted((sorted(v) for v in signatures.values() if len(v) > 1), key=lambda g: g[0])
    present = {v["norm"] for v in tasks.values()}
    out["unusedCapabilities"] = [f"{v} {lbl}" for v, lbl in sorted((E.map.get("TaskType") or {}).items(),
                                                                   key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0)
                                 if norm(lbl) in CAPABILITY_TASKS and norm(lbl) not in present]
    out["cacheAside"] = {"count": sum(1 for v in tasks.values() if v["norm"] == "cacheaside"),
                         "keyExpression": sorted(cache_kx)}
    dom = cfg.get("domain")
    out["selfCalls"] = sorted(k for k, v in tasks.items() if v["outbound"] and dom and f"/{dom}/" in v["url"])
    out["instanceScopedReads"] = sorted(k for k, v in tasks.items()
                                        if re.search(r"/instances/[^/?]+/functions/", v["url"]))

    # ---- workflows ---------------------------------------------------------
    wf_comps = components(croot, paths.get("workflows", "Workflows"))
    wf_by_stem = {os.path.splitext(os.path.basename(f))[0]: d["key"] for f, d in wf_comps}
    wfs, subedges, eb = [], [], collections.Counter()
    slot_collisions, tmpl = [], collections.Counter()
    token_use = collections.Counter()
    exec_auto = []
    for f, d in wf_comps:
        a = d["attributes"]
        states = [s for s in (a.get("states") or []) if isinstance(s, dict)]
        tt = collections.Counter()
        exec_trans = collections.Counter()
        for origin, tr in transitions_of(a):
            lbl = E.label("TriggerType", tr.get("triggerType"))
            tt[norm(lbl) if lbl and lbl != "?" else f"?{tr.get('triggerType')}"] += 1
            if tr.get("executionType"):
                exec_trans[tr["executionType"]] += 1
                if is_auto(tr):
                    exec_auto.append(f"{d['key']}::{origin}->{tr.get('key')}")
        decision, multihook, cumulative, nettouch = [], {}, 0, 0
        for s in states:
            trs = s.get("transitions") or []
            sf = s.get("subFlow") if isinstance(s.get("subFlow"), dict) else None
            if sf:
                subedges.append((d["key"], s.get("key"), ref_key(sf.get("process"), wf_by_stem), sf.get("type")))
            has_hooks = any(s.get(h) for h in ("onEntries", "onExits", "onExecutionTasks")) or \
                any(t.get("onExecutionTasks") for t in trs)
            if not state_views(s) and not has_hooks and not sf and trs and all(is_auto(t) for t in trs):
                decision.append(s.get("key"))
            tmpl[(s.get("stateType"), s.get("subType"), len(trs),
                  tuple(sorted(ref_key(e.get("task"), by_stem) or "" for h in ("onEntries", "onExits")
                               for e in (s.get(h) or []))), bool(state_views(s)))] += 1
        for origin, hook, entries in hooks_of(a):
            lst, slots = [], collections.defaultdict(list)
            for e in entries:
                if not isinstance(e, dict):
                    continue
                tk = ref_key(e.get("task"), by_stem)
                lst.append((e.get("order"), tk))
                slots[(e.get("order"), e.get("variableKey") or camel(tk))].append(tk)
                info = tasks.get(tk)
                if info and info["outbound"]:
                    nettouch += 1
                    cumulative += info["timeout"] or 0
                if tk and TOKEN_TASK_RE.search(tk):
                    token_use[tk] += 1
            for (order, slot), tks in slots.items():
                if len(tks) > 1:
                    slot_collisions.append({"where": f"{d['key']}::{origin}::{hook}", "order": order,
                                            "slot": slot, "tasks": tks})
            if len(lst) >= 2:
                multihook[f"{origin}::{hook}"] = lst
        # error boundary actions anywhere in the definition
        has_eb = False
        for k, v in walk(a):
            if k == "errorBoundary" and isinstance(v, dict):
                for rule in v.get("onError") or []:
                    if isinstance(rule, dict) and "action" in rule:
                        eb[str(rule["action"])] += 1
                        has_eb = True
        txt = read_text(f)
        wfs.append({
            "key": d["key"], "type": a.get("type"), "file": f, "states": len(states),
            "transitions": sum(tt.values()), "trigger": dict(tt),
            "executionType": a.get("executionType"), "transitionExecutionType": dict(exec_trans),
            "history": a.get("history"),
            "decisionOnlyStates": decision, "multiTaskHooks": multihook,
            "networkCalls": nettouch, "cumulativeTimeoutSeconds": cumulative,
            "longestAutoChain": longest_auto_chain(states, is_auto), "hasTimeout": bool(a.get("timeout")),
            "selfTargets": len(re.findall(r'"target"\s*:\s*"\$self"', txt)),
            "loadData": len(re.findall(r'"loadData"\s*:\s*true', txt)),
            "signature": sorted(s.get("key") or "" for s in states),
            "hasErrorBoundary": has_eb,
            "functionCacheTtl": node_at(a, "config.functionCache.ttlSeconds"),
            "schema": ref_key(a.get("schema"), {}) if isinstance(a.get("schema"), dict) else None,
            "_attrs": a,
        })
    wf_index = {w["key"]: w for w in wfs}
    out["subflowEdges"] = subedges
    out["subflowTypes"] = dict(collections.Counter(str(e[3]) for e in subedges))
    out["missingSubflowTargets"] = sorted({e[2] for e in subedges if e[2]} - set(wf_index))
    out["errorBoundaryActions"] = {f"{k} {E.label('ErrorAction', k)}": v
                                   for k, v in sorted(eb.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0)}
    out["retryUsed"] = sum(v for k, v in eb.items() if k in RETRY)
    out["workflowsWithoutErrorBoundary"] = sorted(w["key"] for w in wfs if not w["hasErrorBoundary"])
    event_keys = {norm(E.map["TriggerType"][c]) for c in EVENT}
    out["eventTransitions"] = sum(n for w in wfs for k, n in w["trigger"].items() if k in event_keys)
    out["selfTargets"] = sum(w["selfTargets"] for w in wfs)
    out["loadDataTotal"] = sum(w["loadData"] for w in wfs)
    out["slotCollisions"] = slot_collisions
    out["executionTypeOnAutomatic"] = exec_auto
    out["executionTypeUsed"] = sorted(w["key"] for w in wfs if w["executionType"] or w["transitionExecutionType"])
    out["tokenTaskHooks"] = dict(token_use)
    bysig = collections.defaultdict(list)
    for w in wfs:
        if len(w["signature"]) > 1:
            bysig[tuple(w["signature"])].append(w["key"])
    out["duplicateWorkflows"] = [v for v in bysig.values() if len(v) > 1]
    out["stateTemplates"] = [{"count": c, "stateType": k[0], "subType": k[1], "transitions": k[2],
                              "tasks": [x for x in k[3] if x]} for k, c in tmpl.most_common(5) if c >= 3]

    # ---- check 20: history none eligibility --------------------------------
    hist = {"eligible": [], "alreadyNone": [], "noneButIneligible": {}, "reasons": {}, "withChild": {}}
    if not (AUTO and FINAL):
        hist["skipped"] = "TriggerType/StateType etiketleri cozulemedi"
    else:
        memo = {}

        def eligibility(w, stack=()):
            if w["key"] in memo:
                return memo[w["key"]]
            a, why = w["_attrs"], []
            for fld in ("timeout", "cancel", "exit", "updateData"):
                if a.get(fld):
                    why.append(fld)
            if a.get("sharedTransitions"):
                why.append("sharedTransitions")
            states = [s for s in (a.get("states") or []) if isinstance(s, dict)]
            finals = {s.get("key") for s in states if str(s.get("stateType")) in FINAL}
            if not finals:
                why.append("Finish state yok")
            graph = {}
            for s in states:
                if str(s.get("stateType")) in WIZARD:
                    why.append(f"wizard state {s.get('key')}")
                if str(s.get("subType")) in BLOCKING_SUB:
                    why.append(f"subType {E.label('StateSubType', s.get('subType'))} ({s.get('key')})")
                if node_at(s, "interaction.longPoll"):
                    why.append(f"longPoll ({s.get('key')})")
                trs = s.get("transitions") or []
                if any(not is_auto(t) for t in trs):
                    why.append(f"otomatik olmayan transition ({s.get('key')})")
                if s.get("key") not in finals and not trs:
                    why.append(f"cikissiz state ({s.get('key')})")
                graph[s.get("key")] = {t.get("target") for t in trs if t.get("target") not in (None, "$self")}
                sf = s.get("subFlow") if isinstance(s.get("subFlow"), dict) else None
                if sf:
                    if node_at(sf, "overrides.timeout"):
                        why.append(f"subFlow timeout override ({s.get('key')})")
                    child = ref_key(sf.get("process"), wf_by_stem)
                    cw = wf_index.get(child)
                    if str(sf.get("type")) == "S":
                        # a 'none' parent's S child must itself be 'none' (checked at start)
                        if cw is None:
                            why.append(f"S child {child} domain disi, kontrol edilemedi")
                        elif cw["history"] != "none":
                            if w["history"] == "none":
                                why.append(f"S child {child} history none degil")
                            elif child in stack or not eligibility(cw, stack + (w["key"],))[0]:
                                why.append(f"S child {child} none olamaz")
                            else:
                                hist["withChild"].setdefault(w["key"], []).append(child)
            # every non-final state must reach a final one
            reach = set(finals)
            changed = True
            while changed:
                changed = False
                for k, tg in graph.items():
                    if k not in reach and tg & reach:
                        reach.add(k)
                        changed = True
            stuck = sorted(k for k in graph if k not in reach)
            if finals and stuck:
                why.append(f"Finish'e ulasamayan state: {', '.join(map(str, stuck[:5]))}")
            res = (not why, why)
            memo[w["key"]] = res
            return res

        for w in wfs:
            ok, why = eligibility(w)
            if w["history"] == "none":
                hist["alreadyNone"].append(w["key"])
                if not ok:
                    hist["noneButIneligible"][w["key"]] = why
            elif ok:
                hist["eligible"].append(w["key"])
            else:
                hist["reasons"][w["key"]] = why[:4]
    out["historyNone"] = hist

    # ---- extensions --------------------------------------------------------
    exts = []
    for f, d in components(croot, paths.get("extensions", "Extensions")):
        a = d["attributes"]
        tk = ref_key(node_at(a, "task.task"), by_stem) or ref_key(a.get("task"), by_stem)
        info = tasks.get(tk) or {}
        exts.append({"key": d["key"], "type": E.label("ExtensionType", a.get("type")),
                     "scope": E.label("ExtensionScope", a.get("scope")),
                     "global": str(a.get("type")) in GLOBAL_EXT, "task": tk,
                     "taskType": info.get("label"), "network": bool(info.get("outbound"))})
    out["extensions"] = exts
    ext_net = {e["key"] for e in exts if e["network"]}
    perstate, attach = [], collections.Counter()
    for w in wfs:
        for s in w["_attrs"].get("states") or []:
            if not isinstance(s, dict):
                continue
            views = state_views(s)
            names = set(view_extensions(views))
            for n in names:
                attach[n] += 1
            netset = sorted(names & ext_net)
            if netset:
                perstate.append({"workflow": w["key"], "state": s.get("key"), "views": len(views),
                                 "networkExtensions": netset, "callsPerRead": len(netset)})
    out["extensionAttachments"] = dict(attach)
    out["extensionHotStates"] = perstate
    out["globalNetworkExtensions"] = sorted(e["key"] for e in exts if e["global"] and e["network"])

    # ---- functions ---------------------------------------------------------
    fns = []
    for f, d in components(croot, paths.get("functions", "Functions")):
        a = d["attributes"]
        entries = []
        if isinstance(a.get("task"), dict):
            entries.append(a["task"])
        entries += [e for e in (a.get("onExecutionTasks") or []) if isinstance(e, dict)]
        tks = [ref_key(e.get("task"), by_stem) for e in entries]
        slots = collections.Counter(e.get("variableKey") or camel(tk) for e, tk in zip(entries, tks))
        for slot, n in slots.items():
            if n > 1:
                slot_collisions.append({"where": f"function:{d['key']}", "order": "*", "slot": slot,
                                        "tasks": [tk for e, tk in zip(entries, tks)
                                                  if (e.get("variableKey") or camel(tk)) == slot]})
        fns.append({"key": d["key"], "scope": a.get("scope"), "scopeLabel": E.label("FunctionScope", a.get("scope")),
                    "tasks": tks, "taskTypes": [(tasks.get(tk) or {}).get("label") for tk in tks],
                    "executionLog": a.get("executionLog"), "cache": bool(a.get("cache")),
                    "cacheKeyExpression": bool(node_at(a, "cache.keyExpression"))})
    out["functions"] = fns
    out["instanceScopedFunctions"] = sorted(fn["key"] for fn in fns if str(fn["scope"]) in INSTANCE_SCOPE)
    out["executionLogFunctions"] = sorted(fn["key"] for fn in fns if fn["executionLog"] == "E")
    out["cachedFunctions"] = sorted(fn["key"] for fn in fns if fn["cache"])
    out["workflowFunctionCache"] = {w["key"]: w["functionCacheTtl"] for w in wfs if w["functionCacheTtl"] is not None}

    # ---- schemas: binding, x-indexed, x-computed --------------------------
    sch_comps = components(croot, paths.get("schemas", "Schemas"))
    bound_master = {w["schema"] for w in wfs if w["schema"]}
    unindexed, computed, computed_server, indexed = [], collections.Counter(), [], 0
    for f, d in sch_comps:
        a = d["attributes"]
        is_master = a.get("type") == "master" or d["key"] in bound_master
        if not is_master:
            continue
        for path, prop in schema_props(a.get("schema") or {}):
            if not isinstance(prop, dict):
                continue
            if "x-computed" in prop:
                computed[d["key"]] += 1
                if node_at(prop, "x-computed.evaluatedBy") == "server":
                    computed_server.append(f"{d['key']}:{path}")
            if prop.get("x-indexed") is True:
                indexed += 1
            queried = prop.get("x-filterOperators") or prop.get("x-sortable") is True
            scalar = prop.get("type") in ("string", "number", "integer", "boolean") or \
                (isinstance(prop.get("type"), list) and set(prop["type"]) - {"null"} <= {"string", "number", "integer", "boolean"})
            if queried and scalar and prop.get("x-indexed") is not True:
                unindexed.append({"schema": d["key"], "field": path,
                                  "filter": bool(prop.get("x-filterOperators")), "sort": prop.get("x-sortable") is True,
                                  "masterType": a.get("type")})
    out["unindexedQueryFields"] = unindexed
    out["indexedFields"] = indexed
    out["computedFields"] = {"total": sum(computed.values()), "bySchema": dict(computed),
                             "evaluatedByServer": computed_server}
    bound = nulls = 0
    for w in wfs:
        for _, tr in transitions_of(w["_attrs"]):
            if "schema" in tr:
                if isinstance(tr["schema"], dict):
                    bound += 1
                elif tr["schema"] is None:
                    nulls += 1
    out["schemaBinding"] = {"bound": bound, "null": nulls}

    # ---- check 21: behaviour changes 0.0.104 / 0.0.105 ---------------------
    up = {"inputSchemaNoFallback": [], "transitionSchemas": [], "transitionSchemasNoFallback": [],
          "fanOutItemFailedRefs": [], "hideFromAllPair": [], "everyoneUses": [], "everyoneMisplaced": [],
          "everyoneMiscased": [], "startRolesInstanceBoundOnly": [], "roleHeaderParsing": [],
          "callerWhereUnavailable": [], "callerUnguarded": [], "callerUses": []}
    for f, d in components(croot, paths.get("functions", "Functions")):
        if no_fallback(rule_entries(d["attributes"].get("inputSchema"), "schemas")):
            up["inputSchemaNoFallback"].append(d["key"])
    for w in wfs:
        a = w["_attrs"]
        for origin, tr in transitions_of(a):
            ents = rule_entries(tr.get("schemas"), "schemas")
            if ents:
                where = f"{w['key']}::{origin}->{tr.get('key')}"
                up["transitionSchemas"].append(where)
                if no_fallback(ents):
                    up["transitionSchemasNoFallback"].append(where)
        st = a.get("startTransition") if isinstance(a.get("startTransition"), dict) else {}
        allows = [g for g in st.get("roles") or [] if isinstance(g, dict) and g.get("grant") == "allow"]
        if allows and all(grant_roles(g) and all(INSTANCE_BOUND_RE.search(r or "") for r in grant_roles(g))
                          for g in allows):
            up["startRolesInstanceBoundOnly"].append(w["key"])
    everyone_files = set()
    for f in files(croot, "*.json"):
        try:
            doc = json.loads(read_text(f))
        except ValueError:
            continue  # already reported by the component pass
        rel = os.path.relpath(f, root)
        for k, v in walk(doc):
            if k in ("x-masking", "x-encryption") and isinstance(v, dict):
                if any(EVERYONE in grant_roles(g) for g in v.get("roles") or []):
                    up["everyoneMisplaced"].append(f"{rel} ({k}.roles)")
            if k == "rowSecurity" and isinstance(v, dict):
                for rule in v.get("rules") or []:
                    if isinstance(rule, dict) and EVERYONE in (rule.get("roles") or []):
                        up["everyoneMisplaced"].append(f"{rel} (rowSecurity)")
            if k in ("x-roles", "roles", "queryRoles") and isinstance(v, list):
                names = [r for g in v for r in grant_roles(g)]
                if EVERYONE in names:
                    everyone_files.add(rel)
                if any(r.lower() == EVERYONE.lower() and r != EVERYONE for r in names):
                    up["everyoneMiscased"].append(rel)
                if k == "x-roles":
                    pairs = {(g.get("grant"), g.get("role")) for g in v if isinstance(g, dict)}
                    if ("deny", "$InstanceStarter") in pairs and ("allow", "$InstanceStarter") in pairs:
                        up["hideFromAllPair"].append(rel)
    up["everyoneUses"] = sorted(everyone_files)
    for key in ("everyoneMisplaced", "everyoneMiscased", "hideFromAllPair"):
        up[key] = sorted(set(up[key]))
    up["fanOutItemFailedRefs"] = sorted(os.path.relpath(f, root) for f in files(croot, "*.csx")
                                        if "FanOut:ItemFailed" in read_text(f))
    # context.Caller (0.0.105): resolved roles in rule scripts; unavailable in task/transition/event mappings
    for f in files(croot, "*.csx"):
        txt, rel = read_text(f), os.path.relpath(f, root)
        if ROLE_HEADER_RE.search(txt):
            up["roleHeaderParsing"].append(rel)
        if not re.search(r"\bcontext\.Caller\b", txt):
            continue
        up["callerUses"].append(rel)
        ifaces = set(re.findall(r"\b(I(?:Mapping|TransitionMapping|EventMapping|CacheKeyMapping|OutputHandler|"
                                r"ConditionMapping|TimerMapping|SubFlowMapping))\b", txt))
        if ifaces & CALLER_UNAVAILABLE and not ifaces & CALLER_RULES:
            up["callerWhereUnavailable"].append(rel)
        if ifaces & {"IConditionMapping", "ITimerMapping", "ISubFlowMapping"} and not re.search(r"Caller\s*\.\s*IsAvailable\b", txt):
            up["callerUnguarded"].append(rel)
    out["upgrade"] = up

    # ---- check 22: resource lock / floating versions (0.0.106) -------------
    lk = {"lockTransitions": [], "lockTtlNonPositive": [], "lockRejectUses": [], "lockExtendUses": [],
          "lockRetryRules": [], "lockStateBoundaryUnavailable": [], "lockBoundaryTargetHasLock": [],
          "lockBoundaryReroutes": [], "floatingRefs": 0, "floatingRefFiles": []}

    def names_lock_code(rule):
        return any(str(c) in LOCK_CODES for c in rule.get("errorCodes") or [])

    def avail_from(a, tkey, skey):
        for s_ in a.get("states") or []:
            if isinstance(s_, dict) and s_.get("key") == skey and \
                    any(isinstance(t, dict) and t.get("key") == tkey for t in s_.get("transitions") or []):
                return True
        for t in a.get("sharedTransitions") or []:
            if isinstance(t, dict) and t.get("key") == tkey:
                ai = t.get("availableIn") or []
                return not ai or any((x.get("state") if isinstance(x, dict) else x) == skey for x in ai)
        return any(isinstance(a.get(n), dict) and a[n].get("key") == tkey for n in ("cancel", "exit", "updateData"))

    for w in wfs:
        a = w["_attrs"]
        locked = {}
        for origin, tr in transitions_of(a):
            rl = tr.get("resourceLock")
            if not isinstance(rl, dict):
                continue
            where = f"{w['key']}::{origin}->{tr.get('key')}"
            locked[tr.get("key")] = where
            lk["lockTransitions"].append(where)
            action, ttl = rl.get("action"), rl.get("ttlSeconds", 300)
            if action != "Release" and isinstance(ttl, (int, float)) and ttl <= 0:
                lk["lockTtlNonPositive"].append(where)
            if rl.get("onConflict") == "Reject":
                lk["lockRejectUses"].append(where)
            if action == "Extend":
                lk["lockExtendUses"].append(where)
        boundaries = [(None, a.get("errorBoundary"))] + \
            [(s_.get("key"), s_.get("errorBoundary")) for s_ in a.get("states") or [] if isinstance(s_, dict)]
        for skey, b in boundaries:
            if not isinstance(b, dict):
                continue
            for i, rule in enumerate(b.get("onError") or []):
                if not isinstance(rule, dict):
                    continue
                where = f"{w['key']}::{skey or 'workflow'}.onError[{i}]"
                lockrule, target = names_lock_code(rule), rule.get("transition")
                if lockrule and str(rule.get("action")) in RETRY:
                    lk["lockRetryRules"].append(where)
                if not target:
                    continue
                if lockrule and LOCK_CONFLICT in [str(c) for c in rule.get("errorCodes") or []]:
                    lk["lockBoundaryReroutes"].append(f"{where} -> {target}")
                if lockrule and skey and not avail_from(a, target, skey):
                    lk["lockStateBoundaryUnavailable"].append(f"{where} -> {target}")
                if target in locked:
                    lk["lockBoundaryTargetHasLock"].append(f"{where} -> {target}")
    # floating component references (known issue floating-version-resolution-loads-every-version, fixed 0.0.106)
    for f in files(croot, "*.json"):
        try:
            doc = json.loads(read_text(f))
        except ValueError:
            continue
        n = sum(1 for node in ref_nodes(doc, top=True) if not FULL_VERSION_RE.match(str(node.get("version") or "")))
        if n:
            lk["floatingRefs"] += n
            lk["floatingRefFiles"].append(os.path.relpath(f, root))
    out["resourceLock"] = lk

    # ---- check 23: .csx mappings a declarative block can replace (0.0.107) ---
    out["blockMigration"] = block_migration(root, croot, paths, wfs, tasks, by_stem, E, is_auto)

    # ---- check 24: behaviour changes of 0.0.107 -----------------------------
    out["behaviour107"] = behaviour_107(root, croot, wfs, tasks, by_stem, E)

    # ---- orphans -----------------------------------------------------------
    all_json = files(croot, "*.json")
    csx_files = files(croot, "*.csx")
    for label, sub in (("views", paths.get("views", "Views")), ("schemas", paths.get("schemas", "Schemas")),
                       ("tasks", paths.get("tasks", "Tasks"))):
        defined = {d["key"]: f for f, d in components(croot, sub)}
        folder = os.path.join(croot, sub) + os.sep
        others = " ".join(read_text(f) for f in all_json + csx_files if not f.startswith(folder))
        # a task referenced only by another task (CacheAside sourceTask, FanOut task) still counts
        if label == "tasks":
            others += " ".join(read_text(f) for f in defined.values())
        out[f"{label}Orphans"] = {"defined": len(defined),
                                  "unreferenced": sorted(k for k, f in defined.items()
                                                         if others.count(f'"{k}"') - (1 if label == "tasks" else 0) <= 0
                                                         and os.path.splitext(os.path.basename(f))[0] + ".json" not in others)}

    # ---- scripts -----------------------------------------------------------
    cs = sorted(((os.path.getsize(f), f) for f in csx_files), reverse=True)
    out["scripts"] = {"count": len(cs), "totalKB": round(sum(s for s, _ in cs) / 1024, 1),
                      "largest": [{"bytes": s, "file": f} for s, f in cs[:10]]}
    csx_text = "\n".join(read_text(f) for _, f in cs)
    task_text = " ".join(read_text(v["file"]) for v in tasks.values())
    out["scriptCalls"] = {
        "GetSecret": len(re.findall(r"\bGetSecrets?(?:Async)?\s*\(", csx_text)),
        "GetConfigValue": len(re.findall(r"\bGetConfigValue\s*\(", csx_text)),
        "contextRelated": len(re.findall(r"\bcontext\.Related\b", csx_text)),
        "InstanceQueryFluent": len(re.findall(r"\bInstanceQuery\b", csx_text)),
        "handBuiltFilterJson": len(re.findall(r"JsonSerializer\.Serialize", csx_text)),
        "serializeInLog": len(re.findall(r"\bLog(?:Information|Warning|Error|Debug|Critical|Trace)\s*\([^;]*?"
                                         r"JsonSerializer\.Serialize", csx_text)),
    }
    out["filterPaths"] = sorted(set(re.findall(r"attributes\.[A-Za-z0-9_.]+", csx_text + task_text)))
    hier = []
    for f in all_json + csx_files:
        if re.search(r"functions/hierarchy\b", read_text(f)):
            hier.append(os.path.relpath(f, root))
    out["hierarchyRefs"] = hier

    vfiles = sorted(((os.path.getsize(f), f) for f, _ in components(croot, paths.get("views", "Views"))), reverse=True)
    out["heaviestViews"] = [{"bytes": b, "file": f} for b, f in vfiles[:5]]
    total, blobs, seen = 0, 0, collections.Counter()
    for f in all_json:
        s = read_text(f)
        total += len(s)
        for m in re.finditer(r'"code"\s*:\s*"([^"]{200,})"', s):
            blobs += 1
            seen[m.group(1)] += 1
    code = sum(len(k) * v for k, v in seen.items())
    out["embeddedCode"] = {"jsonBytes": total, "codeBytes": code,
                           "sharePct": round(code * 100 / total, 1) if total else 0,
                           "blobs": blobs, "distinct": len(seen),
                           "duplicateBytes": sum((v - 1) * len(k) for k, v in seen.items() if v > 1),
                           "maxRepeat": max(seen.values()) if seen else 0}

    out["workflows"] = [{k: v for k, v in w.items() if k not in ("_attrs", "signature")} for w in wfs]
    out["enumWarnings"] = ENUM_WARNINGS
    out["schemaWarnings"] = SCHEMA_WARNINGS
    out["parseErrors"] = PARSE_ERRORS
    return out


def is_script(m):
    """A ScriptCode-shaped value ({location, code}); a declarative block has neither member."""
    return isinstance(m, dict) and ("location" in m or "code" in m)


def script_text(comp_file, m, root, croot):
    """(text, source) of a ScriptCode: the file at `location` (relative to the component file, the
    components root or the package root), else the inline `code` (B64 by default, NAT as is).
    text is None when the script cannot be read (REF encoding, missing file, empty code)."""
    loc = m.get("location")
    if isinstance(loc, str) and loc and loc != "dynamicExpresso":
        for base in (os.path.dirname(comp_file), croot, root):
            cand = os.path.normpath(os.path.join(base, loc))
            if os.path.isfile(cand):
                return read_text(cand), os.path.relpath(cand, root)
    code = m.get("code")
    if not isinstance(code, str) or not code.strip():
        return None, loc or "?"
    enc = str(m.get("encoding") or "B64").upper()
    if enc == "REF":
        return None, "REF"
    if enc == "NAT":
        return code, "inline"
    try:
        return base64.b64decode(code, validate=True).decode("utf-8", "replace"), "inline"
    except (binascii.Error, ValueError):
        return code, "inline"


def block_reasons(text, site):
    """(hard, soft) reasons for a .csx mapping at `site`; both empty means a block can express it."""
    hard = [reason for reason, rx in BLOCK_HARD if rx.search(text)]
    soft = [reason for reason, rx in BLOCK_SOFT if rx.search(text)]
    code = [ln for ln in text.splitlines()
            if ln.strip() and not re.match(r"\s*(?://|using\s|[{}\[\]();,]+\s*$|/?\*)", ln)]
    if len(code) > BLOCK_MAX_LINES:
        hard.append(f"uzun script (>{BLOCK_MAX_LINES} satir)")
    if site != "binding" and CONFIG_RE.search(text):
        soft.append("GetConfigValue (config.get yalniz gorev mapping'inde; erisilebilir mi bakin)")
    ifs = len(re.findall(r"\bif\s*\(", text))
    if ifs > BLOCK_MAX_IFS:
        soft.append(f"cok dallanma (>{BLOCK_MAX_IFS} if)")
    elif ifs:
        soft.append("if (ternary ile)")
    local = {m for m in METHOD_RE.findall(text) if not m.endswith("Handler") and m not in ("Handle", "ItemSelector")}
    if local:
        soft.append("yerel yardimci metod")
    return hard, soft


def block_migration(root, croot, paths, wfs, tasks, by_stem, E, is_auto):
    """Check 23: every .csx mapping on a block-capable site, marked `aday` (a block can replace it)
    or `kalir` (stays a script) with the reason."""
    STAY_TASKS = {"fanout": "FanOut gorevi", "notification": "Notification gorevi", "human": "Human gorevi"}
    SCHEDULED = E.codes("TriggerType", "scheduled")
    sites = []

    def add(site, where, comp_file, m, stay=None, helpers=()):
        text, src = script_text(comp_file, m, root, croot)
        hard, soft = [], []
        if stay:
            hard = [stay]
        elif text is None:
            hard = ["REF yardimci referansi" if src == "REF" else
                    "bos mapping (location/code yok)" if not (m.get("location") or m.get("code")) else
                    "script okunamadi (elle bakin)"]
        else:
            hard, soft = block_reasons(text, site)
            hard += [f"yardimci ({h})" for h in helpers if re.search(rf"\b{re.escape(h)}\b", text)]
        bucket = "kalir" if hard else "incele" if soft else "aday"
        sites.append({"site": site, "where": where, "file": os.path.relpath(comp_file, root), "script": src,
                      "bucket": bucket, "reasons": hard + soft, "hard": hard, "soft": soft})

    def helper_names(a):
        sc = a.get("scripts") if isinstance(a.get("scripts"), dict) else {}
        out = []
        for h in sc.get("helpers") or []:
            k = h.get("key") if isinstance(h, dict) else h
            if isinstance(k, str):
                out += [k, camel(k)[:1].upper() + camel(k)[1:]]
        return out

    def binding(entry, where, comp_file, helpers):
        if not isinstance(entry, dict) or not is_script(entry.get("mapping")):
            return
        tk = ref_key(entry.get("task"), by_stem)
        stay = STAY_TASKS.get((tasks.get(tk) or {}).get("norm"))
        add("binding", f"{where} [{tk}]", comp_file, entry["mapping"], stay, helpers)

    for w in wfs:
        a, f, wk = w["_attrs"], w["file"], w["key"]
        helpers = helper_names(a)
        for origin, hook, entries in hooks_of(a):
            for e in entries if isinstance(entries, list) else []:
                binding(e, f"{wk}::{origin}.{hook}", f, helpers)
        for origin, tr in transitions_of(a):
            where = f"{wk}::{origin}->{tr.get('key')}"
            auto = is_auto(tr) or str(tr.get("triggerType")) in SCHEDULED
            if is_script(tr.get("mapping")) and not auto:
                add("transition", where, f, tr["mapping"], None, helpers)
            ev = tr.get("event")
            if isinstance(ev, dict) and is_script(ev.get("mapping")):
                add("event", f"{where}.event", f, ev["mapping"], None, helpers)
        ev = a.get("event")
        if isinstance(ev, dict) and is_script(ev.get("mapping")):
            add("event", f"{wk}::event", f, ev["mapping"], None, helpers)
        for s in a.get("states") or []:
            sf = s.get("subFlow") if isinstance(s, dict) else None
            if isinstance(sf, dict) and is_script(sf.get("mapping")):
                stay = None if str(sf.get("type") or "S") == "S" else "SubProcess (P) mapping"
                add("subflow", f"{wk}::{s.get('key')}.subFlow", f, sf["mapping"], stay, helpers)
        if is_script(a.get("output")):
            add("workflowOutput", f"{wk}::output", f, a["output"], None, helpers)
    for f, d in components(croot, paths.get("functions", "Functions")):
        a = d["attributes"]
        helpers = helper_names(a)
        binding(a.get("task"), f"{d['key']}::task", f, helpers)
        for e in a.get("onExecutionTasks") or []:
            binding(e, f"{d['key']}::onExecutionTasks", f, helpers)
        if is_script(a.get("output")):
            add("functionOutput", f"{d['key']}::output", f, a["output"], None, helpers)
    for f, d in components(croot, paths.get("extensions", "Extensions")):
        a = d["attributes"]
        binding(a.get("task"), f"{d['key']}::task", f, helper_names(a))

    count = lambda b: sum(1 for x in sites if x["bucket"] == b)
    return {"sites": sites,
            "candidates": count("aday"), "review": count("incele"), "stays": count("kalir"),
            "bySite": dict(collections.Counter(f"{x['site']}:{x['bucket']}" for x in sites)),
            "reviewReasons": dict(collections.Counter(r for x in sites if x["bucket"] == "incele"
                                                      for r in x["soft"]).most_common()),
            "stayReasons": dict(collections.Counter(r for x in sites if x["bucket"] == "kalir"
                                                    for r in x["hard"]).most_common())}


# Check 24: behaviour changes of runtime 0.0.107 an existing domain meets on upgrade.
INSTANCE_CALL_TASKS = {"start", "direct", "subprocess", "getinstance", "getinstances", "getinstancedata",
                       "starttrigger", "directtrigger"}
CRED = r"(?:sub|act_sub|position|client_id|role)"
# ["sub"] = <anything reading the request headers> — a hand-written credential forward
CRED_FORWARD_RE = re.compile(r'\[\s*"(?:sub|act_sub)"\s*\][^;\n]*Headers', re.I)
# ["sub"] = "" / string.Empty / null — blank credential: refilled up to 0.0.106, withheld since 0.0.107
CRED_BLANK_RE = re.compile(r'\[\s*"' + CRED + r'"\s*\]\s*=\s*(?:""|string\.Empty|null)\s*[,;}\n)]', re.I)
ANON_HEADERS_RE = re.compile(r"\bHeaders\s*=\s*new\s*\{")
B64_BODY_RE = re.compile(r"Convert\.ToBase64String", re.I)
SET_BODY_RE = re.compile(r"\bSet(?:Raw)?Body\s*\(")


def behaviour_107(root, croot, wfs, tasks, by_stem, E):
    """Sites whose behaviour changes on runtime 0.0.107 (vnext #1310, #1312, #1319, #1355)."""
    quiet = E.codes("ErrorAction", "ignore", "log")
    r = {"unboundedTasks": [], "ignoreLogRules": [], "credentialForward": [], "credentialBlank": [],
         "subflowHeadersShape": [], "loadDataFalseTransitionViews": [], "base64HttpBody": []}

    def has_rules(b):
        return isinstance(b, dict) and any(isinstance(x, dict) for x in b.get("onError") or [])

    def scripts(m, comp_file):
        if is_script(m):
            text, src = script_text(comp_file, m, root, croot)
            if text:
                yield text, src

    for w in wfs:
        a, f, wk = w["_attrs"], w["file"], w["key"]
        wf_eb = has_rules(a.get("errorBoundary"))
        state_eb = {s.get("key"): has_rules(s.get("errorBoundary"))
                    for s in a.get("states") or [] if isinstance(s, dict)}
        for k, v in walk(a):
            if k == "errorBoundary" and isinstance(v, dict):
                for rule in v.get("onError") or []:
                    if isinstance(rule, dict) and str(rule.get("action")) in quiet:
                        r["ignoreLogRules"].append(wk)
        for origin, hook, entries in hooks_of(a):
            for e in entries if isinstance(entries, list) else []:
                if not isinstance(e, dict):
                    continue
                tk = ref_key(e.get("task"), by_stem)
                if not (wf_eb or state_eb.get(origin) or has_rules(e.get("errorBoundary"))):
                    r["unboundedTasks"].append(f"{wk}::{origin}.{hook} [{tk}]")
                if (tasks.get(tk) or {}).get("norm") in INSTANCE_CALL_TASKS:
                    for text, src in scripts(e.get("mapping"), f):
                        if CRED_FORWARD_RE.search(text):
                            r["credentialForward"].append(f"{wk}::{origin}.{hook} [{tk}] <- {src}")
                        if CRED_BLANK_RE.search(text):
                            r["credentialBlank"].append(f"{wk}::{origin}.{hook} [{tk}] <- {src}")
        for s_ in a.get("states") or []:
            sf = s_.get("subFlow") if isinstance(s_, dict) else None
            if isinstance(sf, dict) and str(sf.get("type") or "S") == "S":
                for text, src in scripts(sf.get("mapping"), f):
                    where = f"{wk}::{s_.get('key')}.subFlow <- {src}"
                    if CRED_FORWARD_RE.search(text):
                        r["credentialForward"].append(where)
                    if CRED_BLANK_RE.search(text):
                        r["credentialBlank"].append(where)
                    if ANON_HEADERS_RE.search(text):
                        r["subflowHeadersShape"].append(where)
        for origin, tr in transitions_of(a):
            v = tr.get("view")
            entries = v if isinstance(v, list) else (v.get("views") if isinstance(v, dict) and
                                                      isinstance(v.get("views"), list) else [v])
            if any(isinstance(x, dict) and x.get("loadData") is False for x in entries or []):
                r["loadDataFalseTransitionViews"].append(f"{wk}::{origin}->{tr.get('key')}")
    for f in files(croot, "*.csx"):
        txt = read_text(f)
        if "HttpTask" in txt and B64_BODY_RE.search(txt) and SET_BODY_RE.search(txt):
            r["base64HttpBody"].append(os.path.relpath(f, root))
    r["ignoreLogRules"] = sorted(set(r["ignoreLogRules"]))
    r["unboundedTasks"] = list(dict.fromkeys(r["unboundedTasks"]))
    for k in ("credentialForward", "credentialBlank", "subflowHeadersShape"):
        r[k] = sorted(set(r[k]))
    return r


def ref_nodes(o, top=False):
    """Component references ({key, flow, version}) below the envelope."""
    if isinstance(o, dict):
        if not top and isinstance(o.get("key"), str) and "flow" in o and "version" in o:
            yield o
        for v in o.values():
            yield from ref_nodes(v)
    elif isinstance(o, list):
        for v in o:
            yield from ref_nodes(v)


def schema_props(schema, prefix=""):
    """(dotted path, property schema) for every nested property of a JSON schema."""
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict):
        return
    for name, p in props.items():
        path = f"{prefix}{name}"
        yield path, p
        if isinstance(p, dict):
            yield from schema_props(p, path + ".")


def longest_auto_chain(states, is_auto, budget=200000):
    g = {s.get("key"): [t.get("target") for t in (s.get("transitions") or [])
                        if is_auto(t) and t.get("target") not in (None, "$self")] for s in states}
    best, steps = [], [0]

    def go(n, path, seen):
        nonlocal best
        steps[0] += 1
        if steps[0] > budget:
            return
        if len(path) > len(best):
            best = list(path)
        for m in g.get(n, []):
            if m not in seen:
                go(m, path + [m], seen | {m})

    for s in states:
        go(s.get("key"), [s.get("key")], {s.get("key")})
    return best


# ---------------------------------------------------------------------------
# human output
# ---------------------------------------------------------------------------
def human(o):
    p = print
    g = o["gates"]

    def gate(flag, floor):
        return "" if flag else (f" [runtime {floor}+ gerekir]" if flag is False else f" [runtime {floor}+; surum bilinmiyor]")

    p(f"# domain: {o['domain']}  runtime: {o['runtimeVersion']}  schema: {o['schemaVersion']}"
      f"   (toolkit bilinen: runtime {o['toolkitKnownRuntimeVersion']} / schema {o['toolkitKnownSchemaVersion']})")
    p(f"  config: {o['config']}   kok: {o['root']}")
    if o.get("runtimeVersionOverridden"):
        p(f"  !! runtime --runtime-version ile {o['runtimeVersion']} sayildi (config: {o['runtimeVersionConfigured']})")
    p(f"  sema kaynagi: {o['schemaSource']}   kurulu vnext-schema: {o['schemaInstalledVersion'] or '?'}")
    for w in o["schemaWarnings"]:
        p(f"  !! SCHEMA: {w}")
    for w in o["enumWarnings"]:
        p(f"  !! ENUM: {w}")
    for w in o["parseErrors"][:10]:
        p(f"  !! JSON: {w}")
    p("")
    p("## tasks")
    p(f"  total {o['tasks']['total']}  " + ", ".join(f"{k}={v}" for k, v in sorted(o['tasks']['byType'].items(),
                                                                                    key=lambda kv: int(kv[0].split()[0]) if kv[0].split()[0].isdigit() else 0)))
    if o["tasks"]["missingTimeout"]:
        p(f"  !! timeout YOK ({len(o['tasks']['missingTimeout'])}): {', '.join(o['tasks']['missingTimeout'])}")
    if o["unusedCapabilities"]:
        p(f"  hic kullanilmayan yetenek: {', '.join(o['unusedCapabilities'])}")
    ca = o["cacheAside"]
    if ca["keyExpression"]:
        tag = "KIRIK (0.0.99'da kaldirildi)" if g["ge_0_0_99"] else "0.0.99'a geciste kirilir"
        p(f"  !! CacheAside keyExpression ({len(ca['keyExpression'])}) — {tag}: {', '.join(ca['keyExpression'])}")
    if o["selfCalls"]:
        p(f"  !! kendi domainine cagri ({len(o['selfCalls'])}): {', '.join(o['selfCalls'])}")
    if o["instanceScopedReads"]:
        p(f"  !! instance adresinden okuma ({len(o['instanceScopedReads'])}): {', '.join(o['instanceScopedReads'])}")
    for grp in o["duplicateTasks"]:
        p(f"  !! ikiz task tanimi: {', '.join(grp)}")
    if o["tokenTaskHooks"]:
        p("  token task kullanimi: " + ", ".join(f"{k} x{v} hook" for k, v in sorted(o["tokenTaskHooks"].items())))
    p("")
    p("## workflows")
    for w in o["workflows"]:
        ex = w["executionType"] or "-"
        p(f"  {w['key']:40} {w['type']} states={w['states']:3} trans={w['transitions']:3} {w['trigger']} "
          f"net={w['networkCalls']} cumTimeout={w['cumulativeTimeoutSeconds']}s chain={len(w['longestAutoChain'])} "
          f"decision={len(w['decisionOnlyStates'])} timeout={'var' if w['hasTimeout'] else 'yok'} "
          f"exec={ex}{('/' + str(w['transitionExecutionType'])) if w['transitionExecutionType'] else ''} "
          f"history={w['history'] or 'full'}")
        for hook, lst in w["multiTaskHooks"].items():
            orders = [x[0] for x in lst]
            if len(set(orders)) > 1:
                p(f"      seri hook {hook}: {lst}")
    p(f"  subflow kenari {len(o['subflowEdges'])} tip={o['subflowTypes']}")
    if o["missingSubflowTargets"]:
        p(f"  !! tanimi olmayan subflow: {o['missingSubflowTargets']}")
    ebl = ", ".join(f"{k}={v}" for k, v in o["errorBoundaryActions"].items())
    p(f"  errorBoundary: {ebl or 'hic tanim yok'}  ({len(o['workflowsWithoutErrorBoundary'])} workflow'da hic yok)")
    for c in o["slotCollisions"]:
        tag = "publish'te reddedilir" if g["ge_0_0_99"] else "calisma aninda cakisma hatasi"
        p(f"  !! ayni order'da ayni slot ({tag}): {c['where']} order={c['order']} slot={c['slot']} {c['tasks']}")
    if o["executionTypeUsed"]:
        p(f"  executionType kullanan workflow: {', '.join(o['executionTypeUsed'])}{gate(g['ge_0_0_99'], '0.0.99')}")
    if o["executionTypeOnAutomatic"]:
        p(f"  !! otomatik transition'da executionType (yok sayilir): {', '.join(o['executionTypeOnAutomatic'])}")
    for grp in o["duplicateWorkflows"]:
        p(f"  !! ayni state kumesine sahip workflow: {', '.join(grp)}")
    for t in o["stateTemplates"]:
        p(f"  tekrarlayan state kalibi x{t['count']}: stateType={t['stateType']} subType={t['subType']} "
          f"trans={t['transitions']} tasks={t['tasks']}")
    p(f"  event transition: {o['eventTransitions']}   $self hedefi: {o['selfTargets']}   loadData:true: {o['loadDataTotal']}")
    h = o["historyNone"]
    if h.get("skipped"):
        p(f"  history none: atlandi ({h['skipped']})")
    else:
        if h["eligible"]:
            names = [k + (f" (+child {','.join(h['withChild'][k])})" if k in h["withChild"] else "") for k in h["eligible"]]
            p(f"  history: none adayi ({len(names)}): {', '.join(names)}{gate(g['ge_0_0_100'], '0.0.100')}")
        if h["alreadyNone"]:
            p(f"  history: none olan: {', '.join(h['alreadyNone'])}{gate(g['ge_0_0_100'], '0.0.100')}")
        for k, why in h["noneButIneligible"].items():
            p(f"  !! history: none ama uygun degil: {k} ({'; '.join(why[:3])})")
    p("")
    p("## extensions")
    for e in o["extensions"]:
        p(f"  {e['key']:38} type={e['type']} scope={e['scope']} task={e['task']} ({e['taskType']})"
          f"{'  NETWORK' if e['network'] else ''}")
    broken = [e["key"] for e in o["extensions"] if e["taskType"] is None]
    if broken:
        p(f"  !! task tanimi bulunamadi: {broken}")
    if o["globalNetworkExtensions"]:
        p(f"  !! global + agli extension (her okumada): {', '.join(o['globalNetworkExtensions'])}")
    for hs in sorted(o["extensionHotStates"], key=lambda x: -x["callsPerRead"]):
        p(f"  !! {hs['workflow']}::{hs['state']} okuma basina {hs['callsPerRead']} agli cagri "
          f"({hs['views']} view): {', '.join(hs['networkExtensions'])}")
    p("")
    p("## functions")
    for fn in o["functions"]:
        p(f"  {fn['key']:44} scope={fn['scope']}({fn['scopeLabel']}) tasks={fn['tasks']} {fn['taskTypes']}"
          f"{' cache' if fn['cache'] else ''}{' executionLog=E' if fn['executionLog'] == 'E' else ''}")
    if o["instanceScopedFunctions"]:
        p(f"  !! instance scope ({len(o['instanceScopedFunctions'])}): {', '.join(o['instanceScopedFunctions'])}")
    if o["workflowFunctionCache"]:
        p(f"  functionCache.ttlSeconds: {o['workflowFunctionCache']}")
    if o["executionLogFunctions"]:
        p(f"  executionLog=E ({len(o['executionLogFunctions'])}; telemetri/depolama hacmi): "
          f"{', '.join(o['executionLogFunctions'])}{gate(g['ge_0_0_99'], '0.0.99')}")
    if o["hierarchyRefs"]:
        tag = "KIRIK (0.0.99'da instance-correlation oldu)" if g["ge_0_0_99"] else "0.0.99'a geciste kirilir"
        p(f"  !! functions/hierarchy referansi ({len(o['hierarchyRefs'])}) — {tag}: {', '.join(o['hierarchyRefs'])}")
    p("")
    p("## olu agirlik")
    for k in ("viewsOrphans", "schemasOrphans", "tasksOrphans"):
        d = o[k]
        p(f"  {k:16} tanimli={d['defined']:3} referanssiz={len(d['unreferenced'])}")
        if d["unreferenced"]:
            p(f"      {', '.join(d['unreferenced'][:20])}{' ...' if len(d['unreferenced']) > 20 else ''}")
    p(f"  schema baglama (transition): bagli={o['schemaBinding']['bound']} null={o['schemaBinding']['null']}")
    p("")
    p("## sorgu / index / gizli bilgi")
    sc = o["scriptCalls"]
    p(f"  GetSecret={sc['GetSecret']} GetConfigValue={sc['GetConfigValue']} context.Related={sc['contextRelated']} "
      f"InstanceQuery(fluent)={sc['InstanceQueryFluent']} JsonSerializer.Serialize={sc['handBuiltFilterJson']} "
      f"(log icinde={sc['serializeInLog']})")
    if o["filterPaths"]:
        p(f"  filtrelenen attributes yolu ({len(o['filterPaths'])}): {', '.join(o['filterPaths'][:12])}"
          f"{' ...' if len(o['filterPaths']) > 12 else ''}")
    p(f"  x-indexed alan: {o['indexedFields']}{gate(g['ge_0_0_94'], '0.0.94')}")
    if o["unindexedQueryFields"]:
        items = [f"{u['schema']}:{u['field']}({'f' if u['filter'] else ''}{'s' if u['sort'] else ''})"
                 for u in o["unindexedQueryFields"]]
        p(f"  !! filtre/siralama var, x-indexed yok ({len(items)}): {', '.join(items[:15])}{' ...' if len(items) > 15 else ''}")
    cf = o["computedFields"]
    if cf["total"]:
        p(f"  x-computed alan (master): {cf['total']} {cf['bySchema']}{gate(g['ge_0_0_100'], '0.0.100')}")
    if cf["evaluatedByServer"]:
        p(f"  !! x-computed evaluatedBy 'server' (0.0.100'de reddedilir): {', '.join(cf['evaluatedByServer'])}")
    p("")
    p("## surum gecisi (0.0.104 / 0.0.105)")
    u = o["upgrade"]
    g104, g105 = g.get("ge_0_0_104"), g.get("ge_0_0_105")

    def when(flag, floor):
        return "simdi gecerli" if flag else (f"{floor}'e geciste" if flag is False else f"{floor}+ (surum bilinmiyor)")

    if u["inputSchemaNoFallback"]:
        p(f"  !! rule-based inputSchema, rule'suz son giris yok ({len(u['inputSchemaNoFallback'])}) — "
          f"{when(g105, '0.0.105')}: eslesmeyen body 400 Function:800006: {', '.join(u['inputSchemaNoFallback'])}")
    if u["transitionSchemas"]:
        p(f"  transition schemas (rule-based) ({len(u['transitionSchemas'])}): {', '.join(u['transitionSchemas'][:10])}"
          f"{gate(g105, '0.0.105')}")
    if u["transitionSchemasNoFallback"]:
        p(f"  !! schemas listesinde rule'suz son giris yok — eslesmeyen istek 400 Transition:100025: "
          f"{', '.join(u['transitionSchemasNoFallback'][:10])}")
    if u["fanOutItemFailedRefs"]:
        p(f"  !! FanOut:ItemFailed eslesmesi ({len(u['fanOutItemFailedRefs'])}) — {when(g104, '0.0.104')} Ignore/Log "
          f"edilen item ic task kodunu tasir (Task:<tip>:<key>:<status>): {', '.join(u['fanOutItemFailedRefs'])}")
    if u["hideFromAllPair"]:
        p(f"  x-roles deny+allow $InstanceStarter kalibi ({len(u['hideFromAllPair'])}) — 0.0.105+ icin "
          f"deny $Everyone: {', '.join(u['hideFromAllPair'])}")
    if u["everyoneUses"] and g105 is not True:
        p(f"  !! $Everyone kullanimi ({len(u['everyoneUses'])}) — runtime {o['runtimeVersion']} bunu statik rol sayar "
          f"(0.0.105+ gerekir): {', '.join(u['everyoneUses'])}")
    if u["everyoneMisplaced"]:
        p(f"  !! $Everyone x-masking/x-encryption/rowSecurity icinde (publish'te reddedilir): {', '.join(u['everyoneMisplaced'])}")
    if u["everyoneMiscased"]:
        p(f"  !! $Everyone yanlis yazim (publish hatasi): {', '.join(u['everyoneMiscased'])}")
    if u["roleHeaderParsing"]:
        p(f"  !! rol header'i elle okunuyor ({len(u['roleHeaderParsing'])}) — 0.0.105+ context.Caller.HasRoleAsync "
          f"(morph-idm altinda header rol kumesi degildir): {', '.join(u['roleHeaderParsing'])}")
    if u["callerUses"] and g105 is not True:
        p(f"  !! context.Caller kullanimi ({len(u['callerUses'])}) — runtime {o['runtimeVersion']} bunu bilmez "
          f"(0.0.105+ gerekir): {', '.join(u['callerUses'])}")
    if u["callerWhereUnavailable"]:
        p(f"  !! context.Caller task/transition/event mapping'inde (okuma exception firlatir): "
          f"{', '.join(u['callerWhereUnavailable'])}")
    if u["callerUnguarded"]:
        p(f"  !! context.Caller IsAvailable korumasi olmadan (auto rule/timer/subflow; System hop'ta exception): "
          f"{', '.join(u['callerUnguarded'])}")
    if u["startRolesInstanceBoundOnly"]:
        p(f"  !! startTransition.roles yalniz instance'a bagli allow ($InstanceStarter ...) — start kontrolunde "
          f"(authorize?type=instance) hic eslesmez, akis herkese kapanir: {', '.join(u['startRolesInstanceBoundOnly'])}")
    p("")
    p("## surum gecisi (0.0.106)")
    k = o["resourceLock"]
    g106, s61 = g.get("ge_0_0_106"), g.get("schema_ge_0_0_61")
    if k["lockTransitions"]:
        p(f"  resourceLock'lu transition ({len(k['lockTransitions'])}): {', '.join(k['lockTransitions'][:10])}")
    if k["lockTtlNonPositive"]:
        p(f"  !! resourceLock ttlSeconds <= 0 (Acquire/Extend) — {when(g106, '0.0.106')} publish hatasi; "
          f"oncesinde kilit hic korumaz (anahtar aninda dolar): {', '.join(k['lockTtlNonPositive'])}")
    if k["lockRejectUses"] and (g106 is not True or s61 is not True):
        p(f"  !! onConflict Reject ({len(k['lockRejectUses'])}) — runtime {o['runtimeVersion']} / schema "
          f"{o['schemaVersion']}: runtime 0.0.106 + schema 0.0.61 gerekir: {', '.join(k['lockRejectUses'])}")
    if k["lockRetryRules"]:
        p(f"  !! kilit kodunda Retry kurali (200010/200014) — {when(g106, '0.0.106')} publish hatasi; kilit hala "
          f"baskasinda, her deneme ayni dusar: {', '.join(k['lockRetryRules'])}")
    if k["lockBoundaryReroutes"] and g106 is not True:
        p(f"  !! errorBoundary Execution:200010 yonlendirmesi — runtime {o['runtimeVersion']} bunu hic calistirmaz "
          f"(0.0.106+), instance fault olur: {', '.join(k['lockBoundaryReroutes'])}")
    if k["lockStateBoundaryUnavailable"]:
        p(f"  !! state boundary kilit kodunu o state'ten alinamayan transition'a yonlendiriyor — "
          f"{when(g106, '0.0.106')} publish hatasi: {', '.join(k['lockStateBoundaryUnavailable'])}")
    if k["lockBoundaryTargetHasLock"]:
        p(f"  !! boundary hedefi resourceLock tasiyor — ErrorBoundary profili kilit adimini atlar, kilit hic "
          f"calismaz: {', '.join(k['lockBoundaryTargetHasLock'])}")
    if k["lockExtendUses"]:
        p(f"  resourceLock Extend ({len(k['lockExtendUses'])}) — Dapr provider'da kilit tutulurken basarisiz olur "
          f"(Execution:200010); ResourceLock:Provider=postgres (0.0.106) gerekir: {', '.join(k['lockExtendUses'])}")
    rtv = ver(o["runtimeVersion"])
    if k["floatingRefs"] and rtv is not None and ver("0.0.45") <= rtv < ver("0.0.106"):
        p(f"  floating surum referansi ({k['floatingRefs']}, {len(k['floatingRefFiles'])} dosya) — runtime "
          f"{o['runtimeVersion']}: bilinen sorun floating-version-resolution-loads-every-version; uzun publish "
          f"gecmisli component'te OOM / sessizce eski surum. 0.0.106'ya gecin ya da o referanslari tam surume cekin")
    p("")
    bm = o["blockMigration"]
    if bm["sites"] and g.get("ge_0_0_107") is not True:
        p(f"  .csx mapping ({len(bm['sites'])}) — declarative bloklar runtime 0.0.107+ ister "
          f"(runtime {o['runtimeVersion']}); gecis onerisi yok")
        p("")
    elif g.get("ge_0_0_107"):
        p("## surum gecisi (0.0.107)")
        p(f"  .csx mapping (blok alabilen yerde): {len(bm['sites'])}  aday: {bm['candidates']}  "
          f"incele: {bm['review']}  kalir: {bm['stays']}")
        cands = [x for x in bm["sites"] if x["bucket"] == "aday"]
        if cands:
            p(f"  bloga cevrilebilir .csx ({len(cands)}; migrate-to-blocks):")
            for x in cands[:15]:
                p(f"    {x['site']:15} {x['where']}  <- {x['script']}")
            if len(cands) > 15:
                p(f"    ... +{len(cands) - 15}")
        top = lambda d: ", ".join(f"{r}: {n}" for r, n in list(d.items())[:8])
        if bm["reviewReasons"]:
            p(f"  incele — yalniz yumusak neden, yazar karar verir (en sik): {top(bm['reviewReasons'])}")
        if bm["stayReasons"]:
            p(f"  .csx kalir — blok yapamaz (en sik): {top(bm['stayReasons'])}")
        p("")
    b7, g107 = o["behaviour107"], g.get("ge_0_0_107")

    def when7(flag):
        return "simdi gecerli" if flag else ("0.0.107'e geciste" if flag is False else "0.0.107+ (surum bilinmiyor)")

    lines7 = []
    if b7["unboundedTasks"]:
        lines7.append(f"  !! errorBoundary'siz task ({len(b7['unboundedTasks'])}) — {when7(g107)}: is hatasi (non-success) "
                      f"transition'i fault eder + incident; oncesinde sessizce devam edip sonraki task'lari atliyordu: "
                      f"{', '.join(b7['unboundedTasks'][:10])}{' ...' if len(b7['unboundedTasks']) > 10 else ''}")
    if b7["ignoreLogRules"]:
        lines7.append(f"  Ignore/Log kurali olan workflow ({len(b7['ignoreLogRules'])}) — {when7(g107)}: hatadan sonraki "
                      f"task'lar artik calisir (oncesinde hook dururdu): {', '.join(b7['ignoreLogRules'][:10])}")
    if b7["credentialForward"]:
        lines7.append(f"  elle kimlik aktarimi (sub/act_sub <- Headers) ({len(b7['credentialForward'])}) — {when7(g107)}: "
                      f"gereksiz, anahtar yoksa caller'inki gider; kaldirin: {', '.join(b7['credentialForward'][:10])}")
    if b7["credentialBlank"]:
        lines7.append(f"  !! bos kimlik basligi (\"\" / null) ({len(b7['credentialBlank'])}) — {when7(g107)}: bos = kimligi "
                      f"GONDERME; oncesinde caller'dan dolduruluyordu. Caller'inki gitsin isteniyorsa anahtari silin: "
                      f"{', '.join(b7['credentialBlank'][:10])}")
    if b7["subflowHeadersShape"]:
        lines7.append(f"  !! SubFlow mapping Headers = new {{ ... }} (anonim nesne) — {when7(g107)}: SubFlow start "
                      f"Instance:100023 ile duser; Dictionary<string, string?> / ExpandoObject yazin: "
                      f"{', '.join(b7['subflowHeadersShape'])}")
    if b7["loadDataFalseTransitionViews"]:
        lines7.append(f"  transition view loadData:false ({len(b7['loadDataFalseTransitionViews'])}) — {when7(g107)}: form "
                      f"BOS acilir (oncesinde kayitla dolu aciliyordu); dolu isteniyorsa loadData:true: "
                      f"{', '.join(b7['loadDataFalseTransitionViews'][:10])}")
    if b7["base64HttpBody"]:
        lines7.append(f"  HTTP task body'sinde base64 ({len(b7['base64HttpBody'])}) — dosya yukleme ise 0.0.107+ "
                      f"AddMultipartFile kullanin (task-types.md \u00a7 6 Http — file uploads): {', '.join(b7['base64HttpBody'])}")
    if lines7:
        p("## davranis degisiklikleri (0.0.107)")
        for line in lines7:
            p(line)
        p("")
    p("## en agir viewlar")
    for v in o["heaviestViews"]:
        p(f"    {v['bytes']:7} {os.path.relpath(v['file'], o['root'])}")
    p("")
    p("## scriptler")
    s = o["scripts"]
    p(f"  {s['count']} dosya, {s['totalKB']} KB")
    for x in s["largest"][:6]:
        p(f"    {x['bytes']:7} {os.path.relpath(x['file'], o['root'])}")
    e = o["embeddedCode"]
    p(f"  gomulu base64: {e['codeBytes'] // 1024} KB / {e['jsonBytes'] // 1024} KB JSON (%{e['sharePct']}), "
      f"{e['blobs']} blob {e['distinct']} farkli, tekrar {e['duplicateBytes'] // 1024} KB, en cok {e['maxRepeat']}x")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Static scanner for a vNext domain package (domain-check).")
    ap.add_argument("root", nargs="?")
    ap.add_argument("--config")
    ap.add_argument("--schema-dir")
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--runtime-version", help="read the version gates as if the package were on this runtime")
    args = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    root, cfg_path = find_root(args.root, args.config)
    if not root:
        name = args.config or "vnext.config.json"
        print(f"{name} bulunamadi ({os.path.abspath(args.root or os.getcwd())} ve ust klasorleri). "
              "domain-check yalnizca bir vNext domain paketinde calisir.", file=sys.stderr)
        return 2
    res = scan(root, cfg_path, args.schema_dir, args.no_fetch, args.runtime_version)
    for w in res["workflows"]:
        w["file"] = os.path.relpath(w["file"], root)
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False, default=list))
    else:
        human(res)
    return 0


if __name__ == "__main__":
    sys.exit(main())
