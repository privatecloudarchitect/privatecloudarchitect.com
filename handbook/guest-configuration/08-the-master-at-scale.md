# The master at scale: one tree from git, then a second master, hot or on failover

[07-the-same-as-blueprints](./07-the-same-as-blueprints.md) ended with one master that minions join for years. A fleet
that grows, Windows Server and Linux alike, asks two more things of that master: that its states live somewhere other
than one machine's disk, and that losing it does not stop configuration. This page answers both from Salt's own
documentation.

**This page has not been run yet.** Every step below is written from Salt's pages, read whole on 2026-12-14 (the 3008.6
documentation), and from this folder's own files; no step shows output, because no run of this page is recorded. The
run that will prove it builds two throwaway masters, a Linux minion and a Windows minion in a namespace you name, keeps
the git repository on the first master, which the second reaches over SSH inside the namespace, and removes everything
it made. `guestcfg.py` does not run this page yet.

## The one idea

Every master serves one tree, and every minion's key is each master's own. Put the states and the pillar in a
repository on your git host and let each master serve it through gitfs. Then choose how a minion holds a second
master: **hot**, where it names every master and each one commands it, or **failover**, where it names the same list
and talks to one master at a time, in order. Either way, a minion's key is accepted, and later retired, on every master
it names.

```mermaid
flowchart LR
    G["your git host<br/>states and pillar"]
    M1["master 1"]
    M2["master 2"]
    L["Linux minion"]
    W["Windows minion"]
    G --> M1
    G --> M2
    L -- "hot: both at once<br/>failover: one, in order" --> M1
    L --> M2
    W -- "the same list" --> M1
    W --> M2
    classDef n fill:#eef3f8,stroke:#4f86c6,color:#16283f
    class G,M1,M2,L,W n
```

Start from a master and two minions built as pages 01 to 05 build them, or as page 07's blueprints deploy them.

## Step 1: serve the state tree from git

Make a repository on your git host whose root holds what this folder's `states/` holds: the `guestcfg/` folder and its
state files. The master serves `/srv/salt` today, so `salt://guestcfg/init.sls` keeps its name when the same folder
sits at the repository's root.

Salt's gitfs walkthrough: "The gitfs backend allows Salt to serve files from git repositories." and "Branches and tags
become Salt fileserver environments.", with one exception: "the master branch is implicitly mapped to the base
environment". When your default branch has another name, `gitfs_base` names it. Add a file to the master's
`/etc/salt/master.d/`, beside the `guestcfg.conf` the master's first boot wrote:

```yaml
fileserver_backend:
  - roots
  - gitfs
gitfs_remotes:
  - https://<your-git-host>/<your-states-repository>.git
gitfs_base: <your-default-branch>      # only when it is not named master
```

With both backends listed, the walkthrough's cascading lookup searches `roots` (the master's own `/srv/salt`) first and
then the repository, so the move can happen one file at a time. Once the repository holds the whole tree, drop `roots`
from the list and empty `/srv/salt`. "Restart the master to load the new configuration.", in the walkthrough's words,
with `sudo systemctl restart salt-master`, the command the master's first boot ran.

A private repository needs a credential on the master: the walkthrough gives HTTPS `user` and `password` per remote,
and for SSH a `pubkey` and `privkey` with the host's key in `known_hosts`. Only the master needs it: "In a
master/minion setup, files from a gitfs remote are cached once by the master, so minions do not need direct access to
the git repository." Salt's packages carry the git library: "The Salt onedir packages already include a working
pygit2/libgit2 pair, so on a onedir install no extra steps are required."

Then read whether anything changed. On the master, a test apply of the baseline on both minions should report nothing
to change, since the tree is the same one, now served from git:

```bash
sudo salt -G 'os_family:Debian' state.apply guestcfg test=True
sudo salt -G 'os_family:Windows' state.apply guestcfg test=True
```

**The pillar takes the same path.** The multi-master tutorial: "Pillar roots should be given the same considerations
as file_roots." The gitfs walkthrough names git_pillar, the git external pillar, for a pillar in git; its
configuration is on Salt's git_pillar reference, which this page does not repeat. Whoever can read the repository can
read the pillar, so keep a secret out of it or encrypted.

