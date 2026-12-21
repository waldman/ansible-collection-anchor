#
# anchor_facts.py — saves a value, one encrypted copy per reader (specs/02_anchor_facts.md)
#
# An action plugin: it runs where ansible-playbook runs, which under Anchor is
# the host itself, with the Python that has boto3 and cryptography.
#
import re

from ansible.errors import AnsibleActionFail
from ansible.plugins.action import ActionBase
from ansible_collections.waldman.anchor.plugins.lookup.anchor_hosts import query
from ansible_collections.waldman.anchor.plugins.plugin_utils.anchor_facts import (
    FactsError, aws, fact_key, fingerprint, load_key, public_bytes, published_key, seal, unseal)

try:
    import boto3
except ImportError:
    boto3 = None

NAME = re.compile(r"[a-z0-9_]+")
MAX_VALUE = 256 * 1024

ARGUMENT_SPEC = {
    "name": {"type": "str", "required": True},
    "value": {"type": "str", "required": True, "no_log": True},
    "readers": {"type": "list", "elements": "str"},
    "table": {"type": "str"},
    "state_table": {"type": "str"},
    "region": {"type": "str"},
    "key": {"type": "path"},
}

# Options that default to a variable Anchor passes.
VARIABLES = {
    "table": "anchor_facts_table",
    "state_table": "anchor_state_table",
    "region": "anchor_aws_region",
    "key": "anchor_host_key",
}


class ActionModule(ActionBase):
    TRANSFERS_FILES = False
    _supports_check_mode = True

    def run(self, tmp=None, task_vars=None):
        result = super().run(tmp, task_vars)
        try:
            result.update(self._save(task_vars or {}))
        except AnsibleActionFail as e:
            result.update(e.result)
        except FactsError as e:
            result.update(failed=True, msg="anchor_facts: %s" % e)
        return result

    def _variable(self, task_vars, name, option=None):
        if not task_vars.get(name):
            if option:
                raise FactsError("needs '%s', or the variable %s" % (option, name))
            raise FactsError("needs the variable %s" % name)
        return self._templar.template(task_vars[name])

    def _save(self, task_vars):
        if boto3 is None:
            raise FactsError("needs the Python library boto3")
        _, args = self.validate_argument_spec(ARGUMENT_SPEC)
        for option, variable in VARIABLES.items():
            args[option] = args[option] or self._variable(task_vars, variable, option)
        name, value, region = args["name"], args["value"], args["region"]
        if not NAME.fullmatch(name):
            raise FactsError("name %r is not [a-z0-9_]+" % name)
        if len(value.encode()) > MAX_VALUE:
            raise FactsError("the value of %s is over 256 KB" % name)
        node = self._variable(task_vars, "anchor_node")
        me = task_vars["inventory_hostname"]
        readers = [node] if args["readers"] is None else args["readers"]

        key = load_key(args["key"])
        my_public = public_bytes(key)
        dynamodb = boto3.resource("dynamodb", region_name=region)
        facts = dynamodb.Table(args["table"])
        fact = fact_key(node, name, me)

        # 1. What is stored: the value and the readers map, from the own copy.
        stored, stored_readers = None, {}
        with aws(args["table"], region):
            own = facts.get_item(Key={"reader": me, "fact": fact}).get("Item")
        if own:
            try:
                stored = unseal(key, my_public, node, name, me, me, own)
                stored_readers = dict(own.get("readers", {}))
            except FactsError:
                pass  # rewritten below, as if missing

        # 2. The members of readers, plus this host.
        members = {}
        with aws(args["state_table"], region):
            state = dynamodb.Table(args["state_table"])
            for reader_node in readers:
                for record in query(state, reader_node):
                    if "networking" in record:  # as anchor_hosts returns them
                        members[record["hostname"]] = published_key(record)
        members[me] = my_public
        keys = {host: public for host, public in members.items() if public}
        wanted = {host: fingerprint(public) for host, public in keys.items()}
        skipped = sorted(host for host, public in members.items() if not public)

        result = {"changed": stored != value or stored_readers != wanted,
                  "readers": sorted(wanted), "skipped": skipped}
        if not result["changed"] or self._task.check_mode:
            return result

        # 3. Write the copies that changed. 4. Delete those of hosts that left.
        if stored != value:
            writes = [host for host in keys if host != me]
        else:
            writes = [host for host in keys if host != me and stored_readers.get(host) != wanted[host]]
        deletes = [host for host in stored_readers if host not in wanted]
        with aws(args["table"], region):
            with facts.batch_writer() as batch:
                for host in writes:
                    batch.put_item(Item=seal(key, keys[host], node, name, me, host, value))
                for host in deletes:
                    batch.delete_item(Key={"reader": host, "fact": fact})
            # 5. The own copy last: a run that stops halfway is redone on the next.
            item = seal(key, my_public, node, name, me, me, value)
            item["readers"] = wanted
            facts.put_item(Item=item)
        return result
