#!/usr/bin/env python3
"""probe.py: measure what each runtime on your Orchestrator actually provides, on throwaway objects.

Run it on the instance you upgrade from and again on the instance you upgrade to, then compare the
two records with `upgrade_risk.py --compare`. An upgrade does not rewrite the runtime an environment
or an action names, so the questions that decide whether your content survives are measured here
rather than read from a page:

  - which runtime selectors the instance offers (read-only; printed in plan mode too)
  - the Python version and every installed distribution, under the newest Python selector
  - the PowerShell version and every module Get-Module -ListAvailable lists, under the newest
    PowerCLI selector
  - which modern and legacy JavaScript constructs the scripting engine accepts, one line each,
    with the value each returns, because a construct can parse on both engines and answer
    differently
  - what an action does when its environment names a selector the instance does not offer, for
    Python and for PowerCLI: whether that environment can be created, what it reports, and which
    runtime a run of the action lands on

Plan by default: it reads the runtime list and prints every object it would create; it creates
nothing. With --execute it creates, under one throwaway name, up to four action environments,
five actions in a new action module, and one workflow in a new workflow folder; runs the workflow
once; prints the report; deletes every object it created; and reads each one back to prove it is
gone. Of what existed before, it reads only the about endpoint, the runtime list, and the names of
categories and environments (to refuse a name that already exists).

Usage:
    export VRO_HOST=orchestrator.example.net
    export VRO_TOKEN=<a bearer this appliance accepts>
    export TLS_VERIFY=false                      # only on a self-signed lab CA
    python3 probe.py                             # plan
    python3 probe.py --execute                   # create, run, report, delete, residue check
    python3 probe.py --execute --record probe-9.1.1.json

Exit 0 every step answered and nothing was left behind; 1 an object it created is still there
(its id is printed); 2 a call failed; 5 unknown option.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import ssl
import sys
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib import error as _er
from urllib import request as _rq
from xml.sax.saxutils import escape

HOST = os.environ.get("VRO_HOST", "")
TOKEN = os.environ.get("VRO_TOKEN", "")
BASE = "/vco/api"
CTX = ssl.create_default_context()
if os.environ.get("TLS_VERIFY", "true").lower() in ("0", "false", "no"):
    CTX.check_hostname = False
    CTX.verify_mode = ssl.CERT_NONE

# A selector the upgrade leaves behind. The first of these the instance does NOT offer is used for
# the stale-environment test. From 2026-12-12 the selectors 8.18 content carries come first, since the
# upgrade this measures is the one from 8.18 (python:3.10, PowerCLI 13); the 9.1.1 and 9.1.0 records were
# taken with the selector the release before offered (python:3.11 on 9.1.1, python:3.10 on 9.1.0).
STALE_CANDIDATES = ("python:3.10", "python:3.11")
# The same test for PowerCLI: the PowerCLI 13 selector 8.18 content carries, then 9.1.0's.
STALE_PS_CANDIDATES = ("powercli:13-powershell-7.4", "powercli:9.0.0-powershell-7.4")
# And for Node.js: the selectors 8.18 content carries, newest first.
STALE_NODE_CANDIDATES = ("node:20", "node:18")
# 8.18 content carries both Node.js selectors; the older one is measured too, when the instance does not offer it.
OLDER_NODE_CANDIDATES = ("node:18",)

# Node.js: the version, and two calls Node.js 23 and later removed that older actions use. The handler
# calls a callback when the runtime passes one and also returns its result, so either convention reads it.
NODE_PROBE = r'''const util = require("util");
const crypto = require("crypto");
exports.handler = (context, inputs, callback) => {
    const out = {
        node: process.version,
        util_isString: typeof util.isString,
        util_isArray: typeof util.isArray,
        crypto_createCipher: typeof crypto.createCipher,
        crypto_createCipheriv: typeof crypto.createCipheriv,
    };
    try {
        out.util_isString_call = String(util.isString("x"));
    } catch (e) {
        out.util_isString_call = "FAIL: " + String(e).substring(0, 120);
    }
    const s = JSON.stringify(out);
    if (typeof callback === "function") {
        callback(undefined, s);
    }
    return s;
};
'''

PY_PROBE = r'''import json
import platform
import sys


def handler(context, inputs):
    out = {"python": sys.version.split()[0], "implementation": platform.python_implementation()}
    try:
        from importlib import metadata as md
        out["distributions"] = sorted(f"{d.metadata['Name']}=={d.version}" for d in md.distributions())
    except Exception as e:  # noqa: BLE001
        out["distributions_error"] = f"{type(e).__name__}: {e}"
    # In Python the context arrives as a dict, so getToken is a key holding a callable, not an
    # attribute. Only the key names and whether a token came back are recorded, never a value.
    out["contextType"] = type(context).__name__
    out["contextKeys"] = sorted(context) if isinstance(context, dict) else sorted(k for k in dir(context) if not k.startswith("_"))
    try:
        fn = context["getToken"] if isinstance(context, dict) else context.getToken
        tok = fn()
        out["getToken"] = {"ok": bool(tok), "type": type(tok).__name__}
    except Exception as e:  # noqa: BLE001
        out["getToken"] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    return json.dumps(out)
'''

PS_PROBE = r'''function Handler($context, $inputs) {
    $mods = Get-Module -ListAvailable | Sort-Object Name, Version -Unique | ForEach-Object { "$($_.Name)==$($_.Version)" }
    # Import the names older scripts use. A name that is not installed fails here exactly as it
    # would in your action; VMware.VimAutomation.Core is the module most PowerCLI scripts load.
    $imports = [ordered]@{}
    foreach ($name in @("VMware.PowerCLI", "PowerNSX", "PowervRA", "VMware.VimAutomation.Core")) {
        $t0 = Get-Date
        try {
            Import-Module $name -ErrorAction Stop | Out-Null
            $imports[$name] = "ok in {0:N1}s" -f ((Get-Date) - $t0).TotalSeconds
        } catch {
            $imports[$name] = "FAIL: " + $_.Exception.Message.Substring(0, [Math]::Min(140, $_.Exception.Message.Length))
        }
    }
    $out = @{
        powershell = $PSVersionTable.PSVersion.ToString()
        edition    = $PSVersionTable.PSEdition
        modules    = @($mods)
        imports    = $imports
    }
    return ($out | ConvertTo-Json -Depth 3 -Compress)
}
'''

# Each construct is compiled inside eval(), so one the engine rejects cannot mask the others. The
# value matters as much as ok or FAIL: let_loop_closure answers 0 under block scoping and 2 without.
JS_PROBE = r'''var probes = {
    "let_const": "let a = 1; const b = 2; a + b",
    "let_loop_closure": "var fs = []; for (let i = 0; i < 2; i++) { fs.push(function () { return i; }); } fs[0]()",
    "arrow_function": "var f = (x) => x * 2; f(21)",
    "template_literal": "var n = 'vro'; `hello ${n}`",
    "class_declaration": "class A { constructor(v) { this.v = v; } get d() { return this.v * 2; } } new A(2).d",
    "class_extends": "class B { static s() { return 1; } } class C extends B {} C.s()",
    "destructuring": "var {p, q} = {p: 1, q: 2}; var [r, s] = [3, 4]; p + q + r + s",
    "spread_array": "var x = [1, 2]; [...x, 3].length",
    "spread_object": "var o = {a: 1}; ({...o, b: 2}).b",
    "default_params": "function g(a, b = 5) { return a + b; } g(1)",
    "rest_params": "function h(...xs) { return xs.length; } h(1, 2, 3)",
    "for_of": "var t = 0; for (var v of [1, 2, 3]) { t += v; } t",
    "map_set": "new Map([[1, 'a']]).get(1) + new Set([1, 1, 2]).size",
    "symbol": "typeof Symbol('x')",
    "generator": "function* gen() { yield 1; yield 2; } var it = gen(); it.next().value + it.next().value",
    "promise": "typeof Promise",
    "async_await": "async function af() { return 1; } typeof af",
    "optional_chaining": "var u = {}; u.a?.b === undefined",
    "nullish_coalescing": "null ?? 'd'",
    "exponent_operator": "2 ** 10",
    "array_includes": "[1, 2, 3].includes(2)",
    "object_entries": "Object.entries({k: 1}).length",
    "string_padstart": "'5'.padStart(3, '0')",
    "array_flat": "[[1], [2]].flat().length",
    "object_fromentries": "Object.fromEntries([['k', 1]]).k",
    "string_replaceall": "'a-b-c'.replaceAll('-', '+')",
    "array_at": "[1, 2, 3].at(-1)",
    "logical_assignment": "var la = null; la ??= 7; la",
    "numeric_separator": "1_000",
    "bigint": "typeof 10n",
    "regex_named_groups": "'2026-09'.match(/(?<y>\\d{4})-(?<m>\\d{2})/).groups.y",
    "regex_lookbehind": "'a1'.match(/(?<=a)\\d/)[0]",
    "computed_property": "var k = 'z'; ({[k]: 1}).z",
    "shorthand_method": "({m() { return 1; }}).m()",
    "json_roundtrip": "JSON.parse(JSON.stringify({a: [1, 2]})).a.length",
    "e4x_xml_literal": "new XML('<a><b>1</b></a>').b.toString()",
    "for_each_in": "var fe = 0; for each (var w in [1, 2]) { fe += w; } fe",
    "define_getter": "var dg = {}; dg.__defineGetter__('x', function () { return 1; }); dg.x",
    "proto_property": "({}).__proto__ === Object.prototype",
    "date_slash_format": "new Date('2026/10/16').getFullYear()",
    "java_system_property": "String(java.lang.System.getProperty('java.version'))"
};
// Constructs a Rhino release added, from its release notes (1.8.0: super, Reflect and Proxy; 1.9.0: spread, named
// groups, lookbehind and the regex Unicode flag): what the engine accepts places it, since a script cannot read the
// engine's own version while Java access is blocked.
var fingerprint = {
    "super_method": "var sb = {m() { return 1; }}; var sd = {__proto__: sb, m() { return super.m() + 1; }}; sd.m()",
    "reflect": "typeof Reflect.ownKeys",
    "proxy": "new Proxy({}, {get: function () { return 7; }}).anything",
    "regex_unicode_flag": "/\\u{1F600}/u.test('\\uD83D\\uDE00')"
};
// Code written for 8.x that a newer engine may refuse: a polyfill on a built-in prototype, a reserved word used as
// a name, a trailing comma in JSON, a generator written in Rhino's legacy form.
var legacy = {
    "prototype_assign": "Array.prototype.pcaProbeX = function () { return 1; }; [].pcaProbeX()",
    "reserved_let_as_name": "var let = 1; let",
    "reserved_yield_as_name": "var yield = 1; yield",
    "reserved_await_as_name": "var await = 1; await",
    "reserved_enum_as_name": "var enum = 1; enum",
    "json_trailing_comma": "JSON.parse('{\"a\": 1,}').a",
    "legacy_generator": "function lg() { yield 1; } var lgi = lg(); typeof lgi.next === 'function' ? 'next: ' + lgi.next() : 'no next(): ' + typeof lgi"
};
function measure(set) {
    var out = {};
    for (var name in set) {
        try {
            out[name] = "ok: " + String(eval(set[name]));
        } catch (e) {
            out[name] = "FAIL: " + String(e).substring(0, 160);
        }
    }
    return out;
}
var results = measure(probes);
var fingerprinted = measure(fingerprint);
var legacyResults = {};
try {
    legacyResults = measure(legacy);
} finally {
    // the prototype test must leave nothing behind on a shared built-in, whichever way it went
    try { delete Array.prototype.pcaProbeX; } catch (e3) { }
    legacyResults["prototype_left_behind"] = typeof Array.prototype.pcaProbeX;
}
var engine = "unavailable";
try {
    engine = String(java.lang.Package.getPackage("org.mozilla.javascript").getImplementationVersion());
} catch (e2) {
    engine = "unavailable: " + String(e2).substring(0, 120);
}
return JSON.stringify({engine: engine, features: results, fingerprint: fingerprinted, legacy: legacyResults});
'''

# The pattern catalog's checks, run on the instance itself (patterns.json beside this script): one runner action per
# language, each carrying its checks as data. A check is two snippets, the 8.18 form and its fix; each either returns a
# value ("ok: ...") or raises ("FAIL: <type>: <message>"). The same snippets run in the container harness, so the
# instance's answer and the runtime versions' answers sit side by side on the page. The runners also read the facts the
# catalog marks to measure (versions, defaults), and nothing else: no network call, no write outside a temp directory.
PATTERNS = Path(__file__).resolve().parent / "patterns.json"
LANGS = {"javascript": "pat_js", "python": "pat_py", "node": "pat_node", "powershell": "pat_ps"}


def pattern_checks(path: Path = PATTERNS) -> dict[str, dict[str, dict]]:
    """The catalog's checks by runner: {"pat_py": {"<id>": {"before": ..., "after": ...}}}; empty when no catalog."""
    if not path.is_file():
        return {}
    out: dict[str, dict[str, dict]] = {}
    for p in json.loads(path.read_text(encoding="utf-8")).get("patterns") or []:
        c = p.get("check") or {}
        key = LANGS.get(c.get("lang"))
        if key and c.get("before") is not None and c.get("after") is not None:
            out.setdefault(key, {})[p["id"]] = {"before": c["before"], "after": c["after"]}
    return out


