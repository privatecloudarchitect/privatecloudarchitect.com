#!/usr/bin/env python3
"""Run the upgrade-pattern checks on the upstream runtimes (lane f8, 2026-12-13). Standard library only.

Reads the checks from patterns.json beside this file, each pattern's `check`: {"lang", "before", "after", "needs"}.
Each python check runs in
python 3.10 and 3.14, each node check in Node.js 20 and 24, each powershell check in PowerShell 7.4 and 7.6, the first
of each pair standing for the 8.18 runtime and the second for the 9.1.2 runtime. javascript checks are not run here:
the Orchestrator's Rhino embedding cannot be reproduced, so they run only inside the Orchestrator (lane f8's probe).

How a check runs. Every image tag is read from its registry before it is pulled; a tag that does not exist is never
relied on, and a substitute is used only where TARGETS names one, recorded as such. Each image runs one container with
no network (--network none), a read-only root file system and a tmpfs /tmp, so a snippet can neither reach the network
nor write outside a temporary directory. Inside it, a runner in the image's own language runs every snippet in a fresh
process, records "ok: <value>" or "FAIL: <ErrorType>: <message>" with the snippet's own seconds, and kills a snippet
that outlives its allowance. The runtime version is read inside the container, never taken from the tag.

The language conventions (as the probe uses them): python sets `result` under exec() in a fresh dict; node is a
function body run as new Function('require', body)(require); powershell is a scriptblock body whose last output is the
result, under $ErrorActionPreference = 'Stop'.

needs: empty runs as is. "pip[ <minor>]: <name>==<version> ..." segments, separated by ";", name pure-Python wheels
that this harness downloads from PyPI on the host (sha256 checked against PyPI's record) and puts on that check's
PYTHONPATH only, for every image or for the named minor version; no dependency resolution. Any other needs (a PowerCLI
module, for one) is recorded as skipped, never faked.

Writes records/upstream-<UTC stamp>.json beside this file, naming the catalog by file name and its checks by a
sha256 over their canonical JSON. Exit 0 when every target ran, 1 otherwise.

Usage: python3 upstream.py [--colima] [--only ID ...] [--checks PATH]
  --colima   start colima if it is not running, and stop it at the end if this run started it.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SNIPPET_BUDGET_S = 5.0  # the contract's limit for one snippet, measured inside the snippet's own process
KILL_AFTER_S = {"python": 20, "node": 20, "powershell": 40}  # process start included; past this the snippet is killed
CONTAINER_TIMEOUT_S = 1800

# (language, role, runtime label, candidates). Candidates are read in order and the first whose tag exists is used.
# A candidate outside the requested repository carries the reason it stands in.
POWERSHELL_SUBSTITUTE = (
    "mcr.microsoft.com/powershell publishes no 7.6 release tag (its 7.6 tags are preview-7.6-*); the .NET 10 SDK "
    "image is Microsoft's own image that carries PowerShell, and the version it runs is read inside it"
)
TARGETS: list[tuple[str, str, str, list[tuple[str, str | None]]]] = [
    ("python", "8.18", "3.10", [("python:3.10-slim", None)]),
    ("python", "9.1.2", "3.14", [("python:3.14-slim", None)]),
    ("node", "8.18", "20", [("node:20-slim", None)]),
    ("node", "9.1.2", "24", [("node:24-slim", None)]),
    (
        "powershell",
        "8.18",
        "7.4",
        [
            ("mcr.microsoft.com/powershell:7.4", None),
            ("mcr.microsoft.com/powershell:lts-7.4-debian-12", None),
            ("mcr.microsoft.com/powershell:7.4-debian-12", None),
        ],
    ),
    (
        "powershell",
        "9.1.2",
        "7.6",
        [
            ("mcr.microsoft.com/powershell:7.6", None),
            ("mcr.microsoft.com/powershell:lts-7.6-debian-12", None),
            ("mcr.microsoft.com/powershell:7.6-debian-12", None),
            ("mcr.microsoft.com/powershell:7.6-ubuntu-24.04", None),
            ("mcr.microsoft.com/dotnet/sdk:10.0", POWERSHELL_SUBSTITUTE),
        ],
    ),
]
EXT = {"python": "py", "node": "js", "powershell": "ps1"}
VERSION_PREFIX = {"python": "{}.", "node": "v{}.", "powershell": "{}."}

# ---------------------------------------------------------------------------------------------------- the runners
PY_RUNNER = r'''
import json, os, platform, signal, ssl, subprocess, sys, time
import importlib.util

CHILD = """
import json, sys, time
src_path, out_path = sys.argv[1], sys.argv[2]
with open(src_path, encoding="utf-8") as fh:
    src = fh.read()
