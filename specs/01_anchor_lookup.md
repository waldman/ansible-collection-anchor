# 01 — `anchor_lookup`

## Purpose

Return the hosts of one or more Anchor nodes, with their addresses, so that a
clustered role (ZooKeeper, Kafka, HBase, Ceph, ...) can configure its peers.

Anchor daemons publish each host's networking in a DynamoDB table. The record
format, the `node-index` index and the meaning of "member" are defined by
[Anchor spec 10](https://github.com/waldman/anchor/blob/master/specs/10_networking.md).
This plugin is the read side.

## Usage

```yaml
- ansible.builtin.set_fact:
    zk_members: "{{ lookup('anchor_lookup', 'home/production/zookeeper') }}"

- ansible.builtin.template:
    src: zoo.cfg.j2
    dest: /etc/zookeeper/zoo.cfg
  when: zk_members | length >= 3
```

```jinja
{% for m in zk_members %}
server.{{ loop.index }}={{ m.networking.ip.eth1 }}:2888:3888
{% endfor %}
```

The short name `anchor_lookup` needs one line in the tree's `ansible.cfg`,
pointing at the collection vendored under `collections/`:

```ini
[defaults]
lookup_plugins = collections/ansible_collections/waldman/anchor/plugins/lookup
```

Without that line Ansible finds the plugin only by its full name,
`waldman.anchor.anchor_lookup`, if the collection is on its collections path.

Several nodes return one combined list:

```yaml
"{{ lookup('anchor_lookup', 'home/production/hbase_master', 'home/production/hbase_region') }}"
```

A host that wants its own peers passes `anchor_node`, which Anchor already
injects into every run.

(`server.{{ loop.index }}` above is for illustration: positions shift when a host
joins or leaves. Roles that need stable ids must assign them in `host_vars/`.)

## Result

Always **one list**, whatever the number of hosts:

```yaml
- hostname: zk-01.example.com
  node: home/production/zookeeper
  networking:
    ip:      {default: 10.0.1.15,   eth0: 10.0.1.15,   eth1: 192.168.50.15}
    prefix:  {default: 24,          eth0: 24,          eth1: 24}
    network: {default: 10.0.1.0/24, eth0: 10.0.1.0/24, eth1: 192.168.50.0/24}
- hostname: zk-02.example.com
  ...
```

- **Sorted by `hostname`.** The same members always give the same list, so a
  template does not report a change when nothing changed.
- **No volatile fields.** `apply_time`, `sha`, `status` and the rest of the record
  are not returned: they differ on every run.
- **`prefix` values are integers.**
- **No members is an empty list**, not an error.

Ansible unwraps a one-element result: a plugin that returned one element per
host would yield a *dict*, not a list, for a one-host cluster. The plugin
therefore returns the whole list as its single element. Use `lookup(...)`;
`query(...)` would give the list wrapped in another list.

## Who Is a Member

A record counts when all of these hold:

1. its `node` equals a requested node exactly (no prefixes, no wildcards);
2. it has `networking`;
3. its `apply_time` is at most `max_age` old.

`status` does not matter: a host whose last run failed is still a cluster member.

### Why `max_age` defaults to 24 hours

A short limit would be harmful. A host that reboots or is down for maintenance
would drop out, every peer would rewrite its config, and the cluster would
reconfigure itself, then do it again when the host returns. Losing a node for an
hour is something clustered software handles; membership should change only when
a host is really gone.

A role that needs faster removal passes a lower value, kept well above the poll
interval plus the longest run.

To remove a decommissioned host at once, delete its record from the table.

## Options

| Option | Default | Source |
|---|---|---|
| (terms) | required | one or more node paths |
| `max_age` | `86400` | keyword, seconds |
| `table` | none | keyword, or the variable `anchor_state_table` |
| `region` | none | keyword, or the variable `anchor_aws_region` |

Anchor will inject `anchor_state_table` and `anchor_aws_region` into every run,
next to `anchor_node`, so roles name neither. **This needs a change in Anchor**
(its spec 05); until then, and outside Anchor, set the variables or pass the
keywords.

Credentials come from the standard AWS chain (environment, shared config,
instance profile), as with the `amazon.aws` lookups. The identity needs
`dynamodb:Query` on `<table-arn>/index/node-index` and nothing else.

## Errors

Every failure to read fails the task: missing `table` or `region`, no node given,
missing `boto3`, missing index, denied access, network error, a malformed
record.

**An error is never reported as an empty list.** A role that mistook "could not
read" for "no members" would write an empty peer list into a working cluster.

## Bootstrap

A host publishes its record at the end of its run, so on its very first run it is
not in the list yet. Clusters form over several runs: gate on the expected size
(`when: zk_members | length >= 3`) and the next poll picks the rest up. This needs
Anchor's `reconcile = true`, the default.

The gate must skip tasks, or fail the run; both still publish the host's record.

## Reads

One `Query` on `node-index` per requested node, following pagination. Never a
`Scan`. The cost depends on the size of the clusters asked for, not of the fleet.
Index reads are eventually consistent; a record written a moment ago may appear
on the next run.

Works the same in check mode (`anchor --dry`): it only reads.

## Trust

Every host with the fleet's credentials can write any record. Membership is as
trustworthy as those credentials; do not use it as an access control list.

## Requirements

- ansible-core 2.14 or later
- `boto3` in the Python that runs Ansible
- Anchor daemons that publish `networking` (after v0.3.2)

The collection does not depend on `amazon.aws`.

## Out of Scope

- Passing values between hosts (keys, tokens, cluster ids): a later spec, in this
  collection.
- Searching by anything other than node.
- Restart ordering when membership changes. Roles decide that.
