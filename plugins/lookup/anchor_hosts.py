#
# anchor_hosts.py
#
DOCUMENTATION = r"""
name: anchor_hosts
author: waldman (@waldman)
short_description: The hosts of an Anchor node, with their IPs
description:
  - Reads the records that Anchor daemons publish to DynamoDB and returns the hosts
    of one or more nodes as a single list, sorted by hostname.
  - Every host in the table is returned; the plugin does not judge whether it is alive.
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
"""

RETURN = r"""
_raw:
  description: One list of hosts, each with C(hostname), C(node) and C(networking).
  type: list
  elements: list
"""

from ansible.errors import AnsibleLookupError
from ansible.plugins.lookup import LookupBase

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
                for record in query(dynamodb, node):
                    if "networking" in record:
                        hosts[record["hostname"]] = host(record)
        except (BotoCoreError, ClientError) as e:
            raise AnsibleLookupError("anchor_hosts cannot read table %s in %s: %s" % (table, region, e))

        # One element holding the whole list: Ansible unwraps one-element results.
        return [[hosts[name] for name in sorted(hosts)]]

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


def host(record):
    net = record["networking"]
    return {
        "hostname": record["hostname"],
        "node": record["node"],
        "networking": {
            "ip": net["ip"],
            "prefix": {name: int(bits) for name, bits in net["prefix"].items()},  # boto3 gives Decimal
            "network": net["network"],
        },
    }
