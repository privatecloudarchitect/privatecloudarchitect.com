# Hardening loop harness

Backs the hardening and audit chapter
([privatecloudarchitect.com/handbook/hardening-audit](https://privatecloudarchitect.com/handbook/hardening-audit)).
The chapter's doctrine is that posture is a set of reads, run on a cadence, with owners, and that
the quarterly audit request should be a folder of dated outputs instead of a fire drill. This
harness is that doctrine as one command: the loop's seven reads, executed read-only, distilled into
a dated posture folder.

## What one run produces

`posture-<date>/` containing `report.md` (the build each plane answered with, findings first, then
the skips, then the reads-to-controls table) and `reads.json` (the distilled records). Everything
stored is a distillation: counts, horizons, dates, names of policies, sections and projects, rotation
coverage. Secret material in the underlying responses is never read into the records; what lands
on disk is the evidence an auditor consumes, not a data dump.

`--record FILE` also writes the run as counts, dates and product words only, with every host,
object and principal name left out, and refuses to write the file if a name it read survived.
[`hardening.json`](hardening.json) is that record from a run on the reference estate on 2026-10-07: example
output, to compare your own record against.

## The reads, and where each is taught

| read | instrument | owner (token plane) | chapter |
|---|---|---|---|
| certificates | `GET /v1/domains/{id}/resource-certificates` per domain: expiry status, days to the nearest expiry, how many fall inside a 90-day horizon | lifecycle | [certs-credentials](https://privatecloudarchitect.com/handbook/certs-credentials) |
| credentials | `GET /v1/credentials` (distilled: counts by resource type and rotation coverage) | lifecycle | [certs-credentials](https://privatecloudarchitect.com/handbook/certs-credentials) |
| backup | `GET /v1/system/backup-configuration`: schedules, and whether an encryption key exists anywhere in the structure | lifecycle | [platform-backup](https://privatecloudarchitect.com/handbook/platform-backup), and plate 05 of [certs-credentials](https://privatecloudarchitect.com/handbook/certs-credentials) for encryption |
| alert-scope | the default policy by its `defaultPolicy` flag, then `GET /api/policies/export?id=` and count `<Alert enabled="true">` entries | operations | [alerting-doctrine](https://privatecloudarchitect.com/handbook/alerting-doctrine) |
| firewall-floor | `firewallpolicies` (the single get carries the rules) and `securityprofileattachments` at the organization gateway | tenancy | [microsegmentation](https://privatecloudarchitect.com/handbook/microsegmentation) |
| access | `projects`, then `projectrolebindings` per project: each binding's role and the kind of each subject | tenancy | [access-control](https://privatecloudarchitect.com/handbook/access-control) |
| audit-trail | `GET /cloudapi/1.0.0/auditTrail` sorted both ways: the event count and the oldest and newest event this session can read | tenancy | [hardening-audit](https://privatecloudarchitect.com/handbook/hardening-audit) |

## What the numbers mean

Every figure the loop reports is YOUR estate's current state at the run date, nothing more. The
audit question each finding asks is "is this intended," answered against your own records or the
vendor's documented defaults, never against another estate's counts: any working estate may be a modified
instance, as the one these records came from is, its own tooling having toggled the very surfaces this loop reads.

## Three planes, each optional, one owner each

The loop spans three token planes, and each is optional: set what you have, and the reads you
cannot run are recorded as skips with their reasons inside the posture folder, which is itself part
of the posture, and the run exits 2 so a schedule notices. Whoever operates a plane owns its reads,
so the loop has three owners.

```bash
# Lifecycle plane (certificates, credentials, backup): an SSO user SDDC Manager accepts
export SDDC_HOST=<sddc-manager-fqdn> SDDC_USERNAME=<user@sso-domain>
read -rs SDDC_PASSWORD && export SDDC_PASSWORD
# Operations plane (alert scope): the api-token flow from the identity chapter
export OPS_HOST=<ops-fqdn> OPS_BROKER_HOST=<broker-fqdn>
export OPS_API_TOKEN_FILE=<a file holding your api-token, mode 0600>
# Tenancy plane (firewall floor, access, audit trail): the organization's API token, or a session login
export VCFA_HOST=<automation-fqdn> VCFA_ORG=<organization>
( umask 077; mkdir -p ~/.vcf && cat > ~/.vcf/vcfa-api-token )   # paste the API token, then Ctrl-D
export VCFA_REFRESH_TOKEN_FILE=~/.vcf/vcfa-api-token              # mode 0600, exchanged for a bearer
# or a session login: VCFA_USER=<the account's login name> with VCFA_PASSWORD_FILE (mode 0600) or VCFA_PASSWORD
# the run prints which way it signed in, and --record keeps it as planes.vcfa: api-token or session
# the audit trail by a session sign-in of its own (optional): an API token's session reads only its own client's events
export VCFA_TRAIL_USER=<login name: the UPN for a directory account>
export VCFA_TRAIL_PASSWORD_FILE=~/.vcf/vcfa-trail-password       # mode 0600; signed in for the trail read alone
# --record keeps it as planes.vcfaTrail: session, or same as tenancy when unset
# How far back the audit trail must answer (optional; a shorter trail is a finding)
export AUDIT_MIN_DAYS=90
export OPS_TLS_VERIFY=false  # only on a self-signed lab CA

python3 hardening.py
```

The api-token is read from `OPS_API_TOKEN_FILE`, a file of mode 0600, when it is set; a wider mode is refused.
The value itself in `OPS_API_TOKEN` still works, but it lands in the shell's history and the process list, so
keep it for a throwaway credential.

Two details decide whether a plane reads or skips:

- **The Operations token's role must be allowed to export a policy.** On VCF Operations 9.1.1.0 a fleet API
  client holding only a viewer role listed the policies and was refused the export with HTTP 403, and the
  alert-scope read became a skip that quotes the refusal. A skip of this kind names an owner whose credential
  lacks a right, not a plane without an owner.
- **`VCFA_USER` is the account's login name, as your organization's identity source maps it.** That is the bare
  name for a local account or a source that signs in by a short name, and the UPN `name@domain`, kept whole, for one
  that maps the userPrincipalName. The principal sent is `<VCFA_USER>@<VCFA_ORG>`, so the other form is refused at
  sign-in (G-1014).

A refused sign-in skips that plane, not the run: its reads are recorded as skips that quote the refusal, the
other planes still read, and the folder is written with exit code 2.

The run signs its VCF Automation session out as soon as the tenancy reads finish, whatever they returned, so a
scheduled run leaves no session open behind it. Signing out closes the session, not the bearer it issued: on
9.1.1 some APIs still answered a signed-out bearer minutes later, so the bearer is never written anywhere. A close
that fails prints a `WARN` line and leaves the exit code alone, since the reads before it were made.

Exit code 0 when every read was made and none found anything, 1 when every read was made and findings are
present, and 2 when a read was skipped: the folder is incomplete, and a scheduler that watched only for
findings would file it as clean. Stdlib Python only.

## Fixes with dates

Every finding gets an owner and a fix with a date, and the harness keeps no state between runs, so the fix log is
a file you keep beside the posture folders: [`fix-log.csv`](fix-log.csv), one row per finding, with the run that
found it, the read, the owner (one per token plane: lifecycle, operations, tenancy), the fix, the date it was
fixed and the later run that no longer reports it. A row with no `fixed_on` is a risk somebody chose to keep; a
row with no `verified_by_run` is a fix nobody has read back.

## How far back the trail answers

The audit-trail read also says whose events it can see: it tallies the newest events (up to 1,000) by the
id of the user who made each, against the signed-in identity's. On VCF Automation 9.1.1 a session signed
in by an organization API token held only the events made through that token's client, whatever its role,
while a session sign-in held every user's, the Organization Auditor's included (G-1037). So when every event
read is the identity's own the read reports that its scope is the identity's, a finding, and leaves the
window unjudged; read the trail from a session sign-in to judge it.

The audit trail answers only as far back as its oldest event. The audit-trail read reports that event's date beside the count, and `AUDIT_MIN_DAYS` turns the
window you decided into a check: when the oldest event this session can read is younger than the
window, the run reports a finding. The read cannot say why a window is short (a retention setting,
a purge, a rebuilt service); it says how far back an investigation can go today.

## Three response shapes worth knowing

- **The policy export is the alert audit surface.** The policy settings API's `type` enum
  carries no alert-definition type, and enable/disable are write-only; which definitions the
  default policy enables reads from `GET /api/policies/export?id=` (a zip of
  `exportedPolicies.xml`, where each `<Alert enabled=...>` entry is one definition's state).
- **Backup encryption reads as absence.** An estate without the passphrase set returns no
  encryption key at all in the configuration; the finding is the missing key, not a false.
- **A project role binding has the Kubernetes RoleBinding shape.** Its `roleRef` and `subjects`
  sit at the top level beside `metadata`, and the object carries no `spec`.

## Expected output

See [`expected-output.md`](expected-output.md) for three runs on the reference estate, as example output to compare
yours against, and the folder shape.
