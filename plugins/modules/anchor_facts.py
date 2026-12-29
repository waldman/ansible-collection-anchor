#
# anchor_facts.py — documentation only; the work is in plugins/action/anchor_facts.py
#
DOCUMENTATION = r"""
module: anchor_facts
author: waldman (@waldman)
short_description: Save a value for other hosts, encrypted for each of them
description:
  - Saves one encrypted copy of a value for each member of the reader nodes, and one for this host.
  - Writes only what changed; an unchanged run reports C(changed=false).
  - Read the value with the lookup C(waldman.anchor.anchor_facts).
  - Runs where ansible-playbook runs, which under Anchor is the host itself.
  - Credentials come from the standard AWS chain.
requirements:
  - boto3
options:
  name:
    description: The value's name, C([a-z0-9_]+).
    type: str
    required: true
  value:
    description: The value, up to 256 KB. Never logged.
    type: str
    required: true
  readers:
    description: Node paths whose members may read the value.
    type: list
    elements: str
    default: "[anchor_node]"
  table:
    description: The facts table. Default is the variable C(anchor_facts_table).
    type: str
  state_table:
    description: The state table, where public keys are read. Default is the variable C(anchor_state_table).
    type: str
  region:
    description: The AWS region of both tables. Default is the variable C(anchor_aws_region).
    type: str
  key:
    description: This host's private key. Default is the variable C(anchor_host_key).
    type: path
attributes:
  check_mode:
    support: full
"""

EXAMPLES = r"""
- waldman.anchor.anchor_facts:
    name: ceph_admin_pubkey
    value: "{{ pubkey.content | b64decode }}"
    readers:
      - home/production/ceph-mon
      - home/production/ceph-osd
"""

RETURN = r"""
readers:
  description: The hosts that hold a copy, this host included, each as C({host, id}).
  type: list
  elements: dict
  returned: always
skipped:
  description: Members without a public key, who get no copy, each as C({host, id}).
  type: list
  elements: dict
  returned: always
"""