t0 = time.monotonic()
ns = {}
try:
    exec(compile(src, "<check>", "exec"), ns)
    outcome = ("ok: " + str(ns["result"])) if "result" in ns else "FAIL: NoResult: the snippet set no result"
except BaseException as exc:
    outcome = "FAIL: " + type(exc).__name__ + ": " + str(exc)
seconds = round(time.monotonic() - t0, 3)
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump({"outcome": outcome, "seconds": seconds}, fh)
"""


def main():
    plan_path = sys.argv[1]
    base = os.path.dirname(plan_path)
    with open(plan_path, encoding="utf-8") as fh:
        plan = json.load(fh)
    results = []
    for n, item in enumerate(plan["items"]):
        out = f"/tmp/result-{n}.json"
        env = dict(os.environ)
        if item.get("deps"):
            env["PYTHONPATH"] = os.path.join(base, item["deps"])
        p = subprocess.Popen([sys.executable, "-c", CHILD, os.path.join(base, item["src"]), out], cwd="/tmp", env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        timed_out = False
        try:
            so, se = p.communicate(timeout=plan["kill_after"])
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(p.pid, signal.SIGKILL)
            so, se = p.communicate()
        rec = {"id": item["id"], "side": item["side"], "exit": p.returncode, "timed_out": timed_out,
               "stdout": so.decode("utf-8", "replace")[-600:], "stderr": se.decode("utf-8", "replace")[-1500:]}
        try:
            with open(out, encoding="utf-8") as fh:
                rec.update(json.load(fh))
        except OSError:
            rec["outcome"] = "FAIL: NoOutcome: the snippet's process ended without recording one"
        results.append(rec)
    runtime = {"version": platform.python_version(), "implementation": platform.python_implementation(),
               "openssl": ssl.OPENSSL_VERSION, "libc": " ".join(platform.libc_ver()),
               "setuptools_importable": importlib.util.find_spec("setuptools") is not None,
               "executable": sys.executable}
    print(json.dumps({"runtime": runtime, "results": results}))


if __name__ == "__main__":
    main()
'''

NODE_RUNNER = r"""
const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');
const CHILD = `
const fs = require('fs');
const [src, out] = process.argv.slice(1);
const body = fs.readFileSync(src, 'utf8');
const t0 = process.hrtime.bigint();
let outcome;
try {
  outcome = 'ok: ' + String(new Function('require', body)(require));
} catch (e) {
  outcome = 'FAIL: ' + ((e instanceof Error || (e && e.name))
    ? e.name + (e.code ? ' [' + e.code + ']' : '') + ': ' + e.message
    : typeof e + ': ' + String(e));
}
const seconds = Math.round(Number(process.hrtime.bigint() - t0) / 1e6) / 1000;
fs.writeFileSync(out, JSON.stringify({ outcome, seconds }));
setTimeout(() => process.exit(0), 200).unref();
`;
function runOne(base, item, n, killAfter) {
  return new Promise((resolve) => {
    const out = '/tmp/result-' + n + '.json';
    const child = spawn(process.execPath, ['-e', CHILD, path.join(base, item.src), out],
      { cwd: '/tmp', detached: true, stdio: ['ignore', 'pipe', 'pipe'] });
    let stdout = '', stderr = '', timedOut = false;
    child.stdout.on('data', (d) => { stdout += d; });
    child.stderr.on('data', (d) => { stderr += d; });
    const timer = setTimeout(() => { timedOut = true; try { process.kill(-child.pid, 'SIGKILL'); } catch (e) {} }, killAfter * 1000);
    child.on('close', (code, signal) => {
      clearTimeout(timer);
      const rec = { id: item.id, side: item.side, exit: code === null ? signal : code, timed_out: timedOut,
        stdout: stdout.slice(-600), stderr: stderr.slice(-1500) };
      try { Object.assign(rec, JSON.parse(fs.readFileSync(out, 'utf8'))); }
      catch (e) { rec.outcome = "FAIL: NoOutcome: the snippet's process ended without recording one"; }
      resolve(rec);
    });
  });
}
(async () => {
  const planPath = process.argv[2];
  const base = path.dirname(planPath);
  const plan = JSON.parse(fs.readFileSync(planPath, 'utf8'));
  const results = [];
  for (let n = 0; n < plan.items.length; n++) results.push(await runOne(base, plan.items[n], n, plan.kill_after));
  const runtime = { version: process.version, openssl: process.versions.openssl, modules: process.versions.modules,
    v8: process.versions.v8, executable: process.execPath };
  process.stdout.write(JSON.stringify({ runtime, results }) + '\n');
})();
"""

PS_RUNNER = r"""
param([string]$PlanPath)
$ErrorActionPreference = 'Stop'
$plan = Get-Content -Raw -LiteralPath $PlanPath | ConvertFrom-Json
$base = Split-Path -Parent $PlanPath
$pwsh = [Environment]::ProcessPath
$child = Join-Path $base 'child.ps1'
$results = [System.Collections.Generic.List[object]]::new()
$n = 0
foreach ($item in $plan.items) {
    $out = "/tmp/result-$n.json"
    $n++
    $psi = [System.Diagnostics.ProcessStartInfo]::new($pwsh)
    foreach ($a in @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', $child, (Join-Path $base $item.src), $out)) {
        $psi.ArgumentList.Add($a)
    }
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false
    $psi.WorkingDirectory = '/tmp'
    $p = [System.Diagnostics.Process]::Start($psi)
    $so = $p.StandardOutput.ReadToEndAsync()
    $se = $p.StandardError.ReadToEndAsync()
    $timedOut = -not $p.WaitForExit([int]($plan.kill_after * 1000))
    if ($timedOut) { $p.Kill($true); $p.WaitForExit() }
    $stdout = $so.GetAwaiter().GetResult()
    $stderr = $se.GetAwaiter().GetResult()
    $rec = [ordered]@{
        id = $item.id; side = $item.side; exit = $p.ExitCode; timed_out = $timedOut
        stdout = $(if ($stdout.Length -gt 600) { $stdout.Substring($stdout.Length - 600) } else { $stdout })
        stderr = $(if ($stderr.Length -gt 1500) { $stderr.Substring($stderr.Length - 1500) } else { $stderr })
    }
    if (Test-Path -LiteralPath $out) {
        $r = Get-Content -Raw -LiteralPath $out | ConvertFrom-Json
        $rec.outcome = $r.outcome
        $rec.seconds = $r.seconds
    } else {
        $rec.outcome = "FAIL: NoOutcome: the snippet's process ended without recording one"
    }
    $results.Add($rec)
}
$mods = @(Get-Module -ListAvailable -Name ThreadJob, Microsoft.PowerShell.ThreadJob | ForEach-Object { '{0} {1}' -f $_.Name, $_.Version })
$runtime = [ordered]@{
    version = $PSVersionTable.PSVersion.ToString()
    edition = $PSVersionTable.PSEdition
    framework = [System.Runtime.InteropServices.RuntimeInformation]::FrameworkDescription
    os = [System.Runtime.InteropServices.RuntimeInformation]::OSDescription
    executable = $pwsh
    threadjob_modules = $mods
}
[ordered]@{ runtime = $runtime; results = $results } | ConvertTo-Json -Depth 6 -Compress
"""

PS_CHILD = r"""
param([string]$Src, [string]$Out)
$ErrorActionPreference = 'Stop'
$body = [System.IO.File]::ReadAllText($Src)
$sw = [System.Diagnostics.Stopwatch]::StartNew()
try {
    $output = @(& ([scriptblock]::Create($body)))
    $value = if ($output.Count -gt 0) { $output[$output.Count - 1] } else { $null }
    $outcome = 'ok: ' + [string]$value
} catch {
    $ex = $_.Exception
    $outcome = 'FAIL: ' + $ex.GetType().Name + ': ' + $ex.Message
}
$sw.Stop()
$json = [ordered]@{ outcome = $outcome; seconds = [math]::Round($sw.Elapsed.TotalSeconds, 3) } | ConvertTo-Json -Compress
[System.IO.File]::WriteAllText($Out, $json)
"""

LAUNCH = {
    "python": "exec python3 /tmp/work/runner.py /tmp/work/plan.json",
    "node": "exec node /tmp/work/runner.js /tmp/work/plan.json",
    "powershell": (
        'P=$(command -v pwsh || command -v pwsh-lts || command -v pwsh-preview); '
        'exec "$P" -NoLogo -NoProfile -NonInteractive -File /tmp/work/runner.ps1 /tmp/work/plan.json'
    ),
}
VERSION_CMD = {
    "python": ["python3", "-c", "import platform; print(platform.python_version())"],
    "node": ["node", "-p", "process.version"],
    "powershell": [
        "sh",
        "-c",
        'P=$(command -v pwsh || command -v pwsh-lts || command -v pwsh-preview); '
        'exec "$P" -NoLogo -NoProfile -NonInteractive -Command \'$PSVersionTable.PSVersion.ToString()\'',
    ],
}
CONTAINER_ENV = {
    "HOME": "/tmp",
    "POWERSHELL_TELEMETRY_OPTOUT": "1",
    "POWERSHELL_UPDATECHECK": "Off",
    "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
    "DOTNET_NOLOGO": "1",
    "NO_COLOR": "1",
}


def say(msg: str) -> None:
    print(f"[upstream {datetime.now(timezone.utc).strftime('%H:%M:%SZ')}] {msg}", flush=True)


def run(cmd: list[str], timeout: float, data: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, input=b"" if data is None else data, capture_output=True, timeout=timeout)


# ---------------------------------------------------------------------------------------------- registry reads
ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


def split_ref(ref: str) -> tuple[str, str, str]:
    name, _, tag = ref.rpartition(":") if ":" in ref.split("/")[-1] else (ref, "", "latest")
    first = name.split("/")[0]
    if "." in first or ":" in first:
        return first, name.split("/", 1)[1], tag
    return "registry-1.docker.io", name if "/" in name else "library/" + name, tag


def registry_read(ref: str) -> dict:
    """Whether the tag exists, read from its registry (HEAD on the manifest, a bearer token where the registry asks)."""
    host, repo, tag = split_ref(ref)
    url = f"https://{host}/v2/{repo}/manifests/{tag}"
    headers = {"Accept": ACCEPT}
    for _ in range(2):
        req = urllib.request.Request(url, method="HEAD", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return {"exists": True, "digest": resp.headers.get("Docker-Content-Digest"), "status": resp.status}
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {"exists": False, "status": 404}
            challenge = e.headers.get("WWW-Authenticate", "") if e.code == 401 else ""
            if challenge.lower().startswith("bearer") and "Authorization" not in headers:
                params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
                q = urllib.parse.urlencode({k: v for k, v in params.items() if k in ("service", "scope")})
                q = q or urllib.parse.urlencode({"scope": f"repository:{repo}:pull"})
                with urllib.request.urlopen(f"{params['realm']}?{q}", timeout=30) as tr:
                    tok = json.load(tr)
                headers["Authorization"] = "Bearer " + (tok.get("token") or tok.get("access_token", ""))
                continue
            return {"exists": None, "status": e.code, "error": str(e)}
        except (urllib.error.URLError, OSError) as e:
            return {"exists": None, "error": str(e)}
    return {"exists": None, "error": "the registry refused the token"}


# ---------------------------------------------------------------------------------------------- pip wheels
NEEDS_PIP = re.compile(r"^pip(?: (\d+\.\d+))?:\s*(.+)$")


def pip_plan(needs: str, minor: str) -> tuple[list[str] | None, str]:
    """(requirements for this python minor, why not). None means the needs are not pip wheels this harness installs."""
    if not needs.strip():
        return [], ""
    reqs: list[str] = []
    for seg in [s.strip() for s in needs.split(";") if s.strip()]:
        m = NEEDS_PIP.match(seg)
        if not m:
            return None, needs
        if m.group(1) is None or m.group(1) == minor:
            reqs.extend(m.group(2).split())
    return reqs, ""


def fetch_wheel(req: str, cache: dict) -> tuple[str, bytes]:
    if req in cache:
        return cache[req]
    m = re.fullmatch(r"([A-Za-z0-9._-]+)==([A-Za-z0-9._+-]+)", req)
    if not m:
        raise ValueError(f"{req}: only name==version is supported")
    with urllib.request.urlopen(f"https://pypi.org/pypi/{m.group(1)}/{m.group(2)}/json", timeout=60) as r:
        meta = json.load(r)
    wheels = [u for u in meta["urls"] if u["filename"].endswith(("-py3-none-any.whl", "-py2.py3-none-any.whl"))]
    if not wheels:
        raise ValueError(f"{req}: no pure-Python wheel on PyPI")
    w = wheels[0]
    with urllib.request.urlopen(w["url"], timeout=120) as r:
        blob = r.read()
    if hashlib.sha256(blob).hexdigest() != w["digests"]["sha256"]:
        raise ValueError(f"{req}: sha256 does not match PyPI's record")
    cache[req] = (w["filename"], blob)
    return cache[req]


# ---------------------------------------------------------------------------------------------- one target
def payload(lang: str, items: list[dict], wheels: dict[str, list[tuple[str, bytes]]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:

        def put(name: str, data: bytes) -> None:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))

        runner = {"python": PY_RUNNER, "node": NODE_RUNNER, "powershell": PS_RUNNER}[lang]
        put(f"runner.{EXT[lang]}", runner.encode())
        if lang == "powershell":
            put("child.ps1", PS_CHILD.encode())
        plan = {"kill_after": KILL_AFTER_S[lang], "items": []}
        for it in items:
            src = f"snippets/{it['id']}.{it['side']}.{EXT[lang]}"
            put(src, it["code"].encode("utf-8"))
            entry = {"id": it["id"], "side": it["side"], "src": src}
            if wheels.get(it["id"]):
                entry["deps"] = f"deps/{it['id']}"
                for fname, blob in wheels[it["id"]]:
                    with zipfile.ZipFile(io.BytesIO(blob)) as z:
                        for zi in z.infolist():
                            if not zi.is_dir():
                                put(f"deps/{it['id']}/{zi.filename}", z.read(zi))
            plan["items"].append(entry)
        put("plan.json", json.dumps(plan).encode())
    return buf.getvalue()


def docker_run(image: str, cmd: list[str], data: bytes | None, timeout: float) -> subprocess.CompletedProcess:
    env = [a for k, v in CONTAINER_ENV.items() for a in ("-e", f"{k}={v}")]
    base = ["docker", "run", "--rm", "-i", "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,exec,size=512m",
            "--memory", "1500m", "--pids-limit", "512", "-w", "/tmp", *env, image]
    return run(base + cmd, timeout=timeout, data=data)


def resolve(lang: str, role: str, label: str, candidates: list[tuple[str, str | None]]) -> dict:
    t = {"language": lang, "role": role, "runtime": label, "candidates": [], "image": None, "substitute": None}
    for ref, why in candidates:
        rd = registry_read(ref)
        t["candidates"].append({"ref": ref, **rd, **({"substitute_for": why} if why else {})})
        if rd.get("exists"):
            t["image"], t["substitute"], t["registry_digest"] = ref, why, rd.get("digest")
            break
    return t


def prepare(t: dict) -> None:
    """Pull the image and read the runtime version inside it; refuse an image whose version is not the label's."""
    ref = t["image"]
    say(f"pull {ref}")
    p = run(["docker", "pull", ref], timeout=1800)
    if p.returncode != 0:
        t["status"] = "pull failed: " + p.stderr.decode("utf-8", "replace").strip()[-300:]
        return
    ins = run(["docker", "image", "inspect", ref], timeout=60)
    info = json.loads(ins.stdout)[0]
    t.update(image_id=info.get("Id"), repo_digests=info.get("RepoDigests"), created=info.get("Created"),
             architecture=info.get("Architecture"))
    v = docker_run(ref, VERSION_CMD[t["language"]], None, timeout=180)
    version = v.stdout.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
    t["version_read"] = version[0]
    if not version[0].startswith(VERSION_PREFIX[t["language"]].format(t["runtime"])):
        t["status"] = f"refused: runs {version[0]!r}, not {t['runtime']} ({v.stderr.decode('utf-8', 'replace')[-200:]})"
        return
    t["status"] = "ready"


