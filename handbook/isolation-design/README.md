# The isolation design: the reproducible proof

The runnable companion to
[The isolation design, assembled](https://privatecloudarchitect.com/handbook/isolation-design)
(and its dated proof,
[field note 01](https://privatecloudarchitect.com/notes/vcfa-access-control-three-factors)).
Declarative manifests plus one stdlib-only verifier that prove, on **your** VCF Automation 9.1
(All Apps) organization, that per-user isolation holds: two Project User (`edit`) members of one project each
operate their own deployment with full Day-2 authority and receive a hard 404 on each other's,
a Project Advanced User (`edit_adv`) sees project-wide, and the operators' group keeps reach through its own policy.

**Provenance:** proven on a live VCF 9.1 estate, 2026-08-11 (isolation matrix, real owned
deployments) and 2026-08-12 (workload plane). Every claim in the backing sheet carries its
evidence tier; this directory is the `repo` referent.

## What is here

```
manifests/00-project.yaml        the disposable test project
manifests/10-rolebindings.yaml   four ProjectRoleBindings, one declarative apply
manifests/20-namespace.yaml      the workload namespace (values copied from your estate)
blueprint/isolation-proof.blueprint.yaml      ConfigMap-only workload (owned, no VM capacity)
blueprint/isolation-proof-vm.blueprint.yaml   real-VM variant (adds resource-level Day-2 actions)
verify.py                        login / deploy / matrix / flip-on / flip-off
isolation.py                     the harness: reads the design back off a running estate
isolation.json                   example output: the record of one run on the reference estate
expected-output.md               example output: what passing runs printed, to compare yours against
```

`verify.py` is the runbook below, executed. `isolation.py` is the separate question of whether the design
still holds on an estate that already has it: the project roles the platform publishes, every role binding
that exists and the naming rule derived from them, which access-review questions actually answer, what this
identity may do in a project as the platform itself computes it, and how many deployments it sees against how
many it owns. Without a flag it only reads, and it refuses an argument it does not recognise. With
`--probe-membership` it also sends one write to the REST membership arrays, reads it back and restores anything
that persisted. With `--probe-writes` it also proves the naming rule by creating bindings against a principal
that exists in no identity provider, so the platform judges the name and nothing is granted. Both write flags
need `--project <name>`, and both refuse unless the identity sees that one project alone: run them as a
throwaway identity bound administrator in a project made for the probe, never as one that holds real projects.

**Running it again without a flag does not erase what a flag captured.** A run that did not probe has
nothing to say about that section of the record, which is not the same as having found it empty. So when the
record on disk holds a block this run did not produce, the block is carried forward and the script prints
that it carried it. Writing the section as empty instead would publish a narrower record as though it were a
newer one.

## Prerequisites

- A VCF Automation 9.1 or 9.1.1 (All Apps) org with an identity provider holding four test users
  (`user1..user4` by default) that share one password, plus one member of your operators' group. For this
  harness as written, the org's groups and users come from a directory, because its per-user bindings name
  directory principals: no user-binding form tried named a user federated straight to an identity provider
  such as Entra ID ([the access-control chapter](https://privatecloudarchitect.com/handbook/access-control),
  plate 04). In such an org, people reach namespaces as a group bound to a role that reaches them, as the
  isolation design binds them, so the per-user bindings here do not apply to it as written.
- `kubectl` and Python 3 (standard library only).
- The environment variables listed at the top of `verify.py` and `isolation.py`. Every password comes from a file of
  mode 0600 (`VCFA_TEST_PASSWORD_FILE`, `VCFA_OPERATOR_PASSWORD_FILE`, and for `isolation.py` either a session login,
  `VCFA_USER` with `VCFA_PASSWORD_FILE`, or a tenant refresh token in `VCFA_REFRESH_TOKEN_FILE`); a file open to
  group or other is refused before it is read.

## The runbook (mirrors the sheet's six steps)

### 0. Point a kubectl context at the CCI org gateway

Project RBAC writes go to the Cloud Consumption Interface, not the REST membership arrays
(on 9.1, on 2026-09-18, a PATCH to them answered 200 and persisted nothing; it was not re-sent on 9.1.1):

```bash
kubectl config set-cluster vcfa-cci --server=https://<vcfa-fqdn>/cci/kubernetes
kubectl config set-credentials vcfa-cci-user --token="$(cat ~/.vcf/cci-token)"   # a file of mode 0600: no token in history
kubectl config set-context vcfa-cci --cluster=vcfa-cci --user=vcfa-cci-user
```

The access token comes from the session login (`POST /cloudapi/1.0.0/sessions`); the recipe is in
[the access-control chapter](https://privatecloudarchitect.com/handbook/access-control). On an
estate with a self-signed CA, add `--insecure-skip-tls-verify=true` to the `set-cluster` command
(the kubectl counterpart of `VCFA_INSECURE=1`).

### 1. Provision the project and all four bindings (one apply each)

```bash
kubectl --context vcfa-cci apply --server-side -f manifests/00-project.yaml
kubectl --context vcfa-cci apply --server-side -f manifests/10-rolebindings.yaml

# the bindings are real only if this lists them
kubectl --context vcfa-cci get projectrolebindings.authorization.cci.vmware.com -n rbac-lab
```

**Watch point:** plain `kubectl apply` is rejected on this plane ("Annotation updates are not
supported"); `--server-side` is required, and it is what makes the manifests idempotent. This is
the scalable core: N users are N documents in one file, applied in a single call.

**Watch point, and the reason there is no rehearsal step above:** `--dry-run=server` is **not
honoured on this plane, and it is not refused either**. Asked on 2026-09-18 against VCF Automation
9.1, a server-side apply carrying `?dryRun=All` returned HTTP 200 and **applied the change**: a
`ProjectRoleBinding` moved from one role to another, and a `Project` took a new description that was
still there 45 seconds later. Both were reverted. An earlier revision of this file opened with a
`--dry-run=server` of `00-project.yaml`; that command creates the project. Treat every write on this
plane as a write, and rehearse against a project nobody depends on instead.

### 2. Give the project a namespace, then publish the blueprint

**Watch point:** the fresh-project namespace create fails with an opaque `Validation failed` when
the spec carries a fixed `metadata.name`; the resource derives its own name, so
`manifests/20-namespace.yaml` uses `generateName` and you create it with `kubectl create` (which
supports `generateName`), not `kubectl apply` (which keys on a fixed name). Fill the spec by copying
the values from a namespace that already works on your estate, including `segName` (required on a
region whose load balancing is registered through NSX); the region the namespace names must exist on
your organization, and no per-project console step is needed. The reconciliation, and the fully
programmatic three-call vend (create the project, bind the roles, create the namespace by API), is
[field note 03](https://privatecloudarchitect.com/notes/vcfa-project-vending).

```bash
# generateName-compatible; note the suffixed name it returns, then set it as VCFA_NAMESPACE
kubectl --context vcfa-cci create -f manifests/20-namespace.yaml
kubectl --context vcfa-cci get supervisornamespaces -n rbac-lab
```

Then publish `blueprint/isolation-proof.blueprint.yaml` as a catalog item named `isolation-proof` in
the project (use the VM variant instead when you want resource-level Day-2 actions in the matrix).

### 3. Deploy one workload per user

```bash
python3 verify.py deploy    # user1 deploys "alpha", user2 deploys "beta"
```

Each user session-logs-in and requests the catalog item under their own token, so the platform
records them as owner. Authorization is state-independent: the matrix holds whether the
deployment is a ConfigMap marker or a real VM.

### 4. Run the matrix

```bash
python3 verify.py matrix --record matrix.json
```

Every cell is a live HTTP call as that principal. Expected shape: `expected-output.md`. With `--record` it also
writes the matrix by role (edit-1, edit-2, edit_adv, admin, and operator when `VCFA_OPERATOR_USER` and its password
are set), with no user name and no deployment id; `matrix.json` here is example output, that record from one run on
the reference estate on VCF Automation 9.1.1.0100, without the operator set, so it has no operator row.
A cross-user `not-visible(404)` is the design holding, not a failure.

### 5. The flip: prove what governance changes

```bash
python3 verify.py flip-on   # HARD policy: all actions, only the operators group
sleep 20                    # propagation takes seconds: re-read until the matrix is stable
python3 verify.py matrix    # every unnamed principal reads 0-actions; operators keep theirs
python3 verify.py flip-off  # delete it; wait the same window; the permissive default returns
```

The first HARD Day-2 action policy ends the permissive default for every principal the project's
policies do not name, the project `admin` role included. That is why production ships the tenant
grant and the operators' grant in one change:
[`../day2-governance/`](../day2-governance/) holds the pair.

### 6. Teardown

Delete each deployment as its owner, then remove the bindings and the project:

```bash
kubectl --context vcfa-cci delete -f manifests/10-rolebindings.yaml
kubectl --context vcfa-cci delete -f manifests/00-project.yaml
```

**Watch point:** on the proven build, deleting a blueprint *version* returns HTTP 405; delete the
blueprint object itself (`DELETE /blueprint/api/blueprints/{id}`), which also removes its catalog
item.
