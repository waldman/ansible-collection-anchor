# ansible-collection-anchor

Ansible plugins for roles applied by [Anchor](https://github.com/waldman/anchor).

| Plugin | What it returns |
|---|---|
| `waldman.anchor.anchor_hosts` | the hosts of a node, with their IPs ([spec](specs/01_anchor_hosts.md)) |
| `waldman.anchor.anchor_facts` | a value another host saved for this one, encrypted (module and lookup; [spec](specs/02_anchor_facts.md), not implemented yet) |

```yaml
zk_members: "{{ lookup('waldman.anchor.anchor_hosts', 'home/production/zookeeper') }}"
```

```yaml
- hostname: zk-01.example.com
  node: home/production/zookeeper
  networking:
    ip:      {default: 10.0.1.15,   eth0: 10.0.1.15}
    prefix:  {default: 24,          eth0: 24}
    network: {default: 10.0.1.0/24, eth0: 10.0.1.0/24}
```

The plugin needs `boto3`, and the variables `anchor_state_table` and
`anchor_aws_region` (or the arguments `table=` and `region=`).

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
