#
# anchor_facts.py — reads the copies other hosts saved for this one (specs/02_anchor_facts.md)
#
DOCUMENTATION = r"""
name: anchor_facts
author: waldman (@waldman)
short_description: A value other hosts saved for this one, decrypted
description:
  - Returns the copies of a value that members of a node saved for this host with the module
    C(waldman.anchor.anchor_facts), as a list of C({host, id, value}), oldest saving host first.
  - With C(host), returns the value saved by that host, and fails when there is none yet.
  - C(host) is a hostname, or an id or a prefix of one (7 characters or more). It fails when it
    matches several members of the node, which happens when they share a hostname; pass an id then.
  - A copy counts only if its saving host is in the state table and in the node.
  - Credentials come from the standard AWS chain.
requirements:
  - boto3
options:
  _terms:
    description: The node of the saving hosts, then the value's name.
    required: true
  host:
    description: Return only the value saved by this host, a hostname or an id.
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
    keys: "{{ lookup('waldman.anchor.anchor_facts', 'home/production/ceph-mon', 'ceph_admin_pubkey')
              | map(attribute='value') }}"
  no_log: true

- ansible.builtin.set_fact:
    key: "{{ lookup('waldman.anchor.anchor_facts', 'home/production/ceph-mon', 'ceph_admin_pubkey',
                    host='mon-1.example.com') }}"
  no_log: true

# The value of the node's oldest member, named by id: works when hostnames repeat.
- ansible.builtin.set_fact:
    cluster_id: "{{ lookup('waldman.anchor.anchor_facts', anchor_node, 'cluster_id',
                           host=(lookup('waldman.anchor.anchor_hosts', anchor_node) | first).id) }}"
  no_log: true
"""

RETURN = r"""
_raw:
  description: A list of C({host, id, value}), or with C(host) the value.
  type: raw
"""

from ansible.errors import AnsibleLookupError
from ansible.plugins.lookup import LookupBase
from ansible_collections.waldman.anchor.plugins.lookup.anchor_hosts import members
from ansible_collections.waldman.anchor.plugins.plugin_utils.anchor_facts import (
    FactsError, aws, load_key, public_bytes, unseal)
from ansible_collections.waldman.anchor.plugins.plugin_utils.anchor_identity import (
    describe, host_id, matches, oldest_first, verified_key)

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
        # This host is named by its id (Anchor spec 13); the hostname is for messages.
        me = host_id(public_bytes(key))
        me_named = "%s (%s)" % (variables["inventory_hostname"], me[:7])

        dynamodb = boto3.resource("dynamodb", region_name=region)
        facts = dynamodb.Table(table)
        prefix = "%s#%s#" % (node, name)

        if host:
            with aws(state_table, region):
                found = sorted(matches(host, members(dynamodb.Table(state_table), node)), key=oldest_first)
            if len(found) > 1:
                raise FactsError("host=%s matches %d members of %s: %s; pass the id of one"
                                 % (host, len(found), node, describe(found)))
            if not found:
                raise FactsError("host=%s is not a member of %s; its copy of %s is ignored" % (host, node, name))
            saver = found[0]
            saver_named = describe([saver])
            with aws(table, region):
                item = facts.get_item(Key={"reader": me, "fact": prefix + saver["id"]}).get("Item")
            if not item:
                raise FactsError("no copy of %s from %s for %s yet; it is written on %s's next run"
                                 % (name, saver_named, me_named, saver["hostname"]))
            return unseal(key, verified_key(saver), node, name, saver["id"], me, item,
                          "%s from %s for %s" % (name, saver_named, me_named))

        with aws(table, region):
            savers = {item["fact"][len(prefix):]: item for item in copies(facts, me, prefix)}
        with aws(state_table, region):
            records = state_records(dynamodb, state_table, sorted(savers))

        values = []
        for record in sorted(records.values(), key=oldest_first):
            public = verified_key(record)
            if record.get("node") != node or public is None:
                continue  # left the node, or not what it claims to be
            about = "%s from %s for %s" % (name, describe([record]), me_named)
            value = unseal(key, public, node, name, record["id"], me, savers[record["id"]], about)
            values.append({"host": record["hostname"], "id": record["id"], "value": value})
        return values


def copies(table, reader, prefix):
    """Yield every copy for reader whose fact begins with prefix, across result pages."""
    args = {"KeyConditionExpression": Key("reader").eq(reader) & Key("fact").begins_with(prefix)}
    while True:
        page = table.query(**args)
        yield from page["Items"]
        if "LastEvaluatedKey" not in page:
            return
        args["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def state_records(dynamodb, table, ids):
    """The state records of ids, by id; BatchGetItem takes 100 keys at a time."""
    found = {}
    for start in range(0, len(ids), 100):
        request = {table: {
            "Keys": [{"id": i} for i in ids[start:start + 100]],
            "ProjectionExpression": "id, hostname, #node, public_key, first_run_time",
            "ExpressionAttributeNames": {"#node": "node"},
        }}
        while request:
            page = dynamodb.batch_get_item(RequestItems=request)
            for record in page["Responses"].get(table, []):
                found[record["id"]] = record
            request = page.get("UnprocessedKeys")
    return found
