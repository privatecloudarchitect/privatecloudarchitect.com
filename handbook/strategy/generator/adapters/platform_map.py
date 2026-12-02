"""The platform-map adapter: the appliance half of fleet-patch-window, read from inventory.py's comparison of every
management component's running version with the build its release's bill of materials lists (`inventory.py --bom`;
the platform-map chapter's plate 02, "You have it when one release, nothing behind the bill, every unread row named").

This is the drift read for the management components (charter section 5.6: a declaration read against what runs). The
release an instance runs declares each component's build through its bill, and a component behind it has drifted. It is
the appliance twin of image compliance for hosts. Comparing a component with an advisory's fixed version is not this
read: that is the measure (fixed-version-lead-time over instrument/appliances.py), and a drift read of the same
comparison would state the exposure twice.

f8's rules for this adapter (f8, 2026-11-27), checked against inventory.py's `compare_bom` and `bom_coverage` and the
pinned record (captured 2026-10-28T06:52:20Z); f8's R1 to R6 apply throughout (adapters/__init__.py):

1. `build` and `later patch` are in sync: the declared release's bill met, or patched beyond within the release.
2. `release` is in sync at the release. It is the Supervisor's status: its version string carries the vCenter build,
   so only its release is compared, and the line says the build is not compared.
3. `behind` is drifted, the item naming the bill's version and the running one.
4. `differs` has two meanings in compare_bom, split by release:
   (a) a running release above the bill's release is check_failed: read against an older bill than the release the
       row runs;
   (b) the bill's own release at a build the bill does not list and not a later patch (an earlier patch, since
       `later patch` is strictly greater) is drifted, naming both versions. f8 will fix compare_bom so this case reads
       `behind`; the split reads it drifted in either form.
5. A record with no `bom` (a run without --bom) is check_failed on both lines: in sync needs the declared side on
   record (R13).
6. A bill row the coverage marks `unread`, or `seen` (deployed, its running version not compared), is named in the
   check text and changes no line's state (the reach rule): not read is not absent. Named per line by the bill's
   `table` (f8, 2026-11-27, its answer on the adapter): the `vcf-services` table's rows on the VCF Operations line;
   the `supervisor-services` and `add-ons` tables' on the SDDC Manager line; the `core` table's rows no read reaches on
   neither, each line ending "and N rows of the bill no read here reaches, named in the page's scope" (the strategy
   page's catalog scope names them). The counts are the pinned record's.
7. ESX rows are left to host-lifecycle, which reads them as the `vcenter` declaration's image compliance.
8. Scope `estate`, each instance in the items, mode `detected`, no `checked_at` (the record holds no platform
   evaluation time).

Placements (f8, 2026-11-27): the SDDC Manager declaration reads the SDDC lifecycle plane, SDDC Manager, vCenter, NSX
and the Supervisor (under rule 2); the VCF Operations declaration reads the fleet, every component the fleet lifecycle
lists, each named in the line's check text from the record, and the standalone VCF Operations orchestrator. The
contract lists a drifted item only (its resolution is one of the drift resolutions), so the Supervisor's in-sync
reading is said in its line's check text, not as an item (f8 confirmed the words, 2026-11-27).
"""

from __future__ import annotations

import re

from ..drift import declarations, line
from ..drift import unread as unread_line
from ..models import Register
from ..policy import Loaded
from . import utc, worst

COMPANION = "handbook/platform-map"
CHECK = "each management component's running version against the build its release's bill of materials lists"
PLANE_WORDS = {
    "sddc-manager": "on the SDDC lifecycle plane: SDDC Manager, vCenter, NSX and the Supervisor",
    "vcf-ops": "on the fleet: every component the fleet lifecycle lists ({fleet}), and a standalone VCF Operations "
    "orchestrator",
}
# the bill's tables whose unread and seen rows each line names (f8, 2026-11-27); a table no plane names, the core
# table among them, is counted on every line and named in the page's scope
PLANE_TABLES = {"sddc-manager": ("supervisor-services", "add-ons"), "vcf-ops": ("vcf-services",)}
SDDC_PLANE = ("SDDC Manager", "vCenter", "NSX", "Supervisor")
SUPERVISOR = "Supervisor"
HOSTS = "ESX"  # the vcenter declaration's, read by host-lifecycle (rule 7)
STANDALONE = "standalone"
IN_SYNC = ("build", "later patch", "release")
NO_BOM = "no bill of materials is on the record (a run without --bom), so no row is read against a declared build"
SUPERVISOR_SAID = "the Supervisor at its release, its build not compared (its version carries the vCenter build)"


def release(version: str | None) -> str | None:
    """A version's release, as compare_bom reads it: 9.1.1 from 9.1.1.0.25713928 or 9.1.1.0100.25761871, and from a
    Supervisor's v1.34.9+vmware.1-vsc9.1.1.0-25712839 its vsc release."""
    m = re.search(r"vsc(\d+\.\d+\.\d+)", str(version or "")) or re.match(
        r"(\d+\.\d+\.\d+)", str(version or "")
    )
    return m.group(1) if m else None


def _tuple(rel: str | None) -> tuple[int, ...] | None:
    return tuple(int(x) for x in rel.split(".")) if rel else None


