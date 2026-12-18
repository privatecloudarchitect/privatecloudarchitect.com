#!/usr/bin/env python3
"""Push your applications of record into VCF Operations as the application fleet's objects, the ones the dashboards
read.

VCF Operations models parts (machines, namespaces, deployments), not applications. This makes one object per
application you declare in applications.yaml, of adapter kind PCA_APPLICATION_FLEET and resource kind
PCA_APPLICATION, named as you name the application, and keeps it true each run:

  - its properties, from your file: project, bundle, environment, the blueprint version it runs and the one its bundle
    qualifies, its jobs' identities by name (never a credential), its image locks' state;
  - its children, made exactly its machines: each machine you name is found in VCF Operations by its exact name and
    related as a child, so the super metrics can sum their cost;
  - its stats: the machine count (every machine you name and VCF Operations holds, whatever its power state), whether
    it runs a blueprint its bundle has moved past (1 or 0), how many of its jobs share an identity with another job,
    and its image locks' counts and age.

A plan (the default) reads and writes nothing but the reads. --execute writes, then reads every object back over
minutes, since a push settles asynchronously, and fails on any disagreement. An object is created once and found by
name on every run, never deleted and recreated: a deleted object of a push kind has been seen to stand again under
its name with a new id, about every 6 minutes for several cycles, and the cause is not known. So --remove deletes an
application's object, stops monitoring where an adapter instance holds it (a harmless step; it is not shown to
matter), and reads it gone only after 15 consecutive empty minutes of listing, the watch bounded at an hour.

Environment: as opslib.py (OPS_HOST, OPS_API_TOKEN_FILE, OPS_TLS_VERIFY, OPS_BROKER_HOST, OPS_REALM). The identity
needs to use the API, create resources of a push adapter kind, push their properties and stats, and manage resource
relationships. Requires PyYAML.

Usage: fleet_feed.py --applications applications.yaml [--execute] [--settle SECONDS] [--remove NAME]
Exit: 0 planned, or written and read back; 3 refused, or a read-back disagreed.
"""

import argparse
import json
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ADAPTER_KIND = "PCA_APPLICATION_FLEET"
RESOURCE_KIND = "PCA_APPLICATION"
# The keys this writes, by kind. They are the same record as the reference implementation's (a test there holds the
# two equal, key and kind), so the views and dashboards read what this writes.
PROPERTY_KEYS = (
    "application|project", "application|bundle", "application|environment", "application|blueprintDeclared",
    "application|blueprintCurrent", "application|deploymentName", "application|instanceFile",
    "identity|deployer", "identity|health", "identity|watch", "identity|shared",
    "deployment|standing", "deployment|record", "deployment|id",
    "images|origin", "images|qualifiedOn", "images|lockState", "images|lockRead",
)
STAT_KEYS = (
    "application|machines", "application|versionBehind", "identity|sharedJobs",
    "images|entries", "images|compared", "images|toRequalify", "images|daysSinceQualified",
)
LOCK_STATES = ("HELD", "RE-QUALIFY", "NOT CHECKED")
# The group the dashboards bind by name: every object of the kind whose record property names your applications file,
# so an object of the kind made for a test, which carries no record, never joins the dashboards.
GROUP = "PCA - Application Fleet - fleet (Applications)"
MEMBERSHIP_PROPERTY = "application|instanceFile"
EMPTY_MINUTES, WATCH_MAX_S = 15, 3600
REFUSED = 3


def load(path):
    """Your applications, each checked: a name, its machines, its record's fields. A field you leave out is said, as
    'none declared', never invented."""
    import yaml

    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    apps = doc.get("applications") or []
    names = [a.get("name") for a in apps]
    problems = [f"an application has no name: {a}" for a in apps if not a.get("name")]
    problems += [f"{n!r} is declared twice" for n in sorted({n for n in names if n and names.count(n) > 1})]
    for a in apps:
        lock = (a.get("images") or {}).get("lock_state")
        if lock is not None and lock not in LOCK_STATES:
            problems.append(f"{a.get('name')!r}: images.lock_state {lock!r} is not one of {LOCK_STATES}")
    return apps, problems


def _days_since(on, today):
    try:
        return float((today - date.fromisoformat(str(on))).days)
    except ValueError:
        return None


