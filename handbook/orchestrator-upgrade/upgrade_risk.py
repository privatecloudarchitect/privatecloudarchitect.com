#!/usr/bin/env python3
"""upgrade_risk.py: read an Orchestrator before you upgrade it, and list what the upgrade will break.

Read-only: every call is a GET. It reads every action environment, every action, every workflow
definition, the plug-ins, the plug-in hosts, scheduled tasks and policies, and checks them against
the release you are moving to. The target is either a file in targets/ (the runtimes and plug-ins a
release was measured to offer) or a live instance already on that release (--target-host).

What it checks, and why each check exists. Measured on the reference estate: an upgrade keeps the
runtime selector an environment, an action or a scriptable task stores; the object then reports
MISSING_RUNTIME and still runs, on the newest runtime of the same family the target offers. So a
selector does not stop your content; the code meeting a newer runtime is what breaks.

  R1  CHECK   a selector the target does not offer: the object will run on the target's runtime of
              that family, unproven. An action bound to such an environment reports nothing of its own,
              so it is listed under its environment. qualify.py runs it there before you trust it.
  R2  CHECK   a selector this instance already does not offer: it already runs on the newest.
  R3  BREAKS  a Python standard-library module the target's Python no longer ships.
  R4  CHECK   the Command scripting object: removed in 8.17, so it did not run on 8.18 either; present on 9.1.2.
  R5  BREAKS  a plug-in installed here that the target does not ship.
  R6  CHECK   environment dependencies to rebuild on the target selector, pinned and unpinned.
  R7  BREAKS  Python that calls context.getToken() as an attribute: the context is a dict.
      CHECK   any use of getToken, to run on the target on a fresh and on a refreshed token.
  R8  BREAKS  PowerShell that imports a module the target's PowerCLI runtime does not install;
      CHECK   one that pins a module version, because the version numbers change between releases.
  R9  CHECK   JavaScript that reaches Java classes, and constructs the source and target engines
              answer differently (needs --source-probe; the target's set is in its targets file).
  R10 CHECK   plug-in hosts to re-test: VM Apps hosts, PowerShell hosts, SSH hosts.
  R11 CHECK   scheduled tasks and policies.
  R12 CHECK   scripts that carry characters outside ASCII.

  An R finding names the catalog patterns it covers, on a line of its own ("pattern: ...").

The pattern rules: every pattern in patterns.json (beside this script) with a `detect` regex, read at
run time, so the scan and the page that renders the catalog cannot drift. Each regex runs line by line,
exactly as the page prints it, over the code of the scripts of its runtime (the language each action or
scriptable task declares, resolved as above; .js files that assign exports.handler are Node.js), with
comments blanked first: a pattern named only in a comment is not a finding (code_lines says how, and its
limits). A pattern that names an environment's dependency list reads it too, and a platform pattern reads
what its look_for names (PATTERN_SCOPE). Each finding prints after R1 to R12 under how the pattern fails:
  SILENT  runs, with a different result        DATA  fails on some inputs only
  PATH    fails when that line runs            LOAD  fails before any of the script runs
  WARNS   runs as before and prints a new warning; the card says what it warns of
with the pattern id, its title, the R rule that also covers it, the object and each matching line
(--redact prints the line numbers only). "[the fix keeps this line]" marks a pattern whose fix keeps the
flagged line (the catalog's detect_keeps_fix): the finding prompts a check of the certificate, key or input,
and stays after the fix. The closing "patterns:" line counts them and names any pattern that could not run.

Usage:
    export VRO_HOST=orchestrator.example.net
    export VRO_TOKEN=<a bearer this appliance accepts>
    export TLS_VERIFY=false                                  # only on a self-signed lab CA
    python3 upgrade_risk.py --target targets/9.1.1.json
    python3 upgrade_risk.py --target targets/9.1.1.json --target-probe records/probe-9.1.1.json
    python3 upgrade_risk.py --target-host <fqdn-on-the-target-release>   # VRO_TARGET_TOKEN, else VRO_TOKEN
    python3 upgrade_risk.py --compare records/probe-9.1.0.0400.json records/probe-9.1.1.json
    python3 upgrade_risk.py --target targets/9.1.1.json --redact --record risk.json
    python3 upgrade_risk.py --target targets/9.1.1.json --files examples/at-risk/*      # no instance needed

Exit 0 nothing at risk; 1 at least one finding; 2 a read failed; 5 unknown option.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from urllib import error as _er
from urllib import request as _rq

BASE = "/vco/api"
CTX = ssl.create_default_context()
if os.environ.get("TLS_VERIFY", "true").lower() in ("0", "false", "no"):
    CTX.check_hostname = False
    CTX.verify_mode = ssl.CERT_NONE

# Python standard-library modules removed by release: 3.12 (PEP 632 and the asyncore family) and
# 3.13 (PEP 594, the "dead batteries"). A script that imports one fails at import on that Python.
PY_REMOVED = {
    (3, 12): ("distutils", "imp", "asynchat", "asyncore", "smtpd"),
    (3, 13): ("aifc", "audioop", "cgi", "cgitb", "chunk", "crypt", "imghdr", "mailcap", "msilib", "nis",
              "nntplib", "ossaudiodev", "pipes", "sndhdr", "spwd", "sunau", "telnetlib", "uu", "xdrlib",
              "lib2to3"),
}

# JavaScript constructs the probe measures, with a pattern that finds each in a script. A construct is
# reported only when the two probe records disagree about it.
JS_DETECT = {
    "e4x_xml_literal": r"\bnew\s+XML(?:List)?\s*\(",
    "for_each_in": r"\bfor\s+each\s*\(",
    "define_getter": r"__define[GS]etter__",
    "let_loop_closure": r"\bfor\s*\(\s*let\b",
    "proto_property": r"__proto__",
    "date_slash_format": r"new\s+Date\(\s*['\"]\d{4}/",
    "class_declaration": r"(?m)^\s*class\s+\w+",
    "spread_array": r"\[\s*\.\.\.\w",
    "async_await": r"\basync\s+function\b",
    "regex_named_groups": r"\(\?<\w+>",
    "regex_lookbehind": r"\(\?<[=!]",
}
PY_TOKEN_ATTR = re.compile(r"\bcontext\s*\.\s*getToken\s*\(")
JAVA_ACCESS = re.compile(r"\b(?:java|javax|Packages)\.[a-z]\w*|\bJavaImporter\b|\bimportPackage\s*\(|\bimportClass\s*\(")
COMMAND_OBJECT = re.compile(r"\bnew\s+Command\s*\(")
PS_PIN = re.compile(r"(?i)(?:-RequiredVersion|-MinimumVersion|-MaximumVersion|\b(?:Required|Module|Maximum)Version\s*=)")
PS_IMPORT = re.compile(r"(?im)^\s*(?:Import-Module\s+(?:-Name\s+)?|#Requires\s+-Modules?\s+|using\s+module\s+)['\"]?([A-Za-z][\w.\-]*)")
PY_IMPORT = re.compile(r"(?m)^\s*(?:import\s+([\w.]+(?:\s*,\s*[\w.]+)*)|from\s+([\w.]+)\s+import\b)")
SAFE_ENUM = re.compile(r"^[A-Za-z][A-Za-z0-9 _.\-]{0,40}$")
NODE_HANDLER = re.compile(r"\b(?:module\.)?exports\.handler\s*=")

# The pattern catalog, and how a pattern fails, in the order the findings print.
CATALOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "patterns.json")
FAILS = ("silent", "data", "path", "load", "warns")
# A script's language (the selector family, or JavaScript) as the catalog names its runtime.
LANG_RUNTIME = {"python": "python", "node": "nodejs", "powershell": "powershell", "powercli": "powershell",
                "javascript": "javascript"}
# Where a pattern is looked for, when not only in the scripts of its runtime. "dependencies" is an
# environment's dependency list, one name==version per line; "environment" the environment as the API
# stores it ({"runtime": ..., "dependencies": {...}}); "selector" the runtime an action or scriptable task
# names itself; "declarations" the parameter and attribute types of actions and workflows, one per line in
# the workflow XML form (<input><param name="x" type="VC:VirtualMachine"/></input>; an action's return
# type as <result type="..."/>); "script:*" the code of every script, "script:<runtime>" the code of one
# runtime's scripts. "text:*" is every script's whole text, comments included: the one pattern it serves is
# about the text a package export carries, and an export carries the comments. A platform pattern this table
# does not name is not run, and the patterns line says so.
PATTERN_SCOPE = {
    "py-deps-no-wheel-for-314": ("dependencies",),
    "nodejs-native-addon-abi": ("script", "dependencies"),
    "ps-powervra-removed": ("script", "dependencies"),
    "plat-selector-runs-on-newest": ("environment", "selector"),
    "plat-env-public-repository": ("environment",),
    "plat-third-party-plugins": ("declarations",),
    "plat-plugin-vum-removed": ("declarations", "script:javascript"),
    "plat-any-output-plugin-object": ("declarations",),
    "plat-unicode-package-export": ("text:*",),
}
# How each language writes a comment: the line marker, the block's open and close, and its strings as
# (quote, escape character, a doubled quote stands for one, may span lines).
COMMENTS = {
    "js": ("//", ("/*", "*/"), (("`", "\\", False, True), ("'", "\\", False, False), ('"', "\\", False, False))),
    "py": ("#", None, (('"""', "\\", False, True), ("'''", "\\", False, True), ("'", "\\", False, False),
                       ('"', "\\", False, False))),
    "ps": ("#", ("<#", "#>"), (("'", None, True, True), ('"', "`", True, True))),
}
LANG_COMMENTS = {"javascript": "js", "node": "js", "python": "py", "powershell": "ps", "powercli": "ps"}
LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85  "
EOL = re.compile(r"[\r\n]")
PS_HERE = {"@'": re.compile(r"[\r\n][ \t]*'@"), '@"': re.compile(r'[\r\n][ \t]*"@')}
PY_STRING_HEAD = re.compile(r"(\s*)[rRuUbBfF]{0,2}")
# The catalog patterns each rule covers. A finding names those its own evidence concerns: R3 and R8 by
# module, R5 by plug-in, R6 by the environment's family, R9 and R10 by what they found (R10's SSH host by
# the server's SSH cipher setting, a pattern with no detect of its own).
RULE_PATTERNS = {
    "R1": ("plat-selector-runs-on-newest",),
    "R2": ("plat-selector-runs-on-newest",),
    "R3": ("py-removed-distutils", "py-removed-imp", "py-removed-crypt", "py-removed-dead-batteries"),
    "R4": ("js-command-object",),
    "R5": ("plat-third-party-plugins", "plat-plugin-vum-removed"),
    "R6": ("plat-env-public-repository", "py-deps-no-wheel-for-314", "nodejs-native-addon-abi"),
    "R7": ("py-context-gettoken",),
    "R8": ("ps-import-vmware-powercli", "ps-powernsx-removed", "ps-powervra-removed", "ps-threadjob-module-name",
           "ps-powercli-relocated-commands", "ps-powercli-module-version-pin"),
    "R9": ("js-java-class-access",),
    "R10": ("plat-config-properties",),
    "R11": ("plat-scheduled-tasks-policies",),
    "R12": ("plat-unicode-package-export",),
}
PATTERN_RULES = {p: tuple(r for r in RULE_PATTERNS if p in RULE_PATTERNS[r]) for ps in RULE_PATTERNS.values() for p in ps}
# R3: a removed module's own pattern; every other removed module is PEP 594's (py-removed-dead-batteries).
PY_MODULE_PATTERN = {"distutils": "py-removed-distutils", "imp": "py-removed-imp", "crypt": "py-removed-crypt"}
# R8: a module the target does not install, by name (lower case).
PS_MODULE_PATTERN = {"vmware.powercli": "ps-import-vmware-powercli", "powernsx": "ps-powernsx-removed",
                     "powervra": "ps-powervra-removed", "threadjob": "ps-threadjob-module-name",
                     "vmware.powercli.vcenter": "ps-powercli-relocated-commands",
                     "vmware.powercli.sdk": "ps-powercli-relocated-commands"}