def run_target(t: dict, checks: dict, wheel_cache: dict) -> dict[tuple[str, str], dict]:
    lang = t["language"]
    items, wheels, skipped = [], {}, {}
    for cid, c in checks.items():
        if c["lang"] != lang:
            continue
        needs = c.get("needs", "").strip()
        if lang == "python":
            reqs, why = pip_plan(needs, t["runtime"])
        else:
            reqs, why = ([], "") if not needs else (None, needs)
        if reqs is None:
            skipped[cid] = "skipped: needs " + why
            continue
        if reqs:
            try:
                wheels[cid] = [fetch_wheel(r, wheel_cache) for r in reqs]
            except (ValueError, OSError) as e:
                skipped[cid] = f"skipped: could not fetch {reqs}: {e}"
                continue
            t.setdefault("installed", {})[cid] = [fn for fn, _ in wheels[cid]]
        for side in ("before", "after"):
            items.append({"id": cid, "side": side, "code": c[side]})
    out: dict[tuple[str, str], dict] = {}
    for cid, why in skipped.items():
        for side in ("before", "after"):
            out[(cid, side)] = {"outcome": why, "skipped": True}
    if not items:
        return out
    say(f"run {len(items)} snippets on {t['image']} ({t['version_read']})")
    p = docker_run(t["image"], ["sh", "-c", "mkdir -p /tmp/work && tar -xf - -C /tmp/work && " + LAUNCH[lang]],
                   payload(lang, items, wheels), timeout=CONTAINER_TIMEOUT_S)
    lines = [ln for ln in p.stdout.decode("utf-8", "replace").splitlines() if ln.startswith("{")]
    if p.returncode != 0 or not lines:
        t["status"] = f"runner failed (exit {p.returncode}): " + p.stderr.decode("utf-8", "replace")[-800:]
        return out
    doc = json.loads(lines[-1])
    t["runtime_read"] = doc["runtime"]
    t["status"] = "ran"
    for r in doc["results"]:
        rec = {k: r.get(k) for k in ("outcome", "seconds", "exit", "timed_out", "stderr")}
        rec["outcome"] = (rec["outcome"] or "").strip()
        rec["stderr"] = (rec["stderr"] or "").strip() or None
        if rec.get("seconds") is not None and rec["seconds"] > SNIPPET_BUDGET_S:
            rec["over_budget"] = True
        out[(r["id"], r["side"])] = rec
    return out