def facts(app, apps, source, today):
    """One application's properties and stats, by the keys above, from its record and every other record (a job
    shares an identity when another job, of this application or another, names the same one)."""
    jobs = app.get("jobs") or {}
    uses = {}
    for other in apps:
        for ident in (other.get("jobs") or {}).values():
            uses[ident] = uses.get(ident, 0) + 1
    shared = sorted({i for i in jobs.values() if uses.get(i, 0) > 1})
    images = app.get("images") or {}
    declared, current = app.get("blueprint_declared"), app.get("blueprint_current")
    say = lambda v: str(v) if v not in (None, "") else "none declared"  # noqa: E731
    props = {
        "application|project": say(app.get("project")),
        "application|bundle": say(app.get("bundle")),
        "application|environment": say(app.get("environment")),
        "application|blueprintDeclared": say(declared),
        "application|blueprintCurrent": say(current),
        "application|deploymentName": say(app.get("deployment_name")),
        "application|instanceFile": f"{source}#{app['name']}",
        "identity|deployer": say(jobs.get("deploy")),
        "identity|health": say(jobs.get("health")),
        "identity|watch": say(jobs.get("watch")),
        "identity|shared": ", ".join(shared) or "none",
        "deployment|standing": "yes" if app.get("standing", True) else "no",
        "deployment|record": say(app.get("deployment_record")),
        "deployment|id": say(app.get("deployment_id")),
        "images|origin": say(images.get("origin")),
        "images|qualifiedOn": say(images.get("qualified_on")),
        "images|lockState": say(images.get("lock_state")),
        "images|lockRead": say(images.get("read")),
    }
    stats = {"identity|sharedJobs": float(sum(1 for i in jobs.values() if uses.get(i, 0) > 1))}
    if declared and current:
        stats["application|versionBehind"] = 0.0 if str(declared) == str(current) else 1.0
    for key, field in (("images|entries", "entries"), ("images|compared", "compared"),
                       ("images|toRequalify", "to_requalify")):
        if images.get(field) is not None:
            stats[key] = float(images[field])
    if images.get("qualified_on"):
        aged = _days_since(images["qualified_on"], today)
        if aged is not None:
            stats["images|daysSinceQualified"] = aged
    return props, stats


def _list(tok, adapter_kind, resource_kind, name):
    import opslib

    status, body = opslib.ops("GET", "/api/resources", tok, params={
        "adapterKind": adapter_kind, "resourceKind": resource_kind, "name": name, "pageSize": 1000})
    if status != 200:
        raise RuntimeError(f"listing {resource_kind} {name!r} answered {status}")
    # the API's name filter matches substrings, so the exact name is compared here
    return [r for r in (body or {}).get("resourceList") or [] if (r.get("resourceKey") or {}).get("name") == name]


def _related(tok, object_id):
    import opslib

    status, body = opslib.ops("GET", f"/api/resources/{object_id}/relationships", tok,
                              params={"relationshipType": "CHILD", "pageSize": 1000})
    return [r["identifier"] for r in (body or {}).get("resourceList") or []] if status == 200 else []


def plan(tok, apps, source, today=None):
    """What each object, its properties, stats and children should be, against what stands. Reads only."""
    today = today or datetime.now(timezone.utc).date()
    out = []
    for app in apps:
        entry = {"name": app["name"], "notes": []}
        objects = _list(tok, ADAPTER_KIND, RESOURCE_KIND, app["name"])
        if len(objects) > 1:
            entry["refusal"] = f"{len(objects)} objects named {app['name']!r}"
        entry["id"] = objects[0]["identifier"] if len(objects) == 1 else None
        children = []
        for machine in app.get("machines") or []:
            hits = _list(tok, "VMWARE", "VirtualMachine", machine)
            if len(hits) == 1:
                children.append(hits[0]["identifier"])
            else:
                entry["notes"].append(f"machine {machine!r}: {len(hits)} objects of that exact name, not related")
        entry["children"] = children
        entry["properties"], entry["stats"] = facts(app, apps, source, today)
        entry["stats"]["application|machines"] = float(len(children))
        out.append(entry)
    return out


