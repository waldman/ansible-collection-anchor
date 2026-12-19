# 02 — `anchor_facts`

## Purpose

Hand a value from one host to others: the Ceph admin host's SSH public key, the
`kubeadm join` details of the first control-plane host, the `cluster_id` of the
first Kafka broker. Values are often secret, so every copy is encrypted for the
one host that reads it.

`anchor_facts` is two plugins with one name:

| Plugin | Runs on | Does |
|---|---|---|
| module `waldman.anchor.anchor_facts` | the host that has the value | saves it, one encrypted copy per reader |
| lookup `waldman.anchor.anchor_facts` | a host that needs it | finds and decrypts its own copy |

Anchor gives every host a key pair and publishes the public key in its state
record ([Anchor spec 12](https://github.com/waldman/anchor/blob/master/specs/12_host_key.md)).
This collection does everything else.

## Usage

Save, on the host that has the value:

```yaml
- waldman.anchor.anchor_facts:
    name: ceph_admin_pubkey
    value: "{{ pubkey.content | b64decode }}"
    readers:
      - home/production/ceph-mon
      - home/production/ceph-osd
```

Read, on any reader:

```yaml
# one value per saving host
keys: "{{ lookup('waldman.anchor.anchor_facts', 'home/production/ceph-mon', 'ceph_admin_pubkey') }}"
# → {"mon-1.example.com": "ssh-ed25519 AAAA..."}

# the value saved by one host
key: "{{ lookup('waldman.anchor.anchor_facts', 'home/production/ceph-mon', 'ceph_admin_pubkey',
                host='mon-1.example.com') }}"
```

## Who Saves a Value

**A value belongs to the host that saved it.** Several hosts may save a value
under the same name; each saves its own and nobody overwrites anyone else's. The
lookup returns them keyed by hostname, or the one asked for with `host=`.

There is no "first one wins" and no "the first host" built in. A cluster that
needs one value for all members names the host that creates it, usually the one
built first:

```yaml
# kafka-1 formats its storage with a new id, then shares the id it has on disk
- waldman.anchor.anchor_facts:
    name: cluster_id
    value: "{{ kafka_meta['cluster.id'] }}"
  when: inventory_hostname == kafka_first_host

- ansible.builtin.set_fact:
    kafka_cluster_id: "{{ lookup('waldman.anchor.anchor_facts', anchor_node, 'cluster_id',
                                 host=kafka_first_host) }}"
  when: inventory_hostname != kafka_first_host and not kafka_formatted
```

A value no host has yet (a password chosen by the operator) is not a hand-off. It
goes in the node file or the node's secret.

## Readers

`readers` is a list of node paths. **On every run, the saving host turns it into
hosts**: the members of those nodes as `anchor_hosts` returns them, with their
public keys. It then keeps exactly one copy per member:

- **A new member** gets its copy on the saving host's next run.
- **A host whose key changed** (rebuilt, key file deleted) gets a new copy on the
  saving host's next run.
- **A host that left** (its record is no longer in the table, or is in another
  node) has its copy deleted on the saving host's next run. It may still remember
  a value it already read; change the value if that matters.
- **A member without `public_key`** (a daemon without the host key) gets no copy
  and is listed in the result as `skipped`.

Default: `[anchor_node]`, the saving host's own node. The saving host always
keeps a copy for itself, whatever `readers` says: it holds the list of readers
(below).

## Module

| Option | Type | Default | Notes |
|---|---|---|---|
| `name` | string | required | `[a-z0-9_]+` |
| `value` | string | required | up to 256 KB. Never logged (`no_log`) |
| `readers` | list of node paths | `[anchor_node]` | see Readers |
| `table` | string | variable `anchor_facts_table` | the facts table |
| `state_table` | string | variable `anchor_state_table` | where public keys are read |
| `region` | string | variable `anchor_aws_region` | |
| `key` | path | variable `anchor_host_key` | the host's private key |

The saving host is `inventory_hostname`, which under Anchor is the host's real
hostname, the same as in its state record.

**Writes only when something changed:** the value, the set of readers, or a
reader's key. An unchanged run reads and writes nothing else, and reports
`changed: false`. Encryption gives different bytes on every call, so rewriting
blindly would cost one write per reader per run.

Returns `changed`, `readers` (hostnames that hold a copy) and `skipped`
(members without a public key). Never the value.

**Check mode** (`anchor --dry`) computes and reports the change, and writes
nothing.

## Lookup

```
lookup('waldman.anchor.anchor_facts', <node>, <name> [, host=<hostname>])
```

- **Without `host`:** a dict, saving hostname → value, of every copy of `<name>`
  saved for this host by members of `<node>`. Empty when there is none.
- **With `host`:** the value saved by that host, a string. **Fails** when there is
  no copy, with a message that says which host it waits for:
  `no copy of cluster_id from kafka-1 for kafka-2 yet; it is written on kafka-1's
  next run`.

A copy counts only if its saving host is **in the table, in `<node>`, with the
public key the copy was made with**. Copies from a host that left are ignored
(and with `host=`, fail), as `anchor_hosts` would no longer return that host.

The lookup reads; it behaves the same under `--dry`. Values are secret: tasks
that use them set `no_log: true`.

## Errors

Every error fails the task, with a message naming the value, the saving host and
the reader. None is turned into an empty result.

| Case | Message says |
|---|---|
| Option or variable missing | which one |
| Table cannot be read or written | table, region, AWS error |
| Copy made for a different key of this host | the host's key changed; wait for the saving host's next run |
| Copy does not match the saving host's published key | the saving host's key changed; wait for its next run |
| Copy fails to decrypt | the copy is damaged or forged |

A host's **first run** always fails on a `host=` lookup: it publishes its key at
the end of that run, so nobody has made a copy for it yet. It succeeds on the
first run after the saving host's next run, about two poll intervals later. Roles
that only need a value once (formatting, joining) read it only then.

## Facts Table

One DynamoDB table, named by `anchor_facts_table`, created by the operator.
Anchor passes the state table's name plus `-facts` (`fleet-state` gives
`fleet-state-facts`; Anchor spec 12), so every host sharing a state table uses
the same facts table:

| Key | Attribute | Type | Value |
|---|---|---|---|
| Partition | `reader` | String | the reading host's hostname |
| Sort | `fact` | String | `<node>#<name>#<saving hostname>` |

One item per value, saving host and reader:

| Attribute | Type | Value |
|---|---|---|
| `nonce` | Binary | 12 random bytes |
| `ciphertext` | Binary | the encrypted value |
| `saver_key` | String | fingerprint of the saving host's public key |
| `reader_key` | String | fingerprint of the reader's public key |
| `readers` | Map | on the saving host's own copy only: reader hostname → `reader_key` |

Fingerprint: as in Anchor spec 12 (first 16 hex characters of the SHA-256 of the
raw public key).

A reader finds all its copies of a value with one `Query` (`reader` = itself,
`fact` begins with `<node>#<name>#`), or one `GetItem` with `host=`. Items have no
TTL: they live until their saving host deletes them, or the operator does.

## Encryption

Each copy is encrypted with a key that only the saving host and the reader can
compute, so it is both **secret** (only the reader can open it) and
**authentic** (only the saving host can have made it). This is the construction of
NaCl's `crypto_box`, with primitives from the `cryptography` library:

1. `shared = X25519(saver private key, reader public key)`; the reader computes
   the same with its private key and the saver's public key.
2. `key = HKDF-SHA256(shared, salt = none, info = "anchor-facts v1" ‖ saver
   public key ‖ reader public key)`, 32 bytes.
3. `ciphertext = ChaCha20-Poly1305(key, nonce, value, associated data =
   "<node>\n<name>\n<saving hostname>\n<reader hostname>")`, nonce random.

The associated data ties a copy to its place: a copy moved to another value,
node or host fails to decrypt.

The reader takes the saving host's public key from that host's **state record**,
never from the copy.

## Saving, Step by Step

1. Read the saving host's own copy. If it decrypts: the stored value and
   `readers` map. If it is missing or does not decrypt: nothing is stored.
2. Find the members of `readers` (one `Query` on `node-index` per node), plus the
   saving host itself.
3. Value changed: write every member's copy. Otherwise write only for members
   missing from the map or with a different key.
4. Delete the copies of hosts in the map that are no longer members.
5. Write the saving host's own copy, with the new `readers` map, **last**. A run
   that stops halfway is redone on the next run.

## Scale

- **Reading:** one small `Query` or `GetItem` on the facts table and one
  `BatchGetItem` on the state table, both about 1 KB per saving host. Cost
  does not grow with the number of readers or the fleet.
- **Saving, unchanged:** one `GetItem` and one `Query` per reader node (the
  cluster's records).
- **Saving, changed:** one write per affected reader, in batches of 25. 500
  readers is 500 writes, once.
- **Size:** a value up to 256 KB fits one item (DynamoDB's limit is 400 KB). No
  limit on the number of readers: each has its own item.

## AWS Access

| Action | Resource |
|---|---|
| `dynamodb:Query` | the state table's `node-index` (saving) |
| `dynamodb:GetItem`, `dynamodb:BatchGetItem` | the state table (reading) |
| `dynamodb:Query`, `dynamodb:GetItem`, `dynamodb:PutItem`, `dynamodb:DeleteItem`, `dynamodb:BatchWriteItem` | the facts table |

Trust: see Anchor spec 12. Write access to the state table is the boundary.

## Requirements

- ansible-core 2.14 or later (it requires `cryptography`)
- `boto3`
- Anchor daemons with the host key (newer than v0.3.2)

## Out of Scope

- Deleting a value: delete its items by hand for now.
- Values for the whole fleet: use the node file or the node's secret.
- History of old values.
