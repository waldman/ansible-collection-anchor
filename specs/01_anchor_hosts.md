# 01 — `anchor_hosts`

## Purpose

Return the hosts of an Anchor node, with their IPs, so a clustered role
(ZooKeeper, Kafka, HBase, Ceph) can configure its peers.

Anchor daemons publish each host's IPs to a DynamoDB table
([Anchor spec 10](https://github.com/waldman/anchor/blob/master/specs/10_networking.md)).
This plugin reads them.

## Usage

```yaml
zk_members: "{{ lookup('waldman.anchor.anchor_hosts', 'home/production/zookeeper') }}"
```

`lookup()` is Ansible's own function. `waldman.anchor.anchor_hosts` is this plugin,
named in full like `amazon.aws.aws_secret`.

In a template:

```jinja
servers={% for m in zk_members %}{{ m.networking.ip.eth1 }}:2181{{ "," if not loop.last }}{% endfor %}
```

Several nodes give one combined list:

```yaml
hbase_members: "{{ lookup('waldman.anchor.anchor_hosts', 'home/production/hbase_master', 'home/production/hbase_region') }}"
```

## Setup

The consumer repo lists the collection in its `requirements.yml`, pinned to a
version:

```yaml
collections:
  - name: https://github.com/waldman/ansible-collection-anchor.git
    type: git
    version: <tag>
```

Each host installs it with `ansible-galaxy collection install -r requirements.yml`,
as it does for `amazon.aws`. No `ansible.cfg` change is needed.

## Result

A list with one entry per host, **oldest first**: sorted by `first_run_time`,
then `id`.

```yaml
- hostname: zk-01.example.com
  id: 3f9a2c1e…                       # full id, 64 hex characters
  first_run_time: 2026-12-20T14:02:11Z
  node: home/production/zookeeper
  networking:
    ip:      {default: 10.0.1.15,   eth0: 10.0.1.15,   eth1: 192.168.50.15}
    prefix:  {default: 24,          eth0: 24,          eth1: 24}
    network: {default: 10.0.1.0/24, eth0: 10.0.1.0/24, eth1: 192.168.50.0/24}
```

- **Always a list**, also for one host or none. Ansible unwraps a one-element
  lookup result, so the plugin returns the whole list as its single element.
- **Only these fields.** Values that change on every run, such as `apply_time`,
  are left out, so an unchanged cluster never shows up as a template change.
- **Hosts are told apart by `id`**, not `hostname`: several hosts may share a
  name ([Anchor spec 13](https://github.com/waldman/anchor/blob/master/specs/13_host_identity.md)).

## The First Host

`first` of the list is the node's oldest member. It stays first until it leaves
the table, whoever joins, so a role can let it do what one host must do:

```yaml
- ansible.builtin.set_fact:
    first: "{{ lookup('waldman.anchor.anchor_hosts', anchor_node) | first }}"

- name: only on the first host
  ...
  when: first.id == anchor_id
```

Compare ids, never hostnames: in a group of instances with one hostname, every
host would believe it is first. `anchor_id` is passed by Anchor on every run.

When the first host leaves, the next oldest becomes first. A role that hands out
something created once (a cluster id) has the new first host share what it
already has on disk, not create a new one.

`first_run_time` restarts when a record leaves the table and comes back: a host
that was off for longer than the table's TTL, or one that was forgotten, rejoins
as the newest.

## Which Hosts Are Returned

Every host in the table whose record has exactly the requested `node` (no
wildcards), has `networking`, and whose `id` is the SHA-256 of its `public_key`.
A record that fails that check is skipped with a warning: it claims an id that is
not its own.

**If it is in the table, it is returned.** The plugin does not judge whether a host
is alive, and its last run may have failed. How long a record stays is the table's
business: its TTL, or someone deleting the record.

## Options

| Option | Default | Also read from |
|---|---|---|
| `table` | required | variable `anchor_state_table` |
| `region` | required | variable `anchor_aws_region` |

Anchor does not set those two variables yet. It will, next to `anchor_node`, in a
separate change; after that, roles pass neither.

## Errors

If the table cannot be read, or an option is missing, the task fails. **An error is
never returned as an empty list**: a role could write that into a working cluster.

A node with no hosts is not an error. It returns an empty list.

## First Run

A host publishes its record at the end of a run, so it is not in the list during
its very first one. Roles wait for the expected size and converge on a later poll:

```yaml
when: zk_members | length >= 3
```

## AWS Access

- One `Query` on the `node-index` index per requested node. Never a full table
  read, so the cost follows the size of the cluster, not of the fleet.
- Needs `dynamodb:Query` on `<table-arn>/index/node-index`, with credentials from
  the standard AWS chain.
- Read-only, so it behaves the same under `anchor --dry`.

Any host with the fleet's credentials can write any record. Do not use this list for
access control.

## Requirements

- ansible-core 2.14 or later
- `boto3`
- Anchor daemons with host identity ([spec 13](https://github.com/waldman/anchor/blob/master/specs/13_host_identity.md)), whose
  records are keyed by `id`

## Out of Scope

Passing values between nodes. That will be a second plugin with its own spec.