def apply(tok, entries):
    """Create each absent object once, push its properties, set its children to exactly its machines, push its
    stats. A write that fails is recorded on its application and the run goes on to the next."""
    import opslib

    for e in entries:
        if e.get("refusal"):
            continue
        ms = int(time.time() * 1000)
        try:
            if e["id"] is None:
                body = {"resourceKey": {"name": e["name"], "adapterKindKey": ADAPTER_KIND,
                                        "resourceKindKey": RESOURCE_KIND}}
                status, made = opslib.ops("POST", f"/api/resources/adapterkinds/{ADAPTER_KIND}", tok, body=body)
                if status not in (200, 201) or not (made or {}).get("identifier"):
                    raise RuntimeError(f"create answered {status}")
                e["id"] = made["identifier"]
            content = [{"statKey": k, "timestamps": [ms], "values": [v]} for k, v in sorted(e["properties"].items())]
            status, _ = opslib.ops("POST", f"/api/resources/{e['id']}/properties/adapterkinds/{ADAPTER_KIND}", tok,
                                   body={"property-content": content})
            if status >= 300:
                raise RuntimeError(f"properties answered {status}")
            path = f"/api/resources/{e['id']}/relationships/children"
            if e["children"]:
                status, _ = opslib.ops("PUT", path, tok, body={"uuids": e["children"]})
                if status >= 300:
                    raise RuntimeError(f"children answered {status}")
            else:  # an empty replace is refused (400), so each existing child is removed by its own DELETE
                for child in _related(tok, e["id"]):
                    opslib.ops("DELETE", f"{path}/{child}", tok)
            content = [{"statKey": k, "timestamps": [ms], "data": [v]} for k, v in sorted(e["stats"].items())]
            status, _ = opslib.ops("POST", f"/api/resources/{e['id']}/stats/adapterkinds/{ADAPTER_KIND}", tok,
                                   body={"stat-content": content})
            if status >= 300:
                raise RuntimeError(f"stats answered {status}")
        except RuntimeError as exc:
            e.setdefault("errors", []).append(str(exc))


def read_back(tok, entries, settle_s, step_s=15.0):
    """Each object read again until its properties, stat keys and children agree, or settle_s passes."""
    import opslib

    problems = {}
    deadline = time.monotonic() + settle_s
    while True:
        problems = {}
        for e in entries:
            if e.get("refusal") or e.get("errors") or not e.get("id"):
                continue
            _, props = opslib.ops("GET", f"/api/resources/{e['id']}/properties", tok)
            have = {p.get("name"): p.get("value") for p in (props or {}).get("property") or []}
            wrong = sorted(k for k, v in e["properties"].items() if have.get(k) != v)
            _, keys = opslib.ops("GET", f"/api/resources/{e['id']}/statkeys", tok)
            seen = {k.get("key") for k in (keys or {}).get("stat-key") or []}
            missing = sorted(set(e["stats"]) - seen)
            kids = sorted(_related(tok, e["id"]))
            found = [p for p in (
                f"properties not read back: {wrong}" if wrong else "",
                f"stat keys not read back: {missing}" if missing else "",
                f"children {kids}, wanted {sorted(e['children'])}" if kids != sorted(e["children"]) else "",
            ) if p]
            if found:
                problems[e["name"]] = found
        if not problems or time.monotonic() >= deadline:
            return problems
        time.sleep(step_s)


def group_body(source):
    """The group, as POST /api/resources/groups takes it: every PCA_APPLICATION object whose record property starts
    with your applications file's name, as this feed writes it ('<file>#<application>')."""
    rule = {"key": MEMBERSHIP_PROPERTY, "stringValue": f"{source}#", "doubleValue": None,
            "compareOperator": "STARTS_WITH"}
    return {
        "resourceKey": {"name": GROUP, "adapterKindKey": "Container", "resourceKindKey": "Environment",
                        "resourceIdentifiers": []},
        "autoResolveMembership": True,
        "membershipDefinition": {"includedResources": [], "excludedResources": [], "rules": [{
            "resourceKindKey": {"resourceKind": RESOURCE_KIND, "adapterKind": ADAPTER_KIND},
            "statConditionRules": [], "propertyConditionRules": [rule], "resourceNameConditionRules": [],
            "resourceTagConditionRules": [], "relationshipConditionRules": []}]},
    }