PY_RUNNER = r'''import json, locale, ssl, sys


CHECKS = json.loads(%s)


def run(code):
    ns = {}
    try:
        exec(code, ns)
        return "ok: " + str(ns.get("result"))[:200]
    except BaseException as e:  # noqa: BLE001
        return "FAIL: %%s: %%s" %% (type(e).__name__, str(e)[:200])


def fact(f):
    try:
        return f()
    except BaseException as e:  # noqa: BLE001
        return "FAIL: %%s: %%s" %% (type(e).__name__, str(e)[:160])


def handler(context, inputs):
    import importlib, multiprocessing, sysconfig, platform
    out = {pid: {"before": run(c["before"]), "after": run(c["after"])} for pid, c in CHECKS.items()}
    facts = {
        "python": sys.version.split()[0],
        "openssl": ssl.OPENSSL_VERSION,
        "platform": sysconfig.get_platform(),
        "libc": " ".join(platform.libc_ver()),
        "preferred_encoding": locale.getpreferredencoding(False),
        "filesystem_encoding": sys.getfilesystemencoding(),
        "multiprocessing_start": fact(lambda: multiprocessing.get_start_method(allow_none=True)),
        "import_distutils": fact(lambda: (importlib.import_module("distutils"), "ok")[1]),
        "import_pkg_resources": fact(lambda: (importlib.import_module("pkg_resources"), "ok")[1]),
        "default_context_class": fact(lambda: type(ssl.create_default_context()).__module__),
    }
    return json.dumps({"checks": out, "facts": facts})
'''

