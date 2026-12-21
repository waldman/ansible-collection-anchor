#
# anchor_facts.py — reads the copies other hosts saved for this one (specs/02_anchor_facts.md)
#
DOCUMENTATION = r"""
name: anchor_facts
author: waldman (@waldman)
short_description: A value other hosts saved for this one, decrypted
description:
  - Returns the copies of a value that members of a node saved for this host with the module
    C(waldman.anchor.anchor_facts), as a dict from saving hostname to value.
  - With C(host), returns the value saved by that host, and fails when there is none yet.
  - A copy counts only if its saving host is in the state table, in the node, with the key the copy was made with.
  - Credentials come from the standard AWS chain.
requirements:
  - boto3
options:
  _terms:
    description: The node of the saving hosts, then the value's name.
    required: true
  host:
    description: Return only the value saved by this host.
    type: str
  table:
    description: The facts table.
    type: str
    vars:
      - name: anchor_facts_table
  state_table:
    description: The state table, where the saving hosts' public keys are read.
    type: str
    vars:
      - name: anchor_state_table
  region:
    description: The AWS region of both tables.
    type: str
    vars:
      - name: anchor_aws_region
  key:
    description: This host's private key.
    type: path
    vars:
      - name: anchor_host_key
"""

EXAMPLES = r"""
- ansible.builtin.set_fact:
    keys: "{{ lookup('waldman.anchor.anchor_facts', 'home/production/ceph-mon', 'ceph_admin_pubkey') }}"
  no_log: true

- ansible.builtin.set_fact:
    key: "{{ lookup('waldman.anchor.anchor_facts', 'home/production/ceph-mon', 'ceph_admin_pubkey',
                    host='mon-1.example.com') }}"
  no_log: true
"""

RETURN = r"""
_raw:
  description: Saving hostname to value, or with C(host) the value.
  type: raw
"""

from ansible.errors import AnsibleLookupError
from ansible.plugins.lookup import LookupBase
from ansible_collections.waldman.anchor.plugins.plugin_utils.anchor_facts import (
    FactsError, aws, load_key, published_key, unseal)

try:
    import boto3
    from boto3.dynamodb.conditions import Key
except ImportError:
    boto3 = None


class LookupModule(LookupBase):
    def run(self, terms, variables=None, **kwargs):
        self.set_options(var_options=variables, direct=kwargs)
        try:
            # One element: Ansible unwraps one-element results.
            return [self._read(terms, variables or {})]
        except FactsError as e:
            raise AnsibleLookupError("anchor_facts: %s" % e)

    def _required(self, option, variable):
        value = self.get_option(option)
        if not value:
            raise FactsError("needs '%s', or the variable %s" % (option, variable))
        return value

    def _read(self, terms, variables):
        if boto3 is None:
            raise FactsError("needs the Python library boto3")
        if len(terms) != 2:
            raise FactsError("needs a node and a value name")
        node, name = terms
        table = self._required("table", "anchor_facts_table")
        state_table = self._required("state_table", "anchor_state_table")
        region = self._required("region", "anchor_aws_region")
        key = load_key(self._required("key", "anchor_host_key"))
        host = self.get_option("host")
        me = variables["inventory_hostname"]

        dynamodb = boto3.resource("dynamodb", region_name=region)
        prefix = "%s#%s#" % (node, name)
        with aws(table, region):
            facts = dynamodb.Table(table)
            if host:
                item = facts.get_item(Key={"reader": me, "fact": prefix + host}).get("Item")
                items = [item] if item else []
            else:
                items = list(copies(facts, me, prefix))
        savers = {item["fact"][len(prefix):]: item for item in items}
        with aws(state_table, region):
            records = state_records(dynamodb, state_table, sorted(savers))

        values = {}
        for saver, item in sorted(savers.items()):
            record = records.get(saver)
            if record is None or record.get("node") != node:
                if host:
                    raise FactsError("%s is not in %s; its copy of %s is ignored" % (saver, node, name))
                continue
            values[saver] = unseal(key, published_key(record), node, name, saver, me, item)
        if not host:
            return values
        if host not in values:
            raise FactsError("no copy of %s from %s for %s yet; it is written on %s's next run"
                             % (name, host, me, host))
        return values[host]


def copies(table, reader, prefix):
    """Yield every copy for reader whose fact begins with prefix, across result pages."""
    args = {"KeyConditionExpression": Key("reader").eq(reader) & Key("fact").begins_with(prefix)}
    while True:
        page = table.query(**args)
        yield from page["Items"]
        if "LastEvaluatedKey" not in page:
            return
        args["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def state_records(dynamodb, table, hostnames):
    """The state records of hostnames, by hostname; BatchGetItem takes 100 keys at a time."""
    found = {}
    for start in range(0, len(hostnames), 100):
        request = {table: {
            "Keys": [{"hostname": h} for h in hostnames[start:start + 100]],
            "ProjectionExpression": "hostname, #node, public_key",
            "ExpressionAttributeNames": {"#node": "node"},
        }}
        while request:
            page = dynamodb.batch_get_item(RequestItems=request)
            for record in page["Responses"].get(table, []):
                found[record["hostname"]] = record
            request = page.get("UnprocessedKeys")
    return found
