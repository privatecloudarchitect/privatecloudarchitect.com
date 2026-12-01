# Metadata projection

Does the metadata a workload declares reach the plane its consumers read, and does it stay there?

On a VCF 9.1.1 All Apps organization, the cloud templates read declare Kubernetes labels and none
declared a tags block (no schema was read), and the consumers this record names govern on tags: VCF Operations resolves custom group membership, policy scope and view filters through tag rules
on `summary|tag` and `summary|tagJson`, and the machine object read carried no Kubernetes label. So
the label is the declaration, the tag is a projection of it, and something has to perform that
projection repeatedly.

`content.py` measures whether yours does. It is read-only and writes nothing to any plane.
`project.py` performs the projection, on a schedule, and gates on it: a plan by default, `--apply` to write.

## Before the numbers: why there are several stores at all

The honest first impression of this subject is that the platform has sprawled. Labels do not become
tags. Tags are the wrong shape for a configuration database. A firewall group's VM Tag criterion reads
neither of them. It looks like an accident somebody should clean up.

It is not an accident, and this record does not wait for a cleanup. **Metadata does not live anywhere.** It is
said once, in the artifact that declares the workload, and rendered into every store a consumer can
read, the way a document is not "in" its PDF. Each consumer here is a different product with its own
membership engine, and a shared lookup between them is not something to wait for:

| consumer | the store this design renders for it | why this store |
|---|---|---|
| VCF Operations groups, policies, views, dashboards | vSphere tag | a tag rule matches the tag properties the object read carries; no property on that object carried a Kubernetes label |
| a CMDB, through the ServiceNow management pack | vCenter custom attribute | a column maps one Operations property to one CMDB column, and the type enum has no tag type. From the tag plane a column receives every tag at once as an unqueryable string |
| the distributed firewall | NSX tag | a VM Tag criterion matches `scope` and `tag` on the fabric machine; a group's other criteria match other attributes |
| Kubernetes-native policy and Antrea | the label itself | pod-level intent has its own homes and its own precedence ladder |
| the template | label, or `tags:` on a classic organization | the organization type decides which construct exists, not the author |

A VCF Operations group also has a property rule, by key, and an NSX group has criteria beyond tags; the table names
what each consumer's rule reads in this design, not the only thing it can read.

So an estate that standardizes on one store has standardized on one consumer and given up the rest.
**The thing to standardize on is the taxonomy**: the concepts, their vocabulary, their cardinality,
and which axes you actually govern on. Every store is then a rendering of that one vocabulary, and
an existing tag standard becomes the binding for one plane rather than something to discard.

Two things follow that are worth saying to anyone who suspects their tagging practice was wasted:

- **Tagging is not legacy.** It is the rendering the vSphere-native half of governance reads, which
  is most of it. What is legacy is applying tags *by hand* as the authoring act, because the workload
  lifecycle erases that work silently and every tool reports success while it happens.
- **The complexity is bounded, and the bound is the point.** A new consumer adds an actuator, never a
  template edit. A new axis is one taxonomy change, one definition, one line of source configuration,
  and every template already declaring it starts projecting. New vocabulary touches the binding alone.

This record measures whether that rendering is true on your estate right now.

## What it answers

| question | plane | what it reports |
|---|---|---|
| what can a template even declare | Automation | templates carrying a resource-tag, a label, a class-name and a flavor construct, counted separately |
| what does each machine declare | Automation | the labels on each provisioned machine's manifest, and the instance UUID to find it by |
| what does the machine carry | vCenter | the tags on those same machines, joined on that UUID |
| can the consumer see any of it | Operations | how many properties on a machine object carry a tag, and how many carry a Kubernetes label |
| is the metadata still alive | Operations | objects still collecting against objects retained after deletion, each split by whether it carries metadata |
| how many machines are there really | vCenter | every machine your Supervisor namespaces hold, split by whether it can declare for itself or can only inherit from its cluster |
| do your own examples comply | this repository | example manifests declaring every concept the engine reads |

## Run it

Each plane is credentialed separately, and the script records which ones it reached. Give it
whatever you have; a missing plane produces `not credentialed` in the record rather than an error.

```bash
export VCFA_HOST=<automation-fqdn>
export VCFA_ORG=<organization>
export VCFA_USER=<login>                    # the login name your org's identity source maps: short name or UPN
export VCFA_PASSWORD_FILE=/path/to/pw       # mode 0600
export VC_HOST=<vcenter-fqdn>
export VC_USER=<username@domain>            # tag read, plus namespace read for the population
export VC_PASSWORD_FILE=/path/to/pw         # mode 0600
export OPS_HOST=<operations-fqdn>
export OPS_TOKEN_FILE=/path/to/bearer       # mode 0600
export TLS_VERIFY=false                     # only on a self-signed lab CA
python3 content.py
```

It writes `content.json` beside itself. Every estate value is replaced with a stable placeholder
before the file is written, longest name first, and the script refuses to write a record in which
one survived.

## Projecting: `project.py`

It reads what each machine declares, what your mapping says each label means, and what each machine
carries, and puts every (machine, concept) a machine declares in one of four outcomes:

| outcome | meaning | who fixes it |
|---|---|---|
| covered | the tag is present and correct | nobody; this is the goal |
| drifted | the tag is absent, or another value is there | the projection: `--apply` |
| unmapped | the label holds a value the mapping refuses | the mapping file; no run can fix it |
| undefined | the category or the tag does not exist on the vCenter | whoever defines categories; usually the mapping asked for a concept nobody activated |