def _plane(row: dict, fleet: set[str]) -> str | None:
    """The declaration system a bill row belongs to, or None for a row this read leaves to another (rule 7) or places
    nowhere."""
    if row.get("what") == HOSTS:
        return None
    if row.get("where") == STANDALONE or row.get("what") in fleet:
        return "vcf-ops"
    if row.get("what") in SDDC_PLANE:
        return "sddc-manager"
    return None


def _judge(row: dict, bill_release: str) -> tuple[str, dict | None, str | None]:
    """One bill row's result (rules 1 to 4), its drifted item, and the reason a row is not judged."""
    status = row.get("status")
    what, where = row.get("what"), row.get("where")
    if status in IN_SYNC:
        return "in_sync", None, None
    item = {
        "declared": {"what": what, "where": where, "version": row.get("bom")},
        "actual": {"what": what, "where": where, "version": row.get("version")},
        "resolution": "open",
    }
    if status == "behind":
        return "drifted", item, None
    if status == "differs":
        running, bill = _tuple(release(row.get("version"))), _tuple(bill_release)
        if running is not None and bill is not None and running > bill:
            return (
                "check_failed",
                None,
                f"{what} at {where}, read against an older bill than the release this row runs "
                f"({release(row.get('version'))} against the bill's {bill_release})",
            )
        if running is not None and running == bill:
            return "drifted", item, None
    return "check_failed", None, f"{what} at {where}, a status the rules do not read ({status})"


def _not_reached(coverage: list[dict], system: str) -> str:
    """The bill's rows no read here reaches (rule 6): those of this line's tables each named, seen first, then unread,
    in the bill's order; those of a table no plane names counted, since the page's scope names them."""
    mine = set(PLANE_TABLES.get(system, ()))
    named = {t for tables in PLANE_TABLES.values() for t in tables}
    rows = [c for c in coverage if c.get("state") in ("seen", "unread")]
    seen = [c["bom_name"] for c in rows if c.get("table") in mine and c["state"] == "seen"]
    unread = [c["bom_name"] for c in rows if c.get("table") in mine and c["state"] == "unread"]
    rest = sum(1 for c in rows if c.get("table") not in named)
    said = []
    if seen:
        said.append(f"{len(seen)} seen, deployed with their running versions not compared ({', '.join(seen)})")
    if unread:
        said.append(f"{len(unread)} unread ({', '.join(unread)})")
    if rest:
        said.append(f"{rest} rows of the bill no read here reaches, named in the page's scope")
    if not said:
        return ""
    head = "; not read: the bill's rows of this plane no read here reaches, " if seen or unread else "; not read: "
    return head + (", and ".join(said) if len(said) > 1 else said[0])


def lines(records: dict[str, dict], pol: Loaded, register: Register, capability: str) -> list[dict]:
    """One line per declaration the capability's platform-map read covers, read against the record's bill."""
    ((record_path, rec),) = records.items()
    bom = rec.get("bom")
    fleet = {f.get("what") for f in rec.get("fleet") or [] if f.get("what")}
    out = []
    for decl in declarations(register, capability, COMPANION):
        common = {
            "capability": capability,
            "declaration": decl,
            "scope": "estate",
            "read_at": utc(rec["captured"]),
            "companion": COMPANION,
            "record": record_path,
            "exit": None,
            "pol": pol,
        }
        plane = PLANE_WORDS.get(decl.system)
        if plane is None:
            out.append(
                unread_line(
                    check="not read: no rule of the platform-map adapter reads this declaration",
                    **common,
                )
            )
            continue
        names = ", ".join(dict.fromkeys(f.get("what") for f in rec.get("fleet") or [] if f.get("what")))
        check = f"{CHECK} {plane.format(fleet=names or 'none listed')} (inventory.py --bom)"
        if not isinstance(bom, dict) or not bom.get("rows"):
            out.append(
                line(
                    store=decl.system_name,
                    declared_version=None,
                    mode="detected",
                    result="check_failed",
                    items_declared=0,
                    items_drifted=0,
                    items=[],
                    checked_at=None,
                    check=f"{check}; {NO_BOM}",
                    **common,
                )
            )
            continue
        rows = [r for r in bom["rows"] if _plane(r, fleet) == decl.system]
        results, items, why = [], [], []
        for r in rows:
            result, item, reason = _judge(r, str(bom.get("release")))
            results.append(result)
            if item is not None:
                items.append(item)
            if reason is not None:
                why.append(reason)
        if not rows:
            why.append("no row of this plane is on the record")
        said = f"; {SUPERVISOR_SAID}" if any(r.get("what") == SUPERVISOR for r in rows) else ""
        out.append(
            line(
                store=decl.system_name,
                declared_version=bom.get("release"),
                mode="detected",
                result=worst(results),
                items_declared=len(rows),
                items_drifted=len(items),
                items=items,
                checked_at=None,
                check=check
                + f", the bill of release {bom.get('release')}"
                + said
                + (f"; not judged: {'; '.join(why)}" if why else "")
                + _not_reached(bom.get("coverage") or [], decl.system),
                **common,
            )
        )
    return out