NODE_RUNNER = r'''const CHECKS = %s;
async function run(body) {
  try {
    let v = new Function("require", body)(require);
    if (v && typeof v.then === "function") v = await v;
    return "ok: " + String(v).slice(0, 200);
  } catch (e) {
    return "FAIL: " + ((e && e.name) || "Error") + ": " + String((e && e.message) || e).slice(0, 200);
  }
}
exports.handler = async (context, inputs, callback) => {
  const out = {};
  for (const id of Object.keys(CHECKS)) {
    out[id] = { before: await run(CHECKS[id].before), after: await run(CHECKS[id].after) };
  }
  const util = require("util");
  const facts = { versions: process.versions, navigator: typeof globalThis.navigator, util_log: typeof util.log };
  const result = JSON.stringify({ checks: out, facts: facts });
  if (typeof callback === "function") { callback(null, result); }
  return result;
};
'''

JS_RUNNER = r'''var CHECKS = %s;
function run(code) {
  try {
    var v = eval(code);
    return "ok: " + String(v).substring(0, 200);
  } catch (e) {
    return "FAIL: " + (e && e.name ? e.name : "Error") + ": " + String(e && e.message ? e.message : e).substring(0, 200);
  }
}
function fact(f) {
  try { return String(f()); } catch (e) { return "FAIL: " + (e && e.name ? e.name : "Error") + ": " + String(e && e.message ? e.message : e).substring(0, 160); }
}
var out = {};
for (var id in CHECKS) { out[id] = { before: run(CHECKS[id].before), after: run(CHECKS[id].after) }; }
var facts = {
  command: fact(function () { return typeof Command; }),
  system_sleep: fact(function () { return typeof System.sleep; }),
  java_util: fact(function () { return String(new java.util.ArrayList().size()); }),
  starts_with: fact(function () { return typeof String.prototype.startsWith; }),
  array_find: fact(function () { return typeof Array.prototype.find; }),
  key_order: fact(function () { return Object.keys({ b: 1, "2": 1, a: 1, "1": 1 }).join(","); })
};
return JSON.stringify({ checks: out, facts: facts });
'''

PS_RUNNER = r'''function Handler($context, $inputs) {
    $checks = ConvertFrom-Json @'
%s
'@
    $out = [ordered]@{}
    foreach ($p in $checks.PSObject.Properties) {
        $r = [ordered]@{}
        foreach ($side in @("before", "after")) {
            try {
                $ErrorActionPreference = "Stop"
                $v = & ([scriptblock]::Create($p.Value.$side)) | Select-Object -Last 1
                $s = [string]$v
                $r[$side] = "ok: " + $s.Substring(0, [Math]::Min(200, $s.Length))
            } catch {
                $m = $_.Exception.Message
                $r[$side] = "FAIL: " + $_.Exception.GetType().Name + ": " + $m.Substring(0, [Math]::Min(200, $m.Length))
            }
        }
        $out[$p.Name] = $r
    }
    $ErrorActionPreference = "Continue"
    $cfg = try { (Get-PowerCLIConfiguration -Scope User -ErrorAction Stop | Select-Object -First 1).InvalidCertificateAction } catch { "FAIL: " + $_.Exception.Message }
    $facts = [ordered]@{
        powershell = $PSVersionTable.PSVersion.ToString()
        framework = [System.Runtime.InteropServices.RuntimeInformation]::FrameworkDescription
        culture = (Get-Culture).Name
        invalid_certificate_action = [string]$cfg
        home_writable = try { $f = Join-Path $HOME ("pca-probe-" + [guid]::NewGuid()); Set-Content $f "x" -ErrorAction Stop; Remove-Item $f; "yes" } catch { "no: " + $_.Exception.Message }
    }
    return (@{ checks = $out; facts = $facts } | ConvertTo-Json -Depth 5 -Compress)
}
'''


def runner(key: str, checks: dict) -> str:
    """One runner's source, its checks embedded as data the language reads without escaping trouble."""
    data = json.dumps(checks, ensure_ascii=True)
    if key == "pat_py":
        return PY_RUNNER % repr(data)
    if key == "pat_node":
        return NODE_RUNNER % data
    if key == "pat_js":
        return JS_RUNNER % data
    return PS_RUNNER % data