The verdict is GREEN, RED, or INDETERMINATE when a plane could not be read or no live machine
declares anything: a ratio over nothing has not passed. Machines are joined by instance UUID, never
by name, and a cluster's nodes inherit the cluster's labels through vCenter's folder tree.

```bash
cp projection.example.json projection.json     # your labels, your categories, the values each accepts
python3 project.py --self-test                 # the decision on the shipped fixtures, offline
python3 project.py --mapping projection.json   # the plan: outcomes, and the writes that would fix the drift
python3 project.py --mapping projection.json --apply              # attach, then read every write back
python3 project.py --mapping projection.json --record plan.json   # counts only, no name
```

The mapping names, per concept, the label it is read from, the category it renders to, the
category's cardinality, and the values it accepts. A closed concept accepts only its listed values;
an open one renders an unlisted value as a tag of the same name. A MULTIPLE category asks about
membership, so another value there conflicts with nothing. A SINGLE category holding another value
is held, not changed, unless you pass `--allow-change`, which detaches the old value first.

| Exit | Meaning |
|---|---|
| 0 | GREEN |
| 1 | RED |
| 2 | usage error, a bad mapping, or a password file open to group or other |
| 3 | INDETERMINATE |
| 4 | an `--apply` write that did not read back |

It writes vSphere tags only. NSX tags and custom attributes are further planes a full projection
fans out to, with their own credentials, and are not in this script.

## Reading the record

- **`reached`** which planes answered. Read this first: every count below is scoped to the planes
  that responded, and a missing plane is not a zero.
- **`grammar`** templates by the construct they carry. `declaringTags` at zero with
  `declaringLabels` high is the All Apps shape, and it is a statement about the manifest rather than
  about adoption.
- **`workloads`** `declaredByAutomation` is how many machines a deployment describes;
  `joinedToAMachine` is how many were found in vCenter by UUID. A gap between them is machines the
  deployment still describes that no longer exist.
- **`workloads.declaringButUnprojected`** the number that matters most: machines that declare
  metadata and carry none. That is the projection's backlog.
- **`operations.collectingWithMetadata` against `retainedWithMetadata`** the decay reading. Higher
  density among retained objects means metadata was applied once and the machines were replaced
  since. Retained objects keep their last properties, so counting them as covered flatters an estate
  that is losing ground.
- **`operations.propertiesCarryingAKubernetesLabel`** an empty list means there is no property for a
  group rule to filter a label on, which is what makes the projection necessary rather than
  traditional.
- **`population`** the machines your namespaces actually hold.
  `machinesDeclaringForThemselves` sit in their namespace's own folder; `clusterNodes` sit one
  level below, in a folder named for their cluster, and were created by that cluster's controller.
  `nodesThatCanInherit` have a cluster the deployment records describe; `nodesWithNothingToInherit`
  do not, and are reported rather than guessed at. Read `declaredByAutomation` against
  `machinesDeclaringForThemselves + clusterNodes` before reading any coverage ratio: that is the
  difference between the machines something declared and the machines you are running.
- **`corpus`** your own published examples, checked at rest. A template nobody has deployed appears
  in no estate reading, and it is the one somebody copies.

## What it does not cover

- **It does not read NSX.** NSX dynamic security groups built on a VM Tag criterion read NSX tags, which are a third plane. A
  projection does have to fan out there, because an NSX group's VM Tag criterion read no vSphere tag in the test the identifier planes chapter records;
  measuring that plane needs an NSX credential this record does not ask for.
- **It does not read the Supervisor directly.** Declarations come from the deployment record, which
  is reachable with the same tenant credential as everything else; the per-namespace proxy needs a
  namespace-scoped credential on a one-hour clock. A machine created in a namespace by hand, outside
  any deployment, is therefore not counted.
- **It sees only machines inside a Supervisor namespace.** The population is read from the
  namespace folder tree, so an ordinary vSphere VM elsewhere in the estate is outside this
  question, by design: nothing declares metadata for it on this path.
- **It does not read the cluster objects' labels.** It reports which clusters a deployment record
  describes, which is what decides whether a node has anything to inherit; whether the inherited
  values then landed is the projection question, and the loop answers it per machine.
- **It does not judge whether a declared value is correct**, only whether it arrived. A machine
  labelled with the wrong application is projected faithfully.
- **It writes nothing.** Converging the estate is `project.py`, a separate script on purpose: a script
  that reports and a script that changes things should not be the same script.

## Four ways this answers wrongly

Each of these was a defect in this script before it was a warning here.

1. **Joining declaration to machine by name.** Two live machines can share one name in different
   namespaces. The join then reads one machine's tags and attributes them to the other. The instance
   UUID is on both sides, so there is no reason to accept an ambiguous key.
2. **Counting a retained object as coverage.** A deleted machine's retained object keeps its last
   properties, so a reading can find every tagged object to be a deleted machine and still look healthy.
3. **Reading `${input.environment}` as a literal.** It is a placeholder resolved at deploy time. The
   thing to check is the input's declared enum, because that is the complete set of values a
   deployer can choose.
4. **Counting only the machines a deployment record names.** A cluster's nodes can be most of the
   machines a namespace holds, and no deployment record describes one. A ratio taken over the named machines
   alone is a true number about a fraction of the estate, reported as though it were about the
   estate.
