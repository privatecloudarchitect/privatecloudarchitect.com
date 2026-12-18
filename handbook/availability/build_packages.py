#!/usr/bin/env python3
"""Build this folder's content packages on your own VCF Operations instance.

A content package (Content Management > Import, or POST /suite-api/api/content/operations/import) carries a `.v1`
marker holding the id of the local admin user of the instance it was exported from, so a package is built for one
instance. This script builds this folder's packages for yours. It runs one SUPER_METRICS content export on your
instance (an operation on the instance: it writes an export archive there and changes no content; it refuses while
another export runs, since an instance runs one at a time), takes that export's marker, and writes each package with
it into built/:

  supermetrics/<name>.contentpkg.zip   the marker, supermetrics.json (this folder's super metric entries, as is), and
                                       configuration.json
  views/<name>.contentpkg.zip          the marker, views.zip (this folder's Views > Manage > Import bundle, as is), and
                                       configuration.json

The Views > Manage > Import bundle and the Super Metrics > Import file carry no marker and import on any instance;
the packages serve the Content Management route, one mechanism for both.

Environment: as opslib.py (OPS_HOST, OPS_API_TOKEN_FILE, OPS_TLS_VERIFY, OPS_BROKER_HOST, OPS_REALM). The identity
needs the privilege to export content. No token or secret is printed.

Usage: python3 build_packages.py [--out built]
Exit: 0 built; 2 refused (an export is running, or the export served no marker).
"""

import argparse
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXPORT = "/api/content/operations/export"
STAMP = (1980, 1, 1, 0, 0, 0)
WAIT_S, POLL_S = 120, 5


def super_metric_entries(folder):
    """(package name, the entries' bytes): supermetrics/*.package-entries.json when the folder ships one (entries
    exactly as an export holds them), else supermetrics/*.import.json; None when the folder ships neither."""
    for pattern, suffix in (("*.package-entries.json", ".package-entries.json"), ("*.import.json", ".import.json")):
        found = sorted((folder / "supermetrics").glob(pattern))
        if found:
            return found[0].name[: -len(suffix)], found[0].read_bytes()
    return None


def views_bundle(folder):
    """(package name, the Views > Manage > Import bundle's bytes), or None when the folder ships none."""
    found = sorted((folder / "views").glob("*.import.zip"))
    return (found[0].name[: -len(".import.zip")], found[0].read_bytes()) if found else None


def package(marker, inner_name, inner_bytes, config):
    """A content package: the marker, the inner entry and configuration.json, in that order."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(zipfile.ZipInfo(marker[0], STAMP), marker[1])
        z.writestr(zipfile.ZipInfo(inner_name, STAMP), inner_bytes)
        z.writestr(zipfile.ZipInfo("configuration.json", STAMP), json.dumps(config).encode())
    return buf.getvalue()


def packages(folder, marker):
    """{relative path: package bytes} for each package the folder's files make, with `marker` (name, bytes)."""
    out = {}
    sms = super_metric_entries(folder)
    if sms:
        count = len(json.loads(sms[1]))
        out[f"supermetrics/{sms[0]}.contentpkg.zip"] = package(
            marker, "supermetrics.json", sms[1], {"superMetrics": count, "type": "ALL"}
        )
    views = views_bundle(folder)
    if views:
        with zipfile.ZipFile(io.BytesIO(views[1])) as z:
            count = z.read(z.namelist()[0]).decode("utf-8").count("<ViewDef ")
        out[f"views/{views[0]}.contentpkg.zip"] = package(
            marker, "views.zip", views[1], {"views": count, "type": "ALL"}
        )
    return out


def marker_of(archive):
    """The `<number>L.v1` marker of an export archive: its name and bytes, reused as is, never made up."""
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        name = next((n for n in z.namelist() if n.endswith("L.v1")), None)
        return (name, z.read(name)) if name else None


def _archive(tok):
    """The last export's archive, or None while it is not served (it can answer 400 just after FINISHED)."""
    import opslib

    host = os.environ["OPS_HOST"]
    req = urllib.request.Request(
        f"https://{host}/suite-api{EXPORT}/zip", headers={"Authorization": f"Bearer {tok}", "Accept": "application/zip"}
    )
    try:
        with urllib.request.urlopen(req, context=opslib._ctx(), timeout=120) as r:
            body = r.read()
            return body if body[:2] == b"PK" else None
    except urllib.error.HTTPError as e:
        if e.code == 400:
            return None
        raise


def export_marker(tok, sleep=time.sleep):
    """Run one SUPER_METRICS export on the instance and return its marker; refuse while an export runs."""
    import opslib

    status, last = opslib.ops("GET", EXPORT, tok)
    if status == 200 and (last or {}).get("state") in ("INITIALIZED", "RUNNING"):
        raise RuntimeError("an export is running on this instance; run again once it finishes")
    status, body = opslib.ops("POST", EXPORT, tok, body={"contentTypes": ["SUPER_METRICS"], "scope": "ALL"})
    if status not in (200, 202):
        raise RuntimeError(f"the export was refused ({status}): the identity needs the privilege to export content")
    waited = 0
    while waited <= WAIT_S:
        sleep(POLL_S)
        waited += POLL_S
        if (opslib.ops("GET", EXPORT, tok)[1] or {}).get("state") == "FINISHED":
            break
    for _ in range(6):
        archive = _archive(tok)
        if archive:
            return marker_of(archive)
        sleep(POLL_S)
    return None


def owner(tok, marker):
    """The username the marker's id names on the instance, or why it could not be read."""
    import opslib

    status, body = opslib.ops("GET", f"/api/auth/users/{marker[1].decode().strip()}", tok)
    return (body or {}).get("username") if status == 200 else f"not read ({status})"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--out", type=Path, default=HERE / "built")
    a = p.parse_args(argv)
    sys.path.insert(0, str(HERE))
    import opslib

    tok = opslib.bearer()
    try:
        marker = export_marker(tok)
    except RuntimeError as exc:
        print(f"refused: {exc}")
        return 2
    if marker is None:
        print("refused: the export served no archive with a marker; run again")
        return 2
    print(f"marker {marker[0]}: the id of user {owner(tok, marker)} on {os.environ['OPS_HOST']}")
    for rel, data in packages(HERE, marker).items():
        path = a.out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        print(f"built {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