# Error-bound attribute names, one per probe, so a probe that throws still lets the next one run.
PROBES = ("js", "py_current", "py_stale", "powercli", "ps_stale", "node_current", "node_stale", "node_older",
          "py_direct_current", "py_direct_stale", "ps_direct_stale", "node_direct_stale",
          "pat_js", "pat_py", "pat_node", "pat_ps")
# Actions that name their runtime themselves, with no environment: the form much 8.x content takes. The stale ones carry
# a selector the instance does not offer; py_direct_current is the control that shows the form itself is accepted.
DIRECT = ("py_direct_current", "py_direct_stale", "ps_direct_stale", "node_direct_stale")


def _fail(code: int, msg: str):
    print(msg, file=sys.stderr)
    sys.exit(code)


def call(method: str, path: str, body: bytes | None = None, ctype: str | None = None,
         ok: tuple[int, ...] = (200, 201, 202, 204)) -> tuple[int, dict | str, dict]:
    if not HOST or not TOKEN:
        _fail(2, "set VRO_HOST and VRO_TOKEN first")
    headers = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json"}
    if ctype:
        headers["Content-Type"] = ctype
    req = _rq.Request(f"https://{HOST}{BASE}{path}", data=body, method=method, headers=headers)
    for attempt in range(6):
        try:
            with _rq.urlopen(req, context=CTX, timeout=120) as r:
                raw = r.read().decode("utf-8", "replace")
                status, hdrs = r.status, dict(r.headers)
            break
        except _er.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            status, hdrs = e.code, dict(e.headers)
            break
        except (_er.URLError, ConnectionError, TimeoutError) as e:
            # A refused or dropped connection is retried with a growing pause; a run that loses the
            # appliance for good still reaches cleanup, and cleanup retries the same way.
            if attempt == 5:
                return 0, f"connection failed: {getattr(e, 'reason', e)}", {}
            time.sleep(5 * (attempt + 1))
    try:
        parsed: dict | str = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        # An error page: keep its words, drop its styles and scripts, so the reason is readable.
        text = re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", " ", raw)
        parsed = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()[:400]
    if status not in ok:
        return status, parsed, hdrs
    return status, parsed, hdrs


class Refused(RuntimeError):
    """A write this run will not make: the object is not named for it."""


class Owner:
    """What this run may touch: only objects named for it, pcaprobe_<stamp> and com.pcaprobe.p<stamp>, so content it
    did not create, live workflows included, is never written or deleted, whatever the identity's role would allow
    (lane 64's ruling, 2026-12-11). Every write goes through write(), and a structural test holds that."""

    def __init__(self, prefix: str, module: str) -> None:
        self.prefix, self.module = prefix, module
        self.workflow_ids: set[str] = set()

    def ours(self, name: object) -> bool:
        n = str(name or "")
        return (n in (self.prefix, self.module, f"{self.prefix} upgrade probe")
                or n.startswith(self.prefix + "_") or n.startswith(self.module + "/"))


# Every write this run sent, in order, as the record keeps them: so a reader grades each admit from its call and
# status, not from an object later found to exist (lane 64's review, 2026-12-12).
WRITES: list[dict] = []
_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{32}")


def path_template(path: str) -> str:
    """A path with its object ids as {id}, so the record names the call, not the throwaway's id."""
    return _ID.sub("{id}", path)


def write(owner: Owner, name: str, method: str, path: str, body: bytes | None = None, ctype: str | None = None,
          ok: tuple[int, ...] = (200, 201, 202, 204)) -> tuple[int, dict | str, dict]:
    """The one way this script writes: a create, a run or a delete, refused before it is sent unless NAME, the
    object's own name, is this run's. Each call is kept in WRITES with its status, a refused one with its reason."""
    entry = {"method": method, "path": path_template(path), "name": name}
    WRITES.append(entry)
    if method not in ("POST", "DELETE"):
        entry["refused"] = "this script only creates, runs and deletes"
        raise Refused(f"refusing {method} {path}: this script only creates, runs and deletes")
    if not owner.ours(name):
        entry["refused"] = "not named for this run"
        raise Refused(f"refusing {method} {path}: {name!r} is not named for this run ({owner.prefix})")
    status, body_out, hdrs = call(method, path, body, ctype, ok)
    entry["status"] = status
    return status, body_out, hdrs


def object_name(d: object) -> list[str]:
    """The names an object read back answers to: an action by its module-qualified name, anything else by name."""
    d = d if isinstance(d, dict) else {}
    names = [str(d.get("fqn") or ""), str(d.get("name") or "")]
    if d.get("module") and d.get("name"):
        names.append(f"{d['module']}/{d['name']}")
    return [n for n in names if n]


def listing(path: str) -> list[dict]:
    status, j, _ = call("GET", path)
    if status != 200 or not isinstance(j, dict):
        _fail(2, f"GET {path} answered {status}")
    return [{a["name"]: a.get("value") for a in li.get("attributes", [])} for li in j.get("link", [])]


