# Application fleet: dashboards over your applications of record

VCF Operations models the parts of an application (its machines, namespaces and deployments), not the application.
This folder adds the application as an object of its own, one per application you declare, and four dashboards that
read those objects: an Overview, and one each for a Platform Engineer, a CIO and a CISO. Every panel names its
measure and its source, and a panel that has no source yet names what is missing instead of showing a zero.

**Provenance:** the same content renders on VCF Operations 9.1.2, on two applications of record, imported there by
the instance's API and by ops-cli on the appliance. Two of these files were then imported there as shipped, with only
their ids and names changed so the live content stayed untouched, and removed again: the Overview's dashboard file,
whose import completed with the group and every panel bound as the live Overview's are, and the super metrics file,
each super metric reading back with its name and formula. The views file was then brought in there through the
**Content Management ▸ Import** route below: one of its views, with only its id and title changed, packaged by
`build_packages.py` on that instance, reading back with the live view's columns and rows, and a second import of
the same package changing nothing.

## What you need

- VCF Operations, and an identity for the feed that may use the API, create resources of a push adapter kind, push
  their properties and stats, and manage resource relationships. The feed signs in the way `opslib.py` describes
  (`OPS_HOST`, `OPS_API_TOKEN_FILE`).
- An administrator, once: to create the group and switch the super metrics on in a policy.
- Python 3 with PyYAML, for `fleet_feed.py`.

## The files

| File | What it is |
|---|---|
| `applications.example.yaml` | Your applications of record, in your terms: copy it to `applications.yaml` and describe your own |
| `fleet_feed.py` | Keeps one application object per entry: its properties, its machines as children, its stats; creates the dashboards' group |
| `supermetrics/application-fleet-supermetrics.import.json` | The three super metrics, each with the id the views reference |
| `views/application-fleet-views.import.zip` | The five views, on the application object |
| `dashboards/*.dashboard.json` | The four dashboards: Overview, Platform Engineer, CIO, CISO |
| `build_packages.py` | Builds the same super metrics and views as content packages, on your own instance, for the Content Management route |
| `opslib.py` | The sign-in and request plumbing the scripts share |

## Import order

Each step reads what the one before it made, so the order matters.

1. **Describe your applications.** Copy `applications.example.yaml` to `applications.yaml` and write your own: each
   application's name, its machines by their exact names in VCF Operations, its bundle and blueprint versions, its
   jobs' identities by name and its image locks. Leave a field out and the object says "none declared".
2. **Push them.** Run `python3 fleet_feed.py --applications applications.yaml` to read the plan: each application, its
   properties and stats, and each machine found or not found by its exact name. Then run it again with `--execute`.
   It creates each object once, sets its children to exactly its machines, pushes its properties and stats, and reads
   every object back over minutes, failing on any disagreement. Run it again whenever your file changes; it finds
   each object by name and never deletes and recreates one.
3. **Create the group.** As the administrator, run `python3 fleet_feed.py --applications applications.yaml
   --create-group`, then again with `--execute`. The group, `PCA - Application Fleet - fleet (Applications)`, admits
   every application object whose record property names your applications file, so an object of the kind made for a
   test never joins the dashboards. Its membership resolves on the instance's own cycle, which took about 17 minutes
   for a new rule here.
4. **Import the super metrics.** Import `supermetrics/application-fleet-supermetrics.import.json` through **Super
   Metrics ▸ ⋯ ▸ Import**, as [IMPORTING.md](../../IMPORTING.md) walks it, keeping **Skip import**. Each keeps its id,
   so the views resolve.
5. **Switch them on in a policy.** Enable the three super metrics for the object type **PCA_APPLICATION** in the policy
   that governs the application objects (the **Default Policy** if you have made none of your own), as
   [IMPORTING.md](../../IMPORTING.md) step 4 walks it. Until then their columns stay blank, and nothing reports why.
   Importing the file does not do this for you: after an import on VCF Operations 9.1.2, none of the policies that
   could be read had them switched on (the built-in Base Settings policy cannot be exported, so it was not read).
