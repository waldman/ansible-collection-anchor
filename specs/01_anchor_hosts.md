# 01 — `anchor_hosts`

## Purpose

Return the hosts of an Anchor node, with their IPs, so a clustered role
(ZooKeeper, Kafka, HBase, Ceph) can configure its peers.

Anchor daemons publish each host's IPs to a DynamoDB table
([Anchor spec 10](https://github.com/waldman/anchor/blob/master/specs/10_networking.md)).
This plugin reads them.

## Usage

```yaml
zk_members: "{{ lookup('anchor_hosts', 'home/production/zookeeper') }}"
```

`lookup()` is Ansible's own function. `anchor_hosts` is this plugin.

In a template:

```jinja
servers={% for m in zk_members %}{{ m.networking.ip.eth1 }}:2181{{ "," if not loop.last }}{% endfor %}
```

Several nodes give one combined list:

```yaml
hbase_members: "{{ lookup('anchor_hosts', 'home/production/hbase_master', 'home/production/hbase_region') }}"
```

## Setup

The consumer repo vendors this collection under `collections/` and adds one line
to its `ansible.cfg`, so that Ansible finds the plugin by its short name:

```ini
[defaults]
lookup_plugins = collections/ansible_collections/waldman/anchor/plugins/lookup
```

## Result

A list with one entry per host, sorted by `hostname`:

```yaml
- hostname: zk-01.example.com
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

## Which Hosts Are Returned

Hosts whose record:

1. has exactly the requested `node` (no wildcards),
2. has `networking`, and
3. was written within the last `max_age` seconds. Default: 24 hours.

A host whose last run failed is still returned.

**Why 24 hours:** with a short limit, every reboot would make all peers rewrite
their config, and rewrite it again when the host returns. To remove a host at
once, delete its record from the table.

## Options

| Option | Default | Also read from |
|---|---|---|
| `max_age` | `86400` | |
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
- Anchor daemons that publish `networking` (newer than v0.3.2)

## Out of Scope

Passing values between nodes. That will be a second plugin with its own spec.