def multipart(fields: dict[str, str], filename: str, data: bytes) -> tuple[bytes, str]:
    boundary = "pcaprobe" + uuid.uuid4().hex
    out = io.BytesIO()
    for k, v in fields.items():
        out.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    out.write(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
              f"Content-Type: application/zip\r\n\r\n".encode())
    out.write(data)
    out.write(f"\r\n--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


def _info(kind: str) -> bytes:
    stamp = datetime.now(timezone.utc).strftime("%a %b %d %H:%M:%S GMT %Y")
    return (f"#\n#{stamp}\nowner=\ncharset=UTF-16\ncreator=www.dunes.ch\nunicode=true\n"
            f"type={kind}\nversion=2.0\n").encode("latin-1")


def action_zip(name: str, action_id: str, script: str, env_id: str | None, runtime: str | None = None) -> bytes:
    """The .action archive: a properties file and a UTF-16 XML body. An action bound to an
    environment names it by identifier; one that names its runtime itself carries it in <runtime>
    (read back after import, so a form the server does not take shows as an empty runtime); a
    JavaScript action names neither."""
    env = f"  <environment>{env_id}</environment>\n" if env_id else (
        f"  <runtime>{escape(runtime)}</runtime>\n" if runtime else "")
    xml = ("<?xml version='1.0' encoding='UTF-8'?>\n"
           f'<dunes-script-module name="{name}" result-type="string" api-version="6.0.0" '
           f'id="{action_id}" version="0.0.1" allowed-operations="vef">\n'
           f"  <description>Throwaway upgrade probe; deleted by the run that created it.</description>\n"
           f"{env}  <script encoded=\"false\">{escape(script)}</script>\n</dunes-script-module>\n")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("action-info", _info("action"))
        z.writestr("action-content", xml.encode("utf-16"))
    return buf.getvalue()


def workflow_zip(wf_id: str, name: str, module: str, probes: tuple[str, ...] = PROBES) -> bytes:
    """One workflow: an action element per probe this run created, each with an error handler that records the
    error and moves on, then a script that gathers every result into the output `report`."""
    attribs = "".join(
        f'  <attrib name="{p}" type="string" read-only="false"><value encoded="n"><![CDATA[]]></value></attrib>\n'
        f'  <attrib name="{p}_error" type="string" read-only="false"><value encoded="n"><![CDATA[]]></value></attrib>\n'
        for p in probes)
    items, y = [], 50
    for i, p in enumerate(probes):
        nxt = f"item{i + 1}"
        items.append(
            f'  <workflow-item name="item{i}" out-name="{nxt}" catch-name="{nxt}" throw-bind-name="{p}_error" '
            f'type="task" script-module="{module}/probe_{p}">\n'
            f"    <display-name><![CDATA[probe_{p}]]></display-name>\n"
            f'    <script encoded="false"><![CDATA[//Auto generated script, cannot be modified !\n'
            f"actionResult = System.getModule(\"{module}\").probe_{p}() ;]]></script>\n"
            f'    <in-binding/>\n    <out-binding><bind name="actionResult" type="string" export-name="{p}"/></out-binding>\n'
            f'    <position y="{y}.0" x="{180 + 120 * i}.0"/>\n  </workflow-item>\n')
    binds = "".join(f'      <bind name="{p}" type="string" export-name="{p}"/>\n'
                    f'      <bind name="{p}_error" type="string" export-name="{p}_error"/>\n' for p in probes)
    gather = "var r = {};\n" + "".join(
        f'r["{p}"] = {p} || null;\nr["{p}_error"] = {p}_error || null;\n' for p in probes) + "report = JSON.stringify(r);\n"
    n = len(probes)
    items.append(
        f'  <workflow-item name="item{n}" out-name="item{n + 1}" type="task">\n'
        f"    <display-name><![CDATA[gather]]></display-name>\n"
        f'    <script encoded="false"><![CDATA[{gather}]]></script>\n'
        f"    <in-binding>\n{binds}    </in-binding>\n"
        f'    <out-binding><bind name="report" type="string" export-name="report"/></out-binding>\n'
        f'    <position y="{y}.0" x="{180 + 120 * n}.0"/>\n  </workflow-item>\n'
        f'  <workflow-item name="item{n + 1}" type="end" end-mode="0">\n'
        f'    <position y="{y}.0" x="{180 + 120 * (n + 1)}.0"/>\n  </workflow-item>\n')
    xml = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<workflow xmlns="http://vmware.com/vco/workflow" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
           'xsi:schemaLocation="http://vmware.com/vco/workflow http://vmware.com/vco/workflow/Workflow-v4.xsd" '
           f'root-name="item0" object-name="workflow:name=generic" id="{wf_id}" version="0.0.1" '
           'api-version="6.0.0" restartMode="1" resumeFromFailedMode="0">\n'
           f"  <display-name><![CDATA[{name}]]></display-name>\n"
           '  <position y="50.0" x="100.0"/>\n  <input/>\n'
           '  <output><param name="report" type="string"/></output>\n'
           f"{attribs}{''.join(items)}</workflow>\n")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("workflow-info", _info("workflow"))
        z.writestr("workflow-content", xml.encode("utf-16"))
    return buf.getvalue()


# What a record keeps of who signed in. A record may be shared or published, so it keeps the kind of identity, its
# organization and its role's rights, and nothing that names an estate: no host, no endpoint or account name, no
# token claim. The caller keeps the full identity in its own estate's records.
PUBLIC_IDENTITY_KEYS = ("auth_source", "organization", "role_rights")


def public_identity(given: str | None) -> dict | None:
    """The allow-listed part of PROBE_SIGNED_IN_AS (JSON); any other key the caller passes is dropped."""
    if not given:
        return None
    try:
        data = json.loads(given)
    except json.JSONDecodeError:
        return {"unreadable": True}
    if not isinstance(data, dict):
        return {"unreadable": True}
    return {k: data[k] for k in PUBLIC_IDENTITY_KEYS if k in data}


def plugin_list(answer: object) -> tuple[list[str], dict[str, str]]:
    """GET /plugins as 9.1.2 answers it, {"plugins": [{"moduleName", "version", ...}], "total"}: the module names, and
    each one's version. A shape this does not know yields nothing, and the record keeps the call's status beside it."""
    items = answer.get("plugins") if isinstance(answer, dict) else None
    items = items if isinstance(items, list) else []
    names = sorted({str(p.get("moduleName")) for p in items if isinstance(p, dict) and p.get("moduleName")})
    versions = {str(p["moduleName"]): str(p["version"]) for p in items
                if isinstance(p, dict) and p.get("moduleName") and p.get("version")}
    return names, versions


def newest(names: list[str], family: str) -> str | None:
    cands = [n for n in names if n.lower().startswith(family + ":")]
    return sorted(cands, key=lambda n: tuple(int(x) for x in re.findall(r"\d+", n)))[-1] if cands else None


def read_runtimes() -> tuple[list[str], dict]:
    status, j, _ = call("GET", "/server-configuration/polyglot-runtimes")
    if status != 200 or not isinstance(j, dict):
        _fail(2, f"GET /server-configuration/polyglot-runtimes answered {status}")
    return list(j.get("o11n-polyglot-runtime") or []), j.get("o11n-polyglot-default-runtime-memory-limit") or {}


def wait_env(env_id: str, limit: int = 600) -> dict:
    """An environment installs its dependencies after it is created and reports `status` while it
    does; an action run before that ends is not a measurement of the runtime. With no dependencies
    the status is UP_TO_DATE at once and no bundle hash is ever written."""
    t0 = time.time()
    while True:
        _, d, _ = call("GET", f"/environments/{env_id}")
        d = d if isinstance(d, dict) else {}
        status = str(d.get("status") or "")
        if status and status not in ("IN_PROGRESS", "PENDING", "INSTALLING", "BUILDING"):
            return d
        if time.time() - t0 > limit:
            return d
        time.sleep(5)