# ---------------------------------------------------------------------------------------------- verdicts
def verdict(runs: dict, old: str | None, new: str | None) -> dict:
    """The catalog's claim for every check: before ok on the 8.18 runtime and FAIL on the 9.1.2 runtime; after ok on
    both. Lists each way the measured outcomes differ from it."""
    if not old or not new or old not in runs or new not in runs:
        return {"as_claimed": None, "why": "both runtimes did not run"}
    o, n = runs[old], runs[new]
    if any(x.get(s, {}).get("skipped") for x in (o, n) for s in ("before", "after")):
        return {"as_claimed": None, "why": o["before"]["outcome"]}
    ok = lambda r: r.get("outcome", "").startswith("ok:")  # noqa: E731
    dev = []
    if not ok(o["before"]):
        dev.append(f"before FAILS on the 8.18 runtime ({old})")
    if ok(n["before"]):
        dev.append(f"before is ok on the 9.1.2 runtime ({new})")
    for img, r in ((old, o), (new, n)):
        if not ok(r["after"]):
            dev.append(f"after FAILS on {img}")
        for side in ("before", "after"):
            if r[side].get("over_budget"):
                dev.append(f"{side} ran {r[side]['seconds']} s on {img}, over the {SNIPPET_BUDGET_S:g} s budget")
    return {"as_claimed": not dev, "deviations": dev}


