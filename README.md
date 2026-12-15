# ansible-collection-anchor

Ansible plugins for roles applied by [Anchor](https://github.com/waldman/anchor).

| Plugin | What it returns | Status |
|---|---|---|
| `anchor_hosts` | the hosts of a node, with their IPs | [spec](specs/01_anchor_hosts.md), no code yet |

```yaml
zk_members: "{{ lookup('waldman.anchor.anchor_hosts', 'home/production/zookeeper') }}"
```