class Run:
    """Every object this run creates, in creation order, so cleanup can walk it backwards."""

    def __init__(self, owner: Owner) -> None:
        self.owner = owner
        self.created: list[tuple[str, str, str]] = []   # (kind, id, path)

    def add(self, kind: str, oid: str, path: str) -> None:
        self.created.append((kind, oid, path))

    def cleanup(self) -> list[str]:
        left = []
        for kind, oid, path in reversed(self.created):
            # read it back first: a delete goes only to an object that still answers to this run's name
            seen, d, _ = call("GET", path.split("?")[0], ok=(200, 404))
            if seen == 404:
                print(f"  delete {kind:<22} already gone  read back 404")
                continue
            name = next((n for n in object_name(d) if self.owner.ours(n)), None)
            if name is None:
                print(f"  delete {kind:<22} REFUSED: it answers to {object_name(d)}, not to this run's name")
                left.append(f"{kind} {oid} (refused: not named for this run)")
                continue
            status, body, _ = write(self.owner, name, "DELETE", path, ok=(200, 202, 204, 404))
            if status not in (200, 202, 204, 404):
                status, body, _ = write(self.owner, name, "DELETE",
                                        path + ("&" if "?" in path else "?") + "force=true", ok=(200, 202, 204, 404))
            gone, _, _ = call("GET", path.split("?")[0], ok=(404,))
            if WRITES and WRITES[-1].get("method") == "DELETE":
                WRITES[-1]["read_back"] = gone
            print(f"  delete {kind:<22} {status}  read back {gone}")
            if gone != 404:
                left.append(f"{kind} {oid}")
        return left