## Step 2: choose hot, failover or a cluster

| | Hot (Salt's multi-master tutorial) | Failover (Salt's multi-master PKI tutorial) | Cluster (Salt's master cluster tutorial, 3007 and later) |
|---|---|---|---|
| The minion names | every master, in its `master` list | the same list, with `master_type: failover` and `master_alive_interval` | "Minions only need to know about the load balancer's IP address." |
| Who commands it | "Both masters are first-class and have rights to the minions." | the first master in the list that accepts it, then the next once that one is lost | any peer: "All masters in a cluster are peers. Job workloads are shared across the cluster." |
| Its key | accepted on every master: "Keys accepted, deleted, or rejected on one master will NOT be automatically managed on redundant masters" | accepted on every master in the list: "If the master does not yet know the minion, that counts as accepted and the minion stays on that master." | held in the cluster key directory: "when operating as a cluster, minion keys are stored in the cluster_pki_dir instead of the master's pki_dir" |
| The masters' own keys | one private key, copied to every master | each master its own key, signed with one signing pair on every master or a signature made for each | "Each master in a cluster maintains its own public and private key, and an in memory aes key.", and one cluster-wide pair in the cluster key directory |
| The state tree | "The file_roots contents should be kept consistent between masters." | not stated on the failover page; step 1's tree from git covers it | a shared filesystem, or from 3008.0 each peer's own copy, an edit pushed with `salt-run cluster.sync_roots`; the tutorial does not name gitfs |

Choose hot when every master should be able to reach every minion at any moment. Choose failover when a minion should
talk to one master and move only when that master is lost. Salt's high availability page adds that "Failover can be
combined with PKI-style encrypted keys, but PKI is NOT REQUIRED to use failover."; this page follows the PKI tutorial,
so a minion checks that the master it reaches is one of yours.

Choose a cluster when the masters themselves should share the work and minions should name one address. This page does
not build one, and the run that will prove this page does not either. What the tutorial asks of you before you start:
"A master cluster needs a tcp load balancer in front of each master's publish and request server ports (typically 4505
/ 4506) and a reliable local area network between peers.", and "each peer needs access to the same identity material:
cluster_pki_dir (the shared cluster public/private key and minion keys), cachedir (job and grain cache), and the
file_roots / pillar_roots trees that the cluster serves." A shared filesystem is the default, and "Failures in the
shared filesystem fail the whole cluster."; from 3008.0, "Isolated filesystem removes the shared-storage dependency, so
a master can join a cluster from a vanilla box with only Salt installed." A master joins with the cluster's
`cluster_secret`: "cluster_secret is what authenticates the join." No run of this folder has built a load balancer
for Salt's own ports.

## Step 3a, hot: a second master with the first one's identity

1. **Build master 2** from the same template as master 1, under its own name, and stop `salt-master` on it before it
   meets any minion. The multi-master tutorial: "There is only one requirement when preparing a redundant master,
   which is that masters share the same private key."
2. **Copy master 1's key pair** from `/etc/salt/pki/master/` on master 1 (`master.pem` and `master.pub`) to the same
   place on master 2, over a channel you trust, then start master 2. `master.pem` is the private key every minion
   trusts, so it never passes through a Secret, a repository or a shared folder: of sharing that directory, the
   tutorial warns that "allowing access to the master.pem key outside of Salt creates a SERIOUS security risk".
3. **Give master 2 the same configuration** as master 1: step 1's gitfs file, and the same API account and rights.
   The tutorial: "each master maintains independent control over minions", so access control is kept in step by you.
4. **Name both masters on every minion.** On a Linux minion, `master` in `/etc/salt/minion.d/guestcfg.conf` becomes a
   list, then `sudo systemctl restart salt-minion`:

   ```yaml
   master:
     - <master-1>
     - <master-2>
   ```

   On Windows, Salt's install guide says the installer's `/master=` takes "a single master or a comma-separated list
   of masters", so a Windows minion built after master 2 names both at create. Changing the list on a Windows minion
   that already runs is outside this page.