def create_group(tok, source, execute):
    """Create the group once; one of the name that stands is reported, never changed. Membership resolves on the
    instance's own cycle (about 17 minutes was read for a new rule)."""
    import opslib

    existing = _list(tok, "Container", "Environment", GROUP)
    if existing:
        return f"the group {GROUP!r} stands ({existing[0]['identifier']}); left as it is"
    if not execute:
        return f"plan: create the group {GROUP!r}, rule {MEMBERSHIP_PROPERTY} starts with {source + '#'!r}"
    status, made = opslib.ops("POST", "/api/resources/groups", tok, body=group_body(source))
    if status not in (200, 201):
        raise RuntimeError(f"the group's create answered {status}: {json.dumps(made)[:300]}")
    return f"created the group {GROUP!r} ({(made or {}).get('id')})"


def remove(tok, name, sleep=time.sleep, clock=time.monotonic):
    """Delete an application's object, stopping monitoring where an adapter instance holds it (a harmless step, not
    shown to matter); read it gone only after 15 consecutive empty minutes of listing, the watch bounded at an hour."""
    import opslib

    def stop_then_delete(object_id):
        _, res = opslib.ops("GET", f"/api/resources/{object_id}", tok)
        adapters = sorted({s.get("adapterInstanceId") for s in (res or {}).get("resourceStatusStates") or []
                           if s.get("adapterInstanceId")})
        if adapters:  # never without adapterId: a stop without one reaches every adapter
            opslib.ops("PUT", f"/api/resources/{object_id}/monitoringstate/stop", tok, params={"adapterId": adapters})
        status, _ = opslib.ops("DELETE", f"/api/resources/{object_id}", tok)
        return {"id": object_id, "stopped": adapters, "status": status}

    out = {"deleted": [stop_then_delete(o["identifier"]) for o in _list(tok, ADAPTER_KIND, RESOURCE_KIND, name)],
           "watch": []}
    empty, t0 = 0, clock()
    while empty < EMPTY_MINUTES and clock() - t0 < WATCH_MAX_S:
        sleep(60)
        standing = [o["identifier"] for o in _list(tok, ADAPTER_KIND, RESOURCE_KIND, name)]
        out["watch"].append({"afterS": round(clock() - t0), "standing": standing})
        if standing:
            empty = 0
            out["deleted"] += [stop_then_delete(i) for i in standing]
        else:
            empty += 1
    out["gone"] = empty >= EMPTY_MINUTES
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--applications", required=True, type=Path, help="your applications.yaml")
    p.add_argument("--execute", action="store_true", help="write, then read every object back")
    p.add_argument("--settle", type=float, default=300.0, help="seconds the read-back waits for a push to settle")
    p.add_argument("--remove", metavar="NAME", help="remove one application's object (with --execute)")
    p.add_argument("--create-group", action="store_true", help="create the dashboards' group (with --execute)")
    a = p.parse_args(argv)
    sys.path.insert(0, str(HERE))
    import opslib

    apps, problems = load(a.applications)
    if problems:
        print("refused:", *problems, sep="\n  ")
        return REFUSED
    tok = opslib.bearer()
    if a.create_group:
        print(create_group(tok, a.applications.name, a.execute))
        return 0
    if a.remove:
        if not a.execute:
            print(f"plan: remove {a.remove!r}: {len(_list(tok, ADAPTER_KIND, RESOURCE_KIND, a.remove))} object(s)")
            return 0
        result = remove(tok, a.remove)
        print(json.dumps(result, indent=1))
        return 0 if result["gone"] else REFUSED
    entries = plan(tok, apps, a.applications.name)
    for e in entries:
        verb = "create" if e["id"] is None else "update"
        print(f"{e['name']}: {e.get('refusal') or verb}; {len(e['properties'])} properties, "
              f"{len(e['stats'])} stats, {len(e['children'])} machines; {e['notes'] or ''}")
    if not a.execute:
        return REFUSED if any(e.get("refusal") for e in entries) else 0
    apply(tok, entries)
    problems = read_back(tok, entries, a.settle)
    for e in entries:
        if e.get("errors"):
            problems.setdefault(e["name"], []).extend(e["errors"])
    print("read back: every object holds" if not problems else f"read back: {json.dumps(problems, indent=1)}")
    return 0 if not problems and not any(e.get("refusal") for e in entries) else REFUSED


if __name__ == "__main__":
    sys.exit(main())
