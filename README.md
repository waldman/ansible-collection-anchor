# ansible-collection-anchor

Ansible collection `waldman.anchor`, the companion of
[Anchor](https://github.com/waldman/anchor). It lets a role find the other hosts
of a node, and their IPs.

```yaml
zk_members: "{{ lookup('waldman.anchor.anchor_lookup', 'home/production/zookeeper') }}"
```

**Status:** spec only, nothing to install yet. See
[`specs/01_anchor_lookup.md`](specs/01_anchor_lookup.md).