def main() -> int:
    class P(argparse.ArgumentParser):
        def error(self, message):  # unknown option: exit 5, the companions' contract
            self.print_usage(sys.stderr)
            print(f"probe.py: {message}", file=sys.stderr)
            sys.exit(5)

    ap = P(description=__doc__.split("\n")[0])
    ap.add_argument("--execute", action="store_true", help="create, run, report, delete (default: plan only)")
    ap.add_argument("--record", help="write the measured result as JSON to this file")
    ap.add_argument("--timeout", type=int, default=900, help="seconds to wait for the run (default 900)")
    ap.add_argument("--no-patterns", dest="patterns", action="store_false",
                    help="skip the pattern catalog's checks (by default they run when patterns.json sits beside this script)")
    a = ap.parse_args()

    _, about, _ = call("GET", "/about")
    version = about.get("version") if isinstance(about, dict) else None
    names, mem = read_runtimes()
    py_cur, ps_cur, node_cur = newest(names, "python"), newest(names, "powercli"), newest(names, "node")
    stale = next((s for s in STALE_CANDIDATES if s not in names), None)
    ps_stale = next((s for s in STALE_PS_CANDIDATES if s not in names), None)
    node_stale = next((s for s in STALE_NODE_CANDIDATES if s not in names), None)
    node_older = next((s for s in OLDER_NODE_CANDIDATES if s not in names and s != node_stale), None)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    prefix = f"pcaprobe_{stamp}"
    module = f"com.pcaprobe.p{stamp}"

    print(f"orchestrator {version}")
    print(f"runtimes offered: {', '.join(names) or '(none)'}")
    print(f"default memory limits: {json.dumps(mem, sort_keys=True)}")
    plan = [("environment", f"{prefix}_py_current", py_cur), ("environment", f"{prefix}_py_stale", stale),
            ("environment", f"{prefix}_powercli", ps_cur), ("environment", f"{prefix}_ps_stale", ps_stale),
            ("environment", f"{prefix}_node_current", node_cur), ("environment", f"{prefix}_node_stale", node_stale),
            ("environment", f"{prefix}_node_older", node_older),
            ("action module", module, None),
            ("action", f"{module}/probe_js", "javascript"), ("action", f"{module}/probe_py_current", py_cur),
            ("action", f"{module}/probe_py_stale", stale), ("action", f"{module}/probe_powercli", ps_cur),
            ("action", f"{module}/probe_ps_stale", ps_stale), ("action", f"{module}/probe_node_current", node_cur),
            ("action", f"{module}/probe_node_stale", node_stale), ("action", f"{module}/probe_node_older", node_older),
            ("action", f"{module}/probe_py_direct_current", f"{py_cur}, named by the action"),
            ("action", f"{module}/probe_py_direct_stale", f"{stale}, named by the action"),
            ("action", f"{module}/probe_ps_direct_stale", f"{ps_stale}, named by the action"),
            ("action", f"{module}/probe_node_direct_stale", f"{node_stale}, named by the action"),
            *[("action", f"{module}/probe_{key}", f"the catalog's {len(cs)} {lang} check(s)")
              for lang, key in LANGS.items() for cs in [(pattern_checks() if a.patterns else {}).get(key)] if cs],
            ("workflow folder", prefix, None), ("workflow", f"{prefix} upgrade probe", None)]
    print("\nwould create, in this order:" if not a.execute else "\ncreating, in this order:")
    for kind, name, rt in plan:
        if rt is None and kind in ("environment",):
            print(f"  {kind:<16} {name}  (skipped: no selector to test)")
            continue
        print(f"  {kind:<16} {name}" + (f"  [{rt}]" if rt else ""))
    if not a.execute:
        print("\nplan only: nothing created. Add --execute to create, run, report and delete.")
        return 0

    taken = {e.get("name") for e in listing("/environments")} | {c.get("name") for c in listing("/categories")}
    if prefix in taken or module in taken or any(str(n).startswith(prefix) for n in taken):
        _fail(2, f"refusing: an object named {prefix}* already exists")

    owner = Owner(prefix, module)
    run = Run(owner)
    # Who signed in, as the caller states it (PROBE_SIGNED_IN_AS, JSON); probe.py sends no call to learn it.
    signed_in_as = public_identity(os.environ.get("PROBE_SIGNED_IN_AS"))
    # The plug-ins this instance carries, read-only (GET /plugins), so a release's target file can be built from it.
    plugins_status, pj, _ = call("GET", "/plugins", ok=(200,))
    plugins, plugin_versions = plugin_list(pj)
    record: dict = {"orchestrator": version, "runtimes": names, "defaultMemory": mem, "signedInAs": signed_in_as,
                    "plugins": plugins, "pluginVersions": plugin_versions, "pluginsRead": plugins_status,
                    "measuredAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "selectors": {"py_current": py_cur, "py_stale": stale, "powercli": ps_cur, "ps_stale": ps_stale,
                                  "node_current": node_cur, "node_stale": node_stale, "node_older": node_older,
                                  "py_direct_current": py_cur, "py_direct_stale": stale, "ps_direct_stale": ps_stale,
                                  "node_direct_stale": node_stale}}
    rc = 0
    try:
        envs: dict[str, str | None] = {}
        for key, rt in (("py_current", py_cur), ("py_stale", stale), ("powercli", ps_cur), ("ps_stale", ps_stale),
                        ("node_current", node_cur), ("node_stale", node_stale), ("node_older", node_older)):
            if not rt:
                envs[key] = None
                continue
            body = json.dumps({"name": f"{prefix}_{key}", "runtime": rt, "version": "1.0.0",
                               "description": "Throwaway upgrade probe", "runtimeMemoryLimit": 0,
                               "runtimeTimeout": 180, "dependencies": {}}).encode()
            status, j, _ = write(owner, f"{prefix}_{key}", "POST", "/environments", body, "application/json")
            if status not in (200, 201, 202) or not isinstance(j, dict) or not j.get("id"):
                record.setdefault("environmentCreate", {})[key] = {"status": status, "answer": str(j)[:300]}
                print(f"  environment {key:<12} [{rt}] create answered {status}: {str(j)[:160]}")
                envs[key] = None
                continue
            run.add(f"environment {key}", j["id"], f"/environments/{j['id']}")
            d = wait_env(j["id"])
            record.setdefault("environments", {})[key] = {
                "runtime": d.get("runtime"), "validationMessage": d.get("validationMessage"),
                "status": d.get("status")}
            envs[key] = j["id"]
            print(f"  environment {key:<12} [{rt}] created; status {d.get('status')}, "
                  f"validationMessage {d.get('validationMessage')!r}")

        status, j, _ = write(owner, module, "POST", "/categories",
                             json.dumps({"name": module, "type": "ScriptModuleCategory"}).encode(),
                            "application/json")
        if status not in (200, 201) or not isinstance(j, dict) or not j.get("id"):
            raise RuntimeError(f"action module create answered {status}: {str(j)[:200]}")
        run.add("action module", j["id"], f"/categories/{j['id']}")

        scripts = {"js": (JS_PROBE, None), "py_current": (PY_PROBE, envs.get("py_current")),
                   "py_stale": (PY_PROBE, envs.get("py_stale")), "powercli": (PS_PROBE, envs.get("powercli")),
                   "ps_stale": (PS_PROBE, envs.get("ps_stale")), "node_current": (NODE_PROBE, envs.get("node_current")),
                   "node_stale": (NODE_PROBE, envs.get("node_stale")), "node_older": (NODE_PROBE, envs.get("node_older"))}
        direct = {"py_direct_current": (PY_PROBE, py_cur), "py_direct_stale": (PY_PROBE, stale),
                  "ps_direct_stale": (PS_PROBE, ps_stale), "node_direct_stale": (NODE_PROBE, node_stale)}
        runner_env = {"pat_js": None, "pat_py": envs.get("py_current"), "pat_node": envs.get("node_current"),
                      "pat_ps": envs.get("powercli")}
        for key, cs in (pattern_checks() if a.patterns else {}).items():
            scripts[key] = (runner(key, cs), runner_env[key])
        created: list[str] = []
        for key, (script, env_id, runtime) in [(k, (s, e, None)) for k, (s, e) in scripts.items()] + [
                (k, (s, None, rt)) for k, (s, rt) in direct.items()]:
            if key in DIRECT and not runtime:
                print(f"  action probe_{key:<17} skipped: no selector to test")
                continue
            if key not in ("js", "pat_js") and key not in DIRECT and env_id is None:
                print(f"  action probe_{key:<12} skipped: its environment was not created")
                continue
            zbytes = action_zip(f"probe_{key}", str(uuid.uuid4()), script, env_id, runtime)
            body, ctype = multipart({"categoryName": module}, f"probe_{key}.action", zbytes)
            status, j, _ = write(owner, f"{module}/probe_{key}", "POST", "/actions", body, ctype)
            if status not in (200, 201, 202, 204):
                if key in DIRECT:  # a refused import of an action naming a stale runtime is a finding, not a failure
                    record.setdefault("actionImport", {})[key] = {"status": status, "answer": str(j)[:300]}
                    print(f"  action probe_{key:<17} [{runtime}] import answered {status}: {str(j)[:160]}")
                    continue
                raise RuntimeError(f"action probe_{key} import answered {status}: {str(j)[:200]}")
            found = [x for x in listing("/actions") if x.get("fqn") == f"{module}/probe_{key}"]
            if not found:
                raise RuntimeError(f"action probe_{key} not visible after import")
            run.add(f"action probe_{key}", found[0]["id"], f"/actions/{found[0]['id']}")
            created.append(key)
            _, ad, _ = call("GET", f"/actions/{found[0]['id']}")
            ad = ad if isinstance(ad, dict) else {}
            record.setdefault("actions", {})[key] = {"runtime": ad.get("runtime"),
                                                     "environment": ad.get("actionEnvironmentName"),
                                                     "validationMessage": ad.get("validationMessage")}
            print(f"  action probe_{key:<12} imported; validationMessage {ad.get('validationMessage')!r}")

        status, j, _ = write(owner, prefix, "POST", "/categories",
                             json.dumps({"name": prefix, "type": "WorkflowCategory"}).encode(),
                            "application/json")
        if status not in (200, 201) or not isinstance(j, dict) or not j.get("id"):
            raise RuntimeError(f"workflow folder create answered {status}: {str(j)[:200]}")
        run.add("workflow folder", j["id"], f"/categories/{j['id']}")
        wf_id = str(uuid.uuid4())
        body, ctype = multipart({}, "probe.workflow", workflow_zip(wf_id, f"{prefix} upgrade probe", module, tuple(created)))
        status, jw, _ = write(owner, f"{prefix} upgrade probe", "POST", f"/workflows?categoryId={j['id']}", body, ctype)
        if status not in (200, 201, 202):
            raise RuntimeError(f"workflow import answered {status}: {str(jw)[:200]}")
        run.add("workflow", wf_id, f"/workflows/{wf_id}")
        owner.workflow_ids.add(wf_id)

        if wf_id not in owner.workflow_ids:  # a run starts only the workflow this run imported
            raise Refused(f"refusing to run workflow {wf_id}: this run did not import it")
        status, _, hdrs = write(owner, f"{prefix} upgrade probe", "POST", f"/workflows/{wf_id}/executions",
                                json.dumps({"parameters": []}).encode(),
                               "application/json")
        loc = hdrs.get("Location") or hdrs.get("location") or ""
        exec_id = loc.rstrip("/").rsplit("/", 1)[-1]
        if status not in (200, 201, 202) or not exec_id:
            raise RuntimeError(f"workflow run answered {status}")
        print(f"  workflow run started; waiting up to {a.timeout}s")
        t0, state = time.time(), "running"
        while state not in ("completed", "failed", "canceled") and time.time() - t0 < a.timeout:
            time.sleep(5)
            _, s, _ = call("GET", f"/workflows/{wf_id}/executions/{exec_id}/state")
            state = s.get("value", state) if isinstance(s, dict) else state
        _, ex, _ = call("GET", f"/workflows/{wf_id}/executions/{exec_id}")
        ex = ex if isinstance(ex, dict) else {}
        report = None
        for p in ex.get("output-parameters") or []:
            if p.get("name") == "report":
                report = ((p.get("value") or {}).get("string") or {}).get("value")
        record["run"] = {"state": state, "seconds": round(time.time() - t0),
                         "exception": ex.get("content-exception")}
        parsed = json.loads(report) if report else {}
        for p in PROBES:
            val = parsed.get(p)
            try:
                record.setdefault("results", {})[p] = json.loads(val) if val else None
            except json.JSONDecodeError:
                record.setdefault("results", {})[p] = val
            record.setdefault("errors", {})[p] = parsed.get(f"{p}_error")
            got = record["results"].get(p)
            if p in LANGS.values() and isinstance(got, dict):  # a pattern runner: its checks and facts, by pattern id
                record.setdefault("patterns", {}).update(got.get("checks") or {})
                record.setdefault("facts", {})[p] = got.get("facts")
        print(f"  workflow run {state} in {record['run']['seconds']}s")
    except RuntimeError as e:  # Refused is a RuntimeError: a refused write stops the run and cleanup still runs
        print(f"  stopped: {e}")
        rc = 2
    finally:
        print("\ncleanup:")
        left = run.cleanup()
        residue = [e.get("name") for e in listing("/environments") if str(e.get("name")).startswith(prefix)]
        residue += [c.get("name") for c in listing("/categories") if str(c.get("name")) in (prefix, module)]
        record["residue"] = left + residue
        record["writes"] = WRITES
        print(f"  residue: {record['residue'] or 'none'}")
        if record["residue"]:
            rc = 1

    show(record)
    if a.record:
        with open(a.record, "w") as f:
            json.dump(record, f, indent=1, sort_keys=True)
            f.write("\n")
        print(f"\nrecord written: {a.record}")
    return rc


