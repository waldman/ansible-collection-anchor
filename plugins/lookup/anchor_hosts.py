#
# anchor_hosts.py
#
DOCUMENTATION = r"""
name: anchor_hosts
author: waldman (@waldman)
short_description: The hosts of an Anchor node, with their IPs
description:
  - Reads the records that Anchor daemons publish to DynamoDB and returns the hosts
    of one or more nodes as a single list, oldest first (by C(first_run_time), then C(id)).
  - Hosts are told apart by C(id), the hash of their public key; several may share a hostname.
  - Every host in the table is returned; the plugin does not judge whether it is alive.
  - A record whose C(id) is not the hash of its C(public_key) is skipped with a warning.
  - Credentials come from the standard AWS chain.
requirements:
  - boto3
options:
  _terms:
    description: One or more node paths, for example C(home/production/zookeeper).
    required: true
  table:
    description: The DynamoDB table the daemons write to.
    type: str
    vars:
      - name: anchor_state_table
  region:
    description: The AWS region of the table.
    type: str
    vars:
      - name: anchor_aws_region
"""

EXAMPLES = r"""
- ansible.builtin.set_fact:
    zk_members: "{{ lookup('waldman.anchor.anchor_hosts', 'home/production/zookeeper') }}"

# The node's oldest member; compare ids, never hostnames.
- ansible.builtin.set_fact:
    first: "{{ lookup('waldman.anchor.anchor_hosts', anchor_node) | first }}"
- ansible.builtin.debug:
    msg: this host is first
  when: first.id == anchor_id
"""

RETURN = r"""
_raw:
  description: One list of hosts, each with C(hostname), C(id), C(first_run_time), C(node) and C(networking).
  type: list
  elements: list
"""

from ansible.errors import AnsibleLookupError
from ansible.plugins.lookup import LookupBase
from ansible.utils.display import Display
from ansible_collections.waldman.anchor.plugins.plugin_utils.anchor_identity import oldest_first, verified_key

try:
    import boto3
    from boto3.dynamodb.conditions import Key
    from botocore.exceptions import BotoCoreError, ClientError
except ImportError:
    boto3 = None


class LookupModule(LookupBase):
    def run(self, terms, variables=None, **kwargs):
        if boto3 is None:
            raise AnsibleLookupError("anchor_hosts needs the Python library boto3")
        self.set_options(var_options=variables, direct=kwargs)
        table = self._required("table", "anchor_state_table")
        region = self._required("region", "anchor_aws_region")
        if not terms:
            raise AnsibleLookupError("anchor_hosts needs at least one node")

        hosts = {}
        try:
            dynamodb = boto3.resource("dynamodb", region_name=region).Table(table)
            for node in terms:
                for record in members(dynamodb, node):
                    hosts[record["id"]] = record
        except (BotoCoreError, ClientError) as e:
            raise AnsibleLookupError("anchor_hosts cannot read table %s in %s: %s" % (table, region, e))

        # One element holding the whole list: Ansible unwraps one-element results.
        return [[host(r) for r in sorted(hosts.values(), key=oldest_first)]]

    def _required(self, option, variable):
        value = self.get_option(option)
        if not value:
            raise AnsibleLookupError("anchor_hosts needs '%s', or the variable %s" % (option, variable))
        return value


def query(table, node):
    """Yield every record of node, across result pages."""
    args = {"IndexName": "node-index", "KeyConditionExpression": Key("node").eq(node)}
    while True:
        page = table.query(**args)
        yield from page["Items"]
        if "LastEvaluatedKey" not in page:
            return
        args["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def members(table, node):
    """Yield the records of node's members: those with networking, whose id is
    the hash of their public key. Others are skipped with a warning."""
    for record in query(table, node):
        if "networking" not in record:
            continue
        if verified_key(record) is None:
            Display().warning("anchor_hosts: skipping the record of %s in %s: its id %s is not the "
                              "hash of its public_key" % (record.get("hostname"), node, record.get("id")))
            continue
        yield record


def host(record):
    net = record["networking"]
    return {
        "hostname": record["hostname"],
        "id": record["id"],
        "first_run_time": record.get("first_run_time"),
        "node": record["node"],
        "networking": {
            "ip": net["ip"],
            "prefix": {name: int(bits) for name, bits in net["prefix"].items()},  # boto3 gives Decimal
            "network": net["network"],
        },
    }