5. **Accept each minion's key on master 2** by its exact id, after comparing the key as page 02 does:
   `sudo salt-key -a <minion-id>`. Then, from master 2, `sudo salt '<minion-id>' test.ping`.

## Step 3b, failover: a second master with its own identity

1. **Sign master 1's public key.** Add `master_sign_pubkey: True` to master 1's configuration and restart it; the
   tutorial says it then generates the pair `master_sign.pem` and `master_sign.pub`.
2. **Build master 2** with its own key pair, never master 1's: "DO NOT PUT THE SAME master.pub ON ALL MASTERS FOR EASE
   OF USE." Copy the signing pair to it, since "the signing key-pair master_sign.* has to be copied to each master",
   and give it `master_sign_pubkey: True`, step 1's gitfs file and the same API account and rights.
3. **Give every minion the signing pair's public half, and only that.** Copy `master_sign.pub` into the minion's pki
   directory: `/etc/salt/pki/minion/` on Linux, and on Windows `C:\ProgramData\Salt Project\Salt\conf\pki\minion\`,
   the directory a 3008.5 minion installed as this folder installs it names. The tutorial, of the private half: "DO
   NOT COPY THE master_sign.pem FILE. IT MUST STAY ON THE MASTER AND ONLY THERE!"
4. **Name the list, the mode and the check** in the minion's configuration, then restart it:

   ```yaml
   master:
     - <master-1>
     - <master-2>
   master_type: failover
   master_alive_interval: <seconds>
   verify_master_pubkey_sign: True
   ```

   Salt's high availability page: "master_alive_interval must be present in the minion configuration, or else the
   recurring job to check master status will not get scheduled".
5. **Accept each minion's key on both masters**, by its exact id after comparing it, before the minion needs the
   second one.
6. **Move a minion.** The tutorial's test: with the minion connected to master 1, run `test.version` from master 1,
   then turn master 1 off, or deny the minion's packets with a firewall rule. Depending on `master_alive_interval`,
   the minion notices the loss, its log names the next master it tries, and once it authenticates there it answers
   from master 2.

## Step 4: retire on every master

Page 06's order holds, once per master. Delete the minion's key on every master it names, `sudo salt-key -d
<minion-id>`, then its machine. To retire master 2 itself, take it out of every minion's `master` list first, then
delete it.

## Three things that will bite you

**A key retired on one master only.** "Keys accepted, deleted, or rejected on one master will NOT be automatically
managed on redundant masters". A key deleted on master 1 stays accepted on master 2, which keeps trusting a machine
that is gone: page 06's fault, once per master. Read `salt-key -L` on every master after a retirement.

**A Windows minion with hot masters.** The multi-master tutorial: "If the ipc_mode for the minion is set to TCP
(default in Windows), then each minion in the multi-minion setup (one per master) needs its own tcp_pub_port and
tcp_pull_port." Left at the defaults, 4510 and 4511, it says each minion object takes ports two higher than the one
before; when those ports do not suit, set both settings as lists, one entry per master, with no overlap.

**Signing on one side only.** The failover tutorial: "If the master signs the public key but the minion does not verify
it, the minion will complain and exit. The same happens, when the master does not sign but the minion tries to
verify." Turn signing on at every master before any minion verifies, and never give a minion `master_sign.pem`.

## Where the free path stops

VMware's post on Salt says "there is no built-in mechanism for tying multiple masters together into a unified,
centrally managed system". Salt's own pages document two ways to tie masters together: from Salt 3007 the master
cluster in step 2, whose peers share the jobs behind a load balancer, and past all three choices a syndic, "a special
passthrough Minion node" under a master of masters. None of the pages read names a console. What VMware Salt adds against them,
need by need, is the table under the [chapter's](https://privatecloudarchitect.com/handbook/guest-configuration)
plate 07.

## What you will have done

| You will have | Why it matters |
|---|---|
| served the state tree from git | every master serves one tree, and a change is a commit |
| chosen hot, failover or a cluster | a minion reaches a master when one is lost |
| accepted each key on every master | trust is each master's own |
| retired on every master | no master keeps trusting a machine that is gone |