6. **Import the views.** Import `views/application-fleet-views.import.zip` through **Views ▸ Manage ▸ ⋯ ▸ Import**.
7. **Import the dashboards.** Import each `dashboards/*.dashboard.json` through **Dashboards ▸ Manage ▸ ⋯ ▸ Import**,
   after the views, since each panel names its view by id. Each names the group by its name, as the instance's own
   export does, so it binds to your group on import: imported from its file on VCF Operations 9.1.2, the Overview bound
   to the group by its name, every panel to the same view and group as the live Overview's. The other three dashboards
   name the group the same way; they were not imported from their files.
8. **Wait, then reload.** The import finishes the dashboard's configuration in the background. Read here, a dashboard
   imported minutes earlier showed "The widget is not configured" on every panel until a reload a few minutes later,
   and then rendered. The super metrics read their first values after a collection cycle or two; the cost ones carry
   the time of your last cost calculation.

To bring the super metrics and views in through **Content Management ▸ Import** instead of steps 4 and 6, build their
content packages on your own instance with `build_packages.py` first: a content package carries the id of the local
administrator of the instance it was exported from, so it is built for one instance and none ships here.

## The Service Level panel

The Service Level panel reads three keys a service level emitter of yours pushes to each application object, every 5
minutes: `sli|availability|good` (1 when the probe of the application's route met its good-when, else 0),
`sli|availability|latency_ms` (that probe's response time) and `sli|emitter|heartbeat` (1 for each run). Stamp each
sample with its 5-minute interval's start and judge each interval once: a retry resends the same verdict, never probes
again. An interval without a heartbeat is the emitter's outage, never the application's. Attainment counts good
intervals over the window's expected intervals (8,640 in 30 days), never samples. Until an emitter pushes them, the
panel's rows stay empty.

## What each panel answers

| Panel | The question | Measure | Source |
|---|---|---|---|
| Service Level | Is each application meeting its availability objective, and is the probe running? | the latest interval's verdict and latency, the emitter's heartbeat | your service level emitter |
| Cost of Goods | What does each application cost this month? | month-to-date allocation cost of its machines; the machines with and without a cost | VCF Operations' own costing, summed by the super metrics |
| Version Currency | Is each deployment on its bundle's qualified blueprint? | Behind, 1 or 0; the two versions | your applications.yaml, judged by the feed |
| Image Locks | Does every pinned image still resolve to what was qualified? | entries to re-qualify over entries compared; the lock's state | your image-lock check, as your applications.yaml records it |
| Security Posture | Does every job act as its own identity, and how old and whose are the images? | jobs sharing an identity, named; days since qualification; origin | your applications.yaml, judged by the feed |

Cost Month to Date is named in USD, the currency it was built against; on your instance the figure is in your
costing's currency. A machine made today carries no cost until the next cost calculation, so Machines Without Cost
says what the sum leaves out.

**Not on the dashboards yet, and why.** Each is named on the dashboard it belongs to: delivery time and failed
requests, and the platform's return, wait on a reader of your automation platform's requests; Day-2 hygiene, cost
evidence and policy coverage wait on audits the feed does not carry yet; a unit cost needs an instrument that counts
units served; unattributed cost and ownership have no instrument; trend needs a full previous month of cost; headroom
needs each application's measured capacity against its quota; exposure needs each application's front doors and their
TLS; patch currency shows days since qualification, and the newest qualified image per OS is not carried yet.

## Removing an application

Remove it from `applications.yaml`, then run `python3 fleet_feed.py --applications applications.yaml --remove NAME
--execute`. A deleted object of this kind has been seen to stand again under its name, with a new id, about every 6
minutes for several cycles before staying gone, and the cause is not known. So the feed deletes it, stops monitoring
where an adapter instance holds it (a harmless step, not shown to matter), lists the kind every minute and deletes
again whatever stands, and reads it gone only after 15 consecutive empty minutes, the watch bounded at an hour. One
removal read here took 34 minutes.