def show(r: dict) -> None:
    res, err = r.get("results") or {}, r.get("errors") or {}
    print("\nresults:")
    js = res.get("js") or {}
    if js:
        feats = js.get("features") or {}
        ok = sum(1 for v in feats.values() if str(v).startswith("ok"))
        print(f"  javascript engine {js.get('engine')}; {ok} of {len(feats)} constructs accepted")
        for k, v in feats.items():
            print(f"    {k:<22} {v}")
        for title, part in (("fingerprint (Rhino 1.8.0 and 1.9.0 additions)", "fingerprint"),
                            ("8.x code a newer engine may refuse", "legacy")):
            print(f"  {title}:")
            for k, v in (js.get(part) or {}).items():
                print(f"    {k:<22} {v}")
    elif err.get("js"):
        print(f"  javascript probe failed: {err['js']}")
    for key in ("py_current", "py_stale", "py_direct_current", "py_direct_stale"):
        sel = (r.get("selectors") or {}).get(key)
        v = res.get(key)
        if isinstance(v, dict):
            print(f"  {key:<11} [{sel}] ran on python {v.get('python')}, {len(v.get('distributions') or [])} distributions, "
                  f"getToken {json.dumps(v.get('getToken'))}")
            print(f"    context ({v.get('contextType')}) keys: {', '.join(v.get('contextKeys') or [])}")
        elif sel:
            print(f"  {key:<11} [{sel}] did not run: {not_run(r, err, key)}")
    for key in ("powercli", "ps_stale", "ps_direct_stale"):
        show_ps(key, r, res, err)
    for key in ("node_current", "node_stale", "node_older", "node_direct_stale"):
        sel = (r.get("selectors") or {}).get(key)
        v = res.get(key)
        if isinstance(v, dict):
            print(f"  {key:<12} [{sel}] ran on node {v.get('node')}: " + ", ".join(
                f"{k} {v.get(k)}" for k in ("util_isString", "util_isArray", "crypto_createCipher",
                                            "crypto_createCipheriv", "util_isString_call")))
        elif sel:
            print(f"  {key:<12} [{sel}] did not run: {not_run(r, err, key)}")
    show_patterns(r)


def not_run(r: dict, err: dict, key: str) -> object:
    """Why a probe has no result: its run error, or the refusal of the environment or the import it needed."""
    return err.get(key) or (r.get("environmentCreate") or {}).get(key) or (r.get("actionImport") or {}).get(key)


def show_patterns(r: dict) -> None:
    """The pattern catalog's checks as this instance answered them, and the facts the runners read."""
    pats = r.get("patterns") or {}
    if pats:
        print(f"  pattern checks: {len(pats)} (the 8.18 form, then the fix)")
        for pid, v in sorted(pats.items()):
            print(f"    {pid:<38} {str(v.get('before'))[:58]:<58} | {str(v.get('after'))[:58]}")
    for key, facts in (r.get("facts") or {}).items():
        print(f"  facts {key}: {json.dumps(facts, sort_keys=True)[:400]}")


def show_ps(key: str, r: dict, res: dict, err: dict) -> None:
    v = res.get(key)
    if isinstance(v, dict):
        mods = v.get("modules") or []
        print(f"  {key:<11} [{(r.get('selectors') or {}).get(key)}] ran on powershell {v.get('powershell')}, "
              f"{len(mods)} modules")
        for m in mods:
            if re.match(r"(VMware\.PowerCLI|VCF\.PowerCLI|PowerNSX|PowervRA|VMware\.Sdk\.Vcf\.|VMware\.VimAutomation\.Core)", m):
                print(f"    {m}")
        for name, outcome in (v.get("imports") or {}).items():
            print(f"    Import-Module {name:<26} {outcome}")
    elif (r.get("selectors") or {}).get(key):
        print(f"  {key:<11} did not run: {not_run(r, err, key)}")


if __name__ == "__main__":
    sys.exit(main())
