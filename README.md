# ansible-collection-anchor

Ansible plugins for roles applied by [Anchor](https://github.com/waldman/anchor).

| Plugin | What it returns |
|---|---|
| `waldman.anchor.anchor_hosts` | the hosts of a node, with their IPs ([spec](specs/01_anchor_hosts.md)) |
| `waldman.anchor.anchor_facts` | a value another host saved for this one, encrypted (module and lookup; [spec](specs/02_anchor_facts.md)) |

```yaml
zk_members: "{{ lookup('waldman.anchor.anchor_hosts', 'home/production/zookeeper') }}"
```

```yaml
- hostname: zk-01.example.com
  id: 3f9a2c1e…                       # the hash of the host's public key
  first_run_time: 2026-12-20T14:02:11Z
  node: home/production/zookeeper
  networking:
    ip:      {default: 10.0.1.15,   eth0: 10.0.1.15}
    prefix:  {default: 24,          eth0: 24}
    network: {default: 10.0.1.0/24, eth0: 10.0.1.0/24}
```

The list is oldest first. Hosts are told apart by `id`: several may share a
hostname ([Anchor spec 13](https://github.com/waldman/anchor/blob/master/specs/13_host_identity.md)).
The plugin needs `boto3`, and the variables `anchor_state_table` and
`anchor_aws_region` (or the arguments `table=` and `region=`).

Hand a value from one host to others:

```yaml
- ansible.builtin.set_fact:
    first: "{{ lookup('waldman.anchor.anchor_hosts', anchor_node) | first }}"

# on the node's oldest member, which has it
- waldman.anchor.anchor_facts:
    name: cluster_id
    value: "{{ kafka_meta['cluster.id'] }}"
  when: first.id == anchor_id

# on the others
- ansible.builtin.set_fact:
    kafka_cluster_id: "{{ lookup('waldman.anchor.anchor_facts', anchor_node, 'cluster_id',
                                 host=first.id) }}"
  when: first.id != anchor_id
  no_log: true
```

Without `host=`, the lookup returns every saving host's copy as a list of
`{host, id, value}`; `| map(attribute='value')` gives the values. `host=` takes a
hostname or an id.

`anchor_facts` also needs the variables `anchor_facts_table` and `anchor_host_key`,
and the recipe above `anchor_id`, which Anchor passes ([Anchor spec 12](https://github.com/waldman/anchor/blob/master/specs/12_host_key.md)),
and a facts table created by the operator ([spec](specs/02_anchor_facts.md#facts-table)).

## Install

In the consumer repo's `requirements.yml`:

```yaml
collections:
  - name: https://github.com/waldman/ansible-collection-anchor.git
    type: git
    version: <tag or commit>
```

## Test

```bash
pip install ansible-core -r tests/requirements.txt
pytest tests
```