R6_FAMILY_PATTERN = {"python": "py-deps-no-wheel-for-314", "node": "nodejs-native-addon-abi"}
SHOWN_HITS = 5


class Reader:
    def __init__(self, host: str, token: str):
        if not host or not token:
            print("set VRO_HOST and VRO_TOKEN first", file=sys.stderr)
            sys.exit(2)
        self.host, self.token = host, token

    def get(self, path: str, missing_ok: bool = False):
        req = _rq.Request(f"https://{self.host}{BASE}{path}", headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/json"})
        try:
            with _rq.urlopen(req, context=CTX, timeout=120) as r:
                return json.loads(r.read().decode() or "{}")
        except _er.HTTPError as e:
            if missing_ok and e.code == 404:
                return None
            raise SystemExit(_read_failed(f"GET {path} answered {e.code}"))
        except _er.URLError as e:
            raise SystemExit(_read_failed(f"GET {path} failed: {e.reason}"))

    def listing(self, path: str) -> list[dict]:
        j = self.get(path) or {}
        links = j.get("link") or (j.get("relations") or {}).get("link") or []
        return [{a["name"]: a.get("value") for a in li.get("attributes", [])} for li in links if li.get("attributes")]

    def many(self, paths: list[str]) -> list:
        with ThreadPoolExecutor(8) as ex:
            return list(ex.map(lambda p: self.get(p, missing_ok=True), paths))


def _read_failed(msg: str) -> int:
    print(f"read failed: {msg}", file=sys.stderr)
    return 2


def family(sel: str | None) -> str:
    return (sel or "").split(":", 1)[0].lower()


def version_tuple(sel: str) -> tuple[int, ...]:
    m = re.match(r"[a-z]+:(\d+(?:\.\d+)*)", sel or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def runs_on(sel: str, here: list[str], there: list[str]) -> str:
    a, b = successor(sel, here) or "?", successor(sel, there) or "?"
    return f"runs on {a}" if a == b else f"runs on {a} here and {b} there"


def successor(sel: str, offered: list[str]) -> str | None:
    """The newest selector of the same family the target offers."""
    cands = [s for s in offered if family(s) == family(sel)]
    return sorted(cands, key=lambda s: tuple(int(x) for x in re.findall(r"\d+", s)))[-1] if cands else None


def load_target(args) -> dict:
    if args.target:
        with open(args.target) as f:
            return json.load(f)
    tok = os.environ.get("VRO_TARGET_TOKEN") or os.environ.get("VRO_TOKEN", "")
    t = Reader(args.target_host, tok)
    rt = t.get("/server-configuration/polyglot-runtimes") or {}
    about = t.get("/about") or {}
    return {"release": "read live", "orchestrator": about.get("version"),
            "runtimes": list(rt.get("o11n-polyglot-runtime") or []),
            "plugins": sorted(p.get("moduleName") for p in (t.get("/plugins") or {}).get("plugins", [])),
            "deprecatedPlugins": {}}


def load_probe(path: str | None) -> dict:
    if not path:
        return {}
    with open(path) as f:
        return json.load(f)


class Names:
    """With --redact every object name becomes its kind and a number, so the transcript can be shared."""

    def __init__(self, redact: bool):
        self.redact, self.seen = redact, {}

    def __call__(self, kind: str, name: str) -> str:
        if not self.redact:
            return name
        key = (kind, name)
        if key not in self.seen:
            self.seen[key] = f"{kind}-{sum(1 for k in self.seen if k[0] == kind) + 1}"
        return self.seen[key]


def code_lines(text: str, lang: str | None) -> list[str]:
    """The script's lines with its comments blanked, so a pattern rule matches code only; line numbers and
    columns stay. JavaScript and Node.js: // and /* */. Python: # and docstrings (a string that is a
    statement of its own). PowerShell: # and <# #>, keeping a #Requires line, which PowerShell executes.
    String literals are read as strings, so a // or # inside one stays code. Limits: a JavaScript
    regular-expression literal is read as code, so a // or /* inside one starts a comment; a template
    literal's ${...} is read as part of the string; a PowerShell # glued to a word (a#b) is read as code."""
    style = LANG_COMMENTS.get(lang or "")
    if not style:
        return text.splitlines()
    line_mark, block, quotes = COMMENTS[style]
    out, n, i, depth = list(text), len(text), 0, 0

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if out[k] not in LINE_BREAKS:
                out[k] = " "

    def eol(k: int) -> int:
        m = EOL.search(text, k)
        return m.start() if m else n

    def bol(k: int) -> int:
        return max(text.rfind("\n", 0, k), text.rfind("\r", 0, k)) + 1

    def close(j: int, q: str, esc: str | None, doubled: bool, multiline: bool) -> int:
        """The index just past the string whose body starts at j."""
        while j < n:
            if esc and text[j] == esc:
                j += 2
            elif doubled and text.startswith(q + q, j):
                j += 2
            elif text.startswith(q, j):
                return j + len(q)
            elif not multiline and text[j] in "\r\n":
                return j
            else:
                j += 1
        return n

    while i < n:
        if block and text.startswith(block[0], i):
            e = text.find(block[1], i + len(block[0]))
            e = n if e < 0 else e + len(block[1])
            blank(i, e)
            i = e
            continue
        if text.startswith(line_mark, i) and (style != "ps" or i == 0 or text[i - 1].isspace() or text[i - 1] in ";{}()|&"):
            e = eol(i)
            if not (style == "ps" and re.match(r"#requires\b", text[i:e], re.I) and not text[bol(i):i].strip()):
                blank(i, e)
            i = e
            continue
        if style == "ps" and text[i:i + 2] in PS_HERE and not text[i + 2:eol(i)].strip():
            m = PS_HERE[text[i:i + 2]].search(text, i)
            i = m.end() if m else n
            continue
        q = next((qq for qq in quotes if text.startswith(qq[0], i)), None)
        if q:
            end = close(i + len(q[0]), *q)
            if style == "py":
                ls = bol(i)
                head = PY_STRING_HEAD.fullmatch(text, ls, i)
                rest = text[end:eol(end)].strip()
                if (depth == 0 and head and (not rest or rest.startswith("#"))
                        and not text[max(0, ls - 200):ls].rstrip().endswith("\\")):
                    blank(ls + len(head.group(1)), end)
            i = end
            continue
        if style == "py" and text[i] in "([{":
            depth += 1
        elif style == "py" and text[i] in ")]}":
            depth = max(0, depth - 1)
        i += 1
    return "".join(out).splitlines()


def load_catalog(path: str = CATALOG) -> dict:
    """The pattern rules from the catalog. A pattern that cannot run is named in `skipped`, never dropped
    silently; a catalog that cannot be read leaves R1 to R12 running and says so in `error`."""
    name = os.path.basename(path)
    try:
        with open(path, encoding="utf-8") as f:
            pats = json.load(f)["patterns"]
        if not isinstance(pats, list):
            raise ValueError("patterns is not a list")
    except FileNotFoundError:
        return {"file": name, "total": 0, "rules": [], "skipped": [], "error": f"{name} not found beside upgrade_risk.py"}
    except (OSError, ValueError, KeyError, TypeError) as e:
        return {"file": name, "total": 0, "rules": [], "skipped": [], "error": f"{name} unreadable ({e.__class__.__name__})"}
    rules, skipped = [], []
    for i, p in enumerate(pats):
        if not isinstance(p, dict) or not p.get("detect"):
            continue
        pid, runtime = str(p.get("id")), p.get("runtime")
        scope = PATTERN_SCOPE.get(pid) or (None if runtime == "platform" else ("script",))
        if scope is None:
            skipped.append(f"{pid} (a platform pattern with no scope here)")
            continue
        if p.get("fails") not in FAILS:
            skipped.append(f"{pid} (fails {p.get('fails')!r})")
            continue
        try:
            rx = re.compile(p["detect"])
        except (re.error, TypeError) as e:
            skipped.append(f"{pid} (regex: {e})")
            continue
        rules.append({"id": pid, "title": str(p.get("title") or pid), "fails": p["fails"], "runtime": runtime,
                      "scope": scope, "rx": rx, "order": i, "keeps": bool(p.get("detect_keeps_fix"))})
    return {"file": name, "total": len(pats), "rules": rules, "skipped": skipped, "error": None}


def in_scope(rule: dict, item: dict) -> bool:
    """Whether a pattern rule reads this item: its scripts or dependency list when the runtime is the
    pattern's own, and for a platform pattern whatever its scope names."""
    kind, rt = item["kind"], LANG_RUNTIME.get(item.get("lang") or "")
    for s in rule["scope"]:
        if s == kind and (rule["runtime"] == "platform" or rt == rule["runtime"]):
            return True
        if kind == "script" and s in ("script:*", f"script:{rt}", "text:*"):
            return True
    return False


def check_patterns(items: list[dict], catalog: dict, add) -> None:
    """The catalog's rules: each regex, line by line, over every item in its scope; over a script's code
    (comments blanked) unless the rule reads its whole text. One finding per pattern and object, holding
    every line that matched, as the script writes it."""
    for rule in catalog.get("rules") or []:
        for it in items:
            if not in_scope(rule, it):
                continue
            view = it["code"] if it["kind"] == "script" and "text:*" not in rule["scope"] else it["lines"]
            hits = [(n, it["lines"][n - 1]) for n, line in enumerate(view, 1) if rule["rx"].search(line)]
            if hits:
                add(rule, it, hits)


def _excerpt(line: str, rx) -> str:
    s = line.strip()
    if len(s) <= 140:
        return s
    m = rx.search(s)
    a = max(0, (m.start() if m else 0) - 40)
    return ("..." if a else "") + s[a:a + 140] + ("..." if a + 140 < len(s) else "")


def pattern_finding(rule: dict, item: dict, hits: list, obj: str, redact: bool) -> dict:
    """A pattern finding: severity is how the pattern fails. Script and declaration lines are the reader's
    own text, so --redact prints their numbers only; a selector or a dependency is printed as R1 and R6
    print it."""
    word = {"script": "line", "dependencies": "dependency", "environment": "environment", "selector": "runtime",
            "declarations": "declaration"}[item["kind"]]
    hidden = redact and item["kind"] in ("script", "declarations")
    shown = []
    for n, line in hits[:SHOWN_HITS]:
        if hidden:
            shown.append(f"{word} {n}")
        elif item["kind"] == "script":
            shown.append(f"line {n}: {_excerpt(line, rule['rx'])}")
        else:
            shown.append(f"{word} {_excerpt(line, rule['rx'])}")
    if len(hits) > SHOWN_HITS:
        more = [str(n) for n, _ in hits[SHOWN_HITS:]]
        shown.append(f"... {len(more)} more {word}s: " + ", ".join(more[:20]) + (" ..." if len(more) > 20 else ""))
    return {"check": rule["id"], "severity": rule["fails"].upper(), "object": obj, "detail": "; ".join(shown),
            "lines": shown, "title": rule["title"], "fails": rule["fails"], "order": rule["order"], "keeps": rule["keeps"]}


def check_scripts(scripts: list[dict], target: dict, sprobe: dict, tprobe: dict, add) -> None:
    """The checks that read script text. They run the same on an instance read live and on files
    exported from one (--files), so content kept in source control can be checked before an upgrade."""
    there_rt = list(target.get("runtimes") or [])
    # R3: Python modules the target's Python removed.
    there_py = max((version_tuple(s) for s in there_rt if family(s) == "python"), default=())
    removed = {m: v for v, ms in PY_REMOVED.items() for m in ms if there_py and there_py >= v}
    for s in scripts:
        if s["lang"] != "python":
            continue
        mods = set()
        for m in PY_IMPORT.finditer(s["text"]):
            for part in (m.group(1) or m.group(2) or "").split(","):
                mods.add(part.strip().split(".")[0])
        hit = sorted(m for m in mods if m in removed)
        if hit:
            add("R3", "BREAKS", s["label"],
                "imports " + ", ".join(f"{m} (removed in Python {'.'.join(map(str, removed[m]))})" for m in hit)
                + f"; target Python {'.'.join(map(str, there_py))}",
                patterns=sorted({PY_MODULE_PATTERN.get(m, "py-removed-dead-batteries") for m in hit}))

    # R4: the Command object.
    for s in scripts:
        if s["lang"] == "javascript" and COMMAND_OBJECT.search(s["text"]):
            add("R4", "CHECK", s["label"], "uses new Command(...), which did not run on 8.18 (removed in 8.17); "
                "run the command over SSH or a polyglot action",
                patterns=RULE_PATTERNS["R4"])

    # R7: context.getToken(). Measured on 9.1.0.0400 and 9.1.1: the Python context is a dict, so the
    # attribute form raises AttributeError and only context["getToken"]() reaches the function.
    for s in scripts:
        if s["lang"] != "python" or "getToken" not in s["text"]:
            continue
        if PY_TOKEN_ATTR.search(s["text"]):
            add("R7", "BREAKS", s["label"], "calls context.getToken(): the Python context is a dict, so this raises "
                "AttributeError; call context[\"getToken\"]()", patterns=RULE_PATTERNS["R7"])
        add("R7", "CHECK", s["label"], "uses getToken: run it on the target on a fresh token and again after the token "
            "refreshes; probe.py makes the same call", patterns=RULE_PATTERNS["R7"])

    # R8: PowerShell modules imported by name.
    tlist = ((tprobe.get("results") or {}).get("powercli") or {}).get("modules") or target.get("powercliModules") or []
    tmods = {m.split("==")[0].lower(): m.split("==", 1)[-1] for m in tlist}
    for s in scripts:
        if s["lang"] not in ("powershell", "powercli"):
            continue
        for mod in sorted({m.group(1) for m in PS_IMPORT.finditer(s["text"])}):
            named = [PS_MODULE_PATTERN[mod.lower()]] if mod.lower() in PS_MODULE_PATTERN else []
            if tmods and mod.lower() not in tmods:
                add("R8", "BREAKS", s["label"], f"imports {mod}, which the target's PowerCLI runtime does not install",
                    patterns=named)
            elif not tmods:
                add("R8", "CHECK", s["label"], f"imports {mod}: confirm the target installs it (probe.py)", patterns=named)
        if PS_PIN.search(s["text"]):
            core = tmods.get("vmware.vimautomation.core")
            add("R8", "CHECK", s["label"], "pins a module version" + (
                f"; on the target VMware.VimAutomation.Core is {core}" if core else "") + ": compare the pin with the target's modules",
                patterns=["ps-powercli-module-version-pin"])

    # R9: Java access always; constructs only where the two engines were measured to disagree.
    sf = ((sprobe.get("results") or {}).get("js") or {}).get("features") or {}
    tf = ((tprobe.get("results") or {}).get("js") or {}).get("features") or target.get("jsFeatures") or {}
    differ = {k for k in JS_DETECT if k in sf and k in tf and sf[k] != tf[k]}
    for s in scripts:
        if s["lang"] != "javascript" or not s["text"]:
            continue
        if JAVA_ACCESS.search(s["text"]):
            add("R9", "CHECK", s["label"], "reaches Java classes: the engine and its class access change between releases; run it on the target",
                patterns=RULE_PATTERNS["R9"])
        for k in sorted(differ):
            if re.search(JS_DETECT[k], s["text"]):
                add("R9", "BREAKS" if str(tf[k]).startswith("FAIL") else "CHECK", s["label"],
                    f"uses {k}: here {sf[k]!r}, on the target {tf[k]!r}")

    # R12: characters outside ASCII.
    for s in scripts:
        odd = {ch for ch in s["text"] if ord(ch) > 127}
        if odd:
            astral = any(ord(ch) > 0xFFFF for ch in odd)
            add("R12", "CHECK", s["label"],
                f"{len(odd)} distinct non-ASCII characters{', including emoji or other characters beyond the BMP' if astral else ''}: "
                "9.1.1.0 lists such characters as encoded on package export; remove them before content moves by package",
                patterns=RULE_PATTERNS["R12"])


def declarations(doc: dict, workflow: bool) -> list[str]:
    """The types an action or a workflow declares, one per line in the workflow XML form the catalog's
    platform regexes read."""
    def params(block) -> list:
        ps = (block or {}).get("param") if isinstance(block, dict) else block
        return [p for p in ps or [] if isinstance(p, dict)]
    if workflow:
        return ([f'<input><param name="{p.get("name")}" type="{p.get("type")}"/></input>' for p in params(doc.get("input"))]
                + [f'<output><param name="{p.get("name")}" type="{p.get("type")}"/></output>' for p in params(doc.get("output"))]
                + [f'<attrib name="{p.get("name")}" type="{p.get("type")}"/>' for p in params(doc.get("attrib"))])
    return ([f'<input><param name="{p.get("name")}" type="{p.get("type")}"/></input>' for p in params(doc.get("input-parameters"))]
            + ([f'<result type="{doc.get("output-type")}"/>'] if doc.get("output-type") else []))


def scan(r: Reader, target: dict, sprobe: dict, tprobe: dict, names: Names,
         catalog: dict | None = None) -> tuple[dict, list[dict]]:
    about = r.get("/about") or {}
    here_rt = list((r.get("/server-configuration/polyglot-runtimes") or {}).get("o11n-polyglot-runtime") or [])
    there_rt = list(target.get("runtimes") or [])
    plugins = sorted(p.get("moduleName") for p in (r.get("/plugins") or {}).get("plugins", []))

    envs_l = r.listing("/environments")
    envs = {e["id"]: d for e, d in zip(envs_l, r.many([f"/environments/{e['id']}" for e in envs_l])) if d}
    acts_l = r.listing("/actions")
    acts = [d for d in r.many([f"/actions/{a['id']}" for a in acts_l]) if d]
    wfs_l = r.listing("/workflows")
    wf_content = r.many([f"/workflows/{w['id']}/content" for w in wfs_l])

    # Every script with its language and the selector it resolves to. A scriptable task may name an
    # environment ("environment:<id>") instead of a runtime; it then carries that environment's runtime.
    scripts: list[dict] = []
    bound: dict[str, list[str]] = defaultdict(list)
    for a in acts:
        env = envs.get(a.get("actionEnvironmentId") or "")
        sel = a.get("runtime") or (env or {}).get("runtime")
        label = ("action", a.get("fqn") or f"{a.get('module')}/{a.get('name')}")
        if env:
            bound[env["id"]].append(label)
        scripts.append({"kind": "action", "label": label, "selector": sel, "via_env": env.get("id") if env else None,
                        "lang": family(sel) or "javascript", "text": a.get("script") or "",
                        "validation": a.get("validationMessage")})
    poly_tasks = 0
    for w, ct in zip(wfs_l, wf_content):
        if not ct:
            continue
        for it in ct.get("workflow-item") or []:
            if it.get("type") != "task":
                continue
            text = ((it.get("script") or {}).get("value")) or ""
            rt = it.get("runtime")
            env = None
            if rt and rt.startswith("environment:"):
                env = envs.get(rt.split(":", 1)[1])
                sel = (env or {}).get("runtime")
            else:
                sel = rt
            if it.get("script-module"):
                continue  # an action element: its script is the action's, read above
            if rt:
                poly_tasks += 1
            label = ("workflow", w.get("name") or w["id"], it.get("display-name") or it.get("name"))
            if env:
                bound[env["id"]].append(label)
            scripts.append({"kind": "scriptable task", "label": label, "selector": sel, "via_env": env.get("id") if env else None,
                            "lang": family(sel) or "javascript", "text": text, "validation": it.get("validation-message")})

    tasks = ((r.get("/tasks") or {}).get("relations") or {}).get("total", 0)
    policies = ((r.get("/policies") or {}).get("relations") or {}).get("total", 0)

    findings: list[dict] = []

    def show(label: tuple) -> str:
        """An object's printed name, numbered only when it is reported and --redact is on."""
        if label[0] == "workflow" and len(label) > 2:
            return f"scriptable task {names('workflow', label[1])} / {label[2]}"
        return f"{label[0]} {names(label[0], label[1])}"

    def add(check: str, sev: str, obj, detail: str, patterns=()) -> None:
        findings.append({"check": check, "severity": sev, "object": show(obj) if isinstance(obj, tuple) else obj,
                         "detail": detail, "patterns": list(patterns)})

    # R1, R2: selectors. Environments first; the actions and tasks that inherit one are named under it.
    for eid, e in envs.items():
        sel = e.get("runtime")
        if sel in here_rt and sel in there_rt:
            continue
        label = ("environment", e.get("name") or eid)
        heirs = [show(h) for h in bound.get(eid, [])]
        tail = f"; {len(heirs)} bound: " + ", ".join(heirs[:6]) + (" ..." if len(heirs) > 6 else "") if heirs else ""
        if sel not in here_rt:
            add("R2", "CHECK", label, f"{sel} is not offered here (MISSING_RUNTIME); {runs_on(sel, here_rt, there_rt)}{tail}",
                patterns=RULE_PATTERNS["R2"])
        elif sel not in there_rt:
            add("R1", "CHECK", label, f"{sel} -> runs on {successor(sel, there_rt) or 'no runtime of this family'}, "
                f"unproven: qualify it there{tail}", patterns=RULE_PATTERNS["R1"])
    for s in scripts:
        if s["via_env"] or not s["selector"]:
            continue
        if s["selector"] not in here_rt:
            add("R2", "CHECK", s["label"], f"{s['selector']} is not offered here (MISSING_RUNTIME); "
                f"{runs_on(s['selector'], here_rt, there_rt)}", patterns=RULE_PATTERNS["R2"])
        elif s["selector"] not in there_rt:
            add("R1", "CHECK", s["label"],
                f"{s['selector']} -> runs on {successor(s['selector'], there_rt) or 'no runtime of this family'}, "
                "unproven: qualify it there", patterns=RULE_PATTERNS["R1"])

    check_scripts(scripts, target, sprobe, tprobe, add)

    # R5: plug-ins the target does not ship; deprecations noted.
    tplug = set(target.get("plugins") or [])
    for p in plugins:
        if tplug and p not in tplug:
            add("R5", "BREAKS", f"plug-in {p}", "installed here, not shipped by the target: content that calls it fails",
                patterns=["plat-plugin-vum-removed" if p == "VUM" else "plat-third-party-plugins"])
        elif p in (target.get("deprecatedPlugins") or {}):
            add("R5", "CHECK", f"plug-in {p}", (target["deprecatedPlugins"][p] or "deprecated on the target"))

    # R6: dependencies to rebuild when the environment's selector changes or does not resolve.
    for eid, e in envs.items():
        deps = e.get("dependencies") or {}
        sel = e.get("runtime")
        if deps and (sel not in there_rt or sel not in here_rt):
            pinned = sorted(f"{k}=={v}" for k, v in deps.items() if v)
            loose = sorted(k for k, v in deps.items() if not v)
            add("R6", "CHECK", ("environment", e.get("name") or eid),
                f"rebuild on {successor(sel, there_rt) or '?'} and read the install log; pinned: {', '.join(pinned) or 'none'}; "
                f"unpinned: {', '.join(loose) or 'none'}",
                patterns=["plat-env-public-repository"] + ([R6_FAMILY_PATTERN[family(sel)]] if family(sel) in R6_FAMILY_PATTERN else []))

    # R10: plug-in hosts.
    for plug, kind, keep in (("VRA", "VM Apps host", ("connectionType", "sessionMode")),
                             ("PowerShell", "PowerShell host", ("type", "transportProtocol", "authentication")),
                             ("SSH", "SSH host", ())):
        for h in r.listing(f"/catalog/{plug}"):
            shown = {k: h.get(k) for k in keep if isinstance(h.get(k), str) and SAFE_ENUM.match(h.get(k) or "")}
            why = {"VRA": "read how it authenticates: vIDM user credentials end at the identity cut-over, and an API token "
                          "is the 9.1.1 alternative for shared and scheduled runs",
                   "PowerShell": "re-test a session on the target; a host that authenticates with Kerberos needs krb5.conf there",
                   "SSH": "re-test with FIPS-compatible algorithms on the remote host"}[plug]
            add("R10", "CHECK", f"{kind} {names(kind.replace(' ', '-').lower(), str(h.get('name') or h.get('displayName') or h.get('id')))}",
                (json.dumps(shown, sort_keys=True) + "; " if shown else "") + why,
                patterns=RULE_PATTERNS["R10"] if plug == "SSH" else ())

    # R11: scheduled tasks and policies.
    if tasks or policies:
        add("R11", "CHECK", "scheduler", f"{tasks} scheduled tasks, {policies} policies: confirm each runs as its user after the upgrade",
            patterns=RULE_PATTERNS["R11"])

    # The pattern rules: every script, plus what the platform patterns read.
    if catalog:
        items = [{"kind": "script", "label": s["label"], "lang": s["lang"], "lines": s["text"].splitlines(),
                  "code": code_lines(s["text"], s["lang"])} for s in scripts if s["text"]]
        items += [{"kind": "selector", "label": s["label"], "lang": s["lang"], "lines": [s["selector"]]}
                  for s in scripts if s["selector"] and not s["via_env"]]
        for eid, e in envs.items():
            label, lang = ("environment", e.get("name") or eid), family(e.get("runtime"))
            deps = e.get("dependencies") if isinstance(e.get("dependencies"), dict) else {}
            items.append({"kind": "environment", "label": label, "lang": lang,
                          "lines": [json.dumps({"runtime": e.get("runtime"), "dependencies": deps})]})
            if deps:
                items.append({"kind": "dependencies", "label": label, "lang": lang,
                              "lines": [f"{k}=={v}" if v else str(k) for k, v in sorted(deps.items(), key=lambda kv: str(kv[0]))]})
        for a in acts:
            items.append({"kind": "declarations", "label": ("action", a.get("fqn") or f"{a.get('module')}/{a.get('name')}"),
                          "lang": None, "lines": declarations(a, workflow=False)})
        for w, ct in zip(wfs_l, wf_content):
            if ct:
                items.append({"kind": "declarations", "label": ("workflow", w.get("name") or w["id"]), "lang": None,
                              "lines": declarations(ct, workflow=True)})
        check_patterns(items, catalog, lambda rule, it, hits: findings.append(
            pattern_finding(rule, it, hits, show(it["label"]), names.redact)))

    facts = {
        "orchestrator": about.get("version"), "target": target.get("release"),
        "targetOrchestrator": target.get("orchestrator"), "runtimesHere": here_rt, "runtimesThere": there_rt,
        "counts": {"workflows": len(wfs_l), "workflowsRead": sum(1 for c in wf_content if c),
                   "polyglotScriptableTasks": poly_tasks, "actions": len(acts),
                   "polyglotActions": sum(1 for s in scripts if s["kind"] == "action" and s["lang"] != "javascript"),
                   "environments": len(envs), "plugins": len(plugins), "scheduledTasks": tasks, "policies": policies},
    }
    return facts, findings


TITLES = {
    "R1": "a selector the target does not offer: kept, flagged, and run on the target's own runtime unproven",
    "R2": "a selector this instance already does not offer",
    "R3": "a Python module the target's Python removed",
    "R4": "the Command scripting object",
    "R5": "plug-ins the target does not ship, or deprecates",
    "R6": "environment dependencies to rebuild",
    "R7": "Python that calls getToken",
    "R8": "PowerShell modules by name and by version",
    "R9": "JavaScript that may answer differently on the target engine",
    "R10": "plug-in hosts to re-test",
    "R11": "scheduled tasks and policies",
    "R12": "scripts with characters outside ASCII",
}


def scan_files(paths: list[str], target: dict, sprobe: dict, tprobe: dict, catalog: dict | None = None,
               redact: bool = False) -> list[dict]:
    """The script checks on exported files: .py as Python, .ps1 and .psm1 as PowerShell, .js as JavaScript,
    or as Node.js when it assigns exports.handler, the entry point a Node.js action declares."""
    langs = {".py": "python", ".ps1": "powershell", ".psm1": "powershell", ".js": "javascript"}
    scripts = []
    for p in paths:
        lang = langs.get(os.path.splitext(p)[1].lower())
        if not lang:
            print(f"skipped {p}: not .py, .ps1, .psm1 or .js")
            continue
        with open(p, encoding="utf-8", errors="replace") as f:
            text = f.read()
        if lang == "javascript" and NODE_HANDLER.search(text):
            lang = "node"
        scripts.append({"kind": "file", "label": f"file {p}", "selector": None, "via_env": None,
                        "lang": lang, "text": text})
    findings: list[dict] = []
    check_scripts(scripts, target, sprobe, tprobe,
                  lambda check, sev, obj, detail, patterns=(): findings.append(
                      {"check": check, "severity": sev, "object": obj, "detail": detail, "patterns": list(patterns)}))
    if catalog:
        check_patterns([{"kind": "script", "label": s["label"], "lang": s["lang"], "lines": s["text"].splitlines(),
                         "code": code_lines(s["text"], s["lang"])} for s in scripts], catalog,
                       lambda rule, it, hits: findings.append(pattern_finding(rule, it, hits, it["label"], redact)))
    print(f"files: {len(scripts)} read against {target.get('release')} (Python {target.get('python')}, "
          f"PowerShell {target.get('powershell')})")
    return findings


def report(facts: dict, findings: list[dict], catalog: dict | None = None) -> None:
    c = facts["counts"]
    print(f"orchestrator {facts['orchestrator']} -> target {facts['target']} (orchestrator {facts['targetOrchestrator']})")
    print(f"runtimes here:  {', '.join(facts['runtimesHere'])}")
    print(f"runtimes there: {', '.join(facts['runtimesThere'])}")
    gone = [s for s in facts["runtimesHere"] if s not in facts["runtimesThere"]]
    if gone:
        print("selectors that do not carry: " + ", ".join(f"{s} -> {successor(s, facts['runtimesThere']) or '?'}" for s in gone))
    print(f"read: {c['workflows']} workflows ({c['polyglotScriptableTasks']} polyglot scriptable tasks), {c['actions']} actions "
          f"({c['polyglotActions']} polyglot), {c['environments']} environments, {c['plugins']} plug-ins, "
          f"{c['scheduledTasks']} scheduled tasks, {c['policies']} policies")
    report_findings(findings, catalog)


def report_findings(findings: list[dict], catalog: dict | None = None) -> None:
    """R1 to R12 as they always printed, each finding then naming its patterns; then the pattern findings,
    SILENT, DATA, PATH, LOAD, WARNS, in catalog order within each; then the summary and the patterns line."""
    by = defaultdict(list)
    for f in findings:
        by[f["check"]].append(f)
    for check in sorted((k for k in by if k in TITLES), key=lambda k: int(k[1:])):
        rows = by[check]
        print(f"\n{rows[0]['severity']:<6} {check} {TITLES[check]}: {len(rows)}")
        for f in rows:
            sev = "" if f["severity"] == rows[0]["severity"] else f"[{f['severity']}] "
            print(f"  {sev}{f['object']}\n      {f['detail']}")
            if f.get("patterns"):
                print(f"      pattern: {', '.join(f['patterns'])}")
    for check in sorted((k for k in by if k not in TITLES), key=lambda k: (FAILS.index(by[k][0]["fails"]), by[k][0]["order"])):
        rows = by[check]
        also = f" [also {', '.join(PATTERN_RULES[check])}]" if check in PATTERN_RULES else ""
        also += " [the fix keeps this line]" if rows[0].get("keeps") else ""
        print(f"\n{rows[0]['severity']:<6} {check} {rows[0]['title']}{also}: {len(rows)}")
        for f in rows:
            print(f"  {f['object']}")
            for line in f["lines"]:
                print(f"      {line}")
    tally = Counter(f["severity"] for f in findings)
    print(f"\nsummary: {tally.get('BREAKS', 0)} BREAKS, {tally.get('CHECK', 0)} CHECK")
    if catalog is not None:
        print(patterns_line(tally, catalog))


def patterns_line(tally: Counter, catalog: dict) -> str:
    if catalog.get("error"):
        return f"patterns: not run, {catalog['error']}"
    counts = ", ".join(f"{tally.get(x.upper(), 0)} {x.upper()}" for x in FAILS)
    skipped = f"; not run: {', '.join(catalog['skipped'])}" if catalog.get("skipped") else ""
    return f"patterns: {counts} ({len(catalog['rules'])} rules from the {catalog['total']} patterns in {catalog['file']}){skipped}"


def compare(a_path: str, b_path: str) -> int:
    a, b = load_probe(a_path), load_probe(b_path)
    print(f"{a.get('orchestrator')}  ->  {b.get('orchestrator')}")
    print(f"runtimes: {', '.join(a.get('runtimes') or [])}  ->  {', '.join(b.get('runtimes') or [])}")
    ra, rb = a.get("results") or {}, b.get("results") or {}
    fa, fb = (ra.get("js") or {}).get("features") or {}, (rb.get("js") or {}).get("features") or {}
    print(f"javascript engine: {(ra.get('js') or {}).get('engine')!r}  ->  {(rb.get('js') or {}).get('engine')!r}")
    for k in sorted(set(fa) | set(fb)):
        if fa.get(k) != fb.get(k):
            print(f"  {k:<22} {fa.get(k)!s:<40} -> {fb.get(k)}")
    for key in ("py_current", "powercli"):
        va, vb = ra.get(key) or {}, rb.get(key) or {}
        field = "distributions" if key == "py_current" else "modules"
        la, lb = set(va.get(field) or []), set(vb.get(field) or [])
        ver = "python" if key == "py_current" else "powershell"
        print(f"{key}: {ver} {va.get(ver)} -> {vb.get(ver)}; {len(la)} -> {len(lb)} {field}")
        na = {x.split("==")[0]: x for x in la}
        nb = {x.split("==")[0]: x for x in lb}
        for n in sorted(set(na) - set(nb)):
            print(f"  gone     {na[n]}")
        for n in sorted(set(nb) - set(na)):
            print(f"  new      {nb[n]}")
        for n in sorted(set(na) & set(nb)):
            if na[n] != nb[n]:
                print(f"  changed  {na[n]} -> {nb[n].split('==', 1)[1]}")
    return 0


def main() -> int:
    class P(argparse.ArgumentParser):
        def error(self, message):
            self.print_usage(sys.stderr)
            print(f"upgrade_risk.py: {message}", file=sys.stderr)
            sys.exit(5)

    ap = P(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--target", help="a targets/<release>.json file")
    g.add_argument("--target-host", help="an instance already on the target release, read live")
    g.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"), help="diff two probe.py records and exit")
    ap.add_argument("--source-probe", help="probe.py record from this instance")
    ap.add_argument("--target-probe", help="probe.py record from an instance on the target release")
    ap.add_argument("--files", nargs="+", metavar="FILE",
                    help="check exported .py, .ps1 and .js files against the target instead of reading an instance")
    ap.add_argument("--redact", action="store_true", help="print object kinds and numbers instead of names")
    ap.add_argument("--record", help="write the facts and per-check counts (no names) as JSON")
    a = ap.parse_args()
    if a.compare:
        return compare(*a.compare)

    target = load_target(a)
    catalog = load_catalog()
    if a.files:
        findings = scan_files(a.files, target, load_probe(a.source_probe), load_probe(a.target_probe), catalog, a.redact)
        report_findings(findings, catalog)
        return 1 if findings else 0
    r = Reader(os.environ.get("VRO_HOST", ""), os.environ.get("VRO_TOKEN", ""))
    facts, findings = scan(r, target, load_probe(a.source_probe), load_probe(a.target_probe), Names(a.redact), catalog)
    report(facts, findings, catalog)
    if a.record:
        rules = sorted({f["check"] for f in findings if f["check"] in TITLES}, key=lambda k: int(k[1:]))
        out = dict(facts, findings={k: dict(Counter(f["severity"] for f in findings if f["check"] == k)) for k in rules},
                   patterns={k: n for k, n in sorted(Counter(f["check"] for f in findings if f["check"] not in TITLES).items())})
        with open(a.record, "w") as f:
            json.dump(out, f, indent=1, sort_keys=True)
            f.write("\n")
        print(f"record written: {a.record}")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