def colima_running() -> bool:
    return run(["colima", "status"], timeout=60).returncode == 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--checks", default=str(HERE / "patterns.json"),
                    help="the catalog (patterns.json), or a {id: check} file")
    ap.add_argument("--only", nargs="*", help="check ids to run (default: all)")
    ap.add_argument("--colima", action="store_true", help="start colima if needed, stop it at the end if started here")
    a = ap.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # a stop runs the finally below

    loaded = json.loads(Path(a.checks).read_text(encoding="utf-8"))
    checks = ({p["id"]: p["check"] for p in loaded["patterns"] if p.get("check")} if "patterns" in loaded else loaded)
    raw = json.dumps(checks, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    if a.only:
        checks = {k: v for k, v in checks.items() if k in set(a.only)}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    started_colima = False
    doc: dict = {
        "harness": "upstream.py",
        "stamp": stamp,
        "checks": Path(a.checks).name,
        "checks_sha256": hashlib.sha256(raw).hexdigest(),
        "snippet_budget_seconds": SNIPPET_BUDGET_S,
        "claim": "before ok on the 8.18 runtime and FAIL on the 9.1.2 runtime; after ok on both",
        "container": "docker run --network none --read-only --tmpfs /tmp (no network, writes only under /tmp)",
        "targets": [],
        "results": {},
    }
    try:
        if a.colima and not colima_running():
            say("colima start")
            p = run(["colima", "start"], timeout=900)
            if p.returncode != 0:
                raise SystemExit("colima start failed: " + p.stderr.decode("utf-8", "replace")[-500:])
            started_colima = True
        targets = [resolve(*t) for t in TARGETS]
        for t in targets:
            if t["image"] is None:
                t["status"] = "no candidate tag exists"
                continue
            prepare(t)
        wheel_cache: dict = {}
        by_image: dict[str, dict] = {}
        for t in targets:
            if t.get("status") == "ready":
                by_image[t["image"]] = run_target(t, checks, wheel_cache)
        doc["targets"] = targets
        roles = {(t["language"], t["role"]): t["image"] for t in targets if t.get("status") == "ran"}
        for cid, c in checks.items():
            entry: dict = {"lang": c["lang"], "needs": c.get("needs", "")}
            if c["lang"] == "javascript":
                entry["not_run"] = "javascript runs only inside the Orchestrator (lane f8's probe)"
                doc["results"][cid] = entry
                continue
            runs = {}
            for t in targets:
                if t["language"] == c["lang"] and t["image"] in by_image:
                    r = by_image[t["image"]]
                    if (cid, "before") in r:
                        runs[t["image"]] = {"role": t["role"], "version": (t.get("runtime_read") or {}).get(
                            "version", t.get("version_read")), "before": r[(cid, "before")], "after": r[(cid, "after")]}
            entry["runs"] = runs
            entry["verdict"] = verdict(runs, roles.get((c["lang"], "8.18")), roles.get((c["lang"], "9.1.2")))
            doc["results"][cid] = entry
    finally:
        if started_colima:
            say("colima stop")
            run(["colima", "stop"], timeout=600)
        out = (HERE / "records" if (HERE / "records").is_dir() else HERE) / f"upstream-{stamp}.json"
        out.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        say(f"wrote {out}")
    for t in doc["targets"]:
        say(f"{t['language']} {t['role']}: {t.get('image')} {t.get('version_read', '')} {t.get('status')}"
            + (" (substitute)" if t.get("substitute") else ""))
    for cid, e in doc["results"].items():
        v = e.get("verdict") or {}
        mark = "not run" if "not_run" in e else ("as claimed" if v.get("as_claimed") else
                                                  "skipped" if v.get("as_claimed") is None else "DIFFERS")
        say(f"{cid}: {mark}" + ("; " + "; ".join(v.get("deviations", [])) if v.get("deviations") else ""))
    return 0 if all(t.get("status") == "ran" for t in doc["targets"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
