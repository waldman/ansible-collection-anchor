#
# anchor_facts.py — saves a value, one encrypted copy per reader (specs/02_anchor_facts.md)
#
# An action plugin: it runs where ansible-playbook runs, which under Anchor is
# the host itself, with the Python that has boto3 and cryptography.
#
import re

from ansible.errors import AnsibleActionFail
from ansible.plugins.action import ActionBase
from ansible.utils.display import Display
from ansible_collections.waldman.anchor.plugins.lookup.anchor_hosts import query
from ansible_collections.waldman.anchor.plugins.plugin_utils.anchor_facts import (
    FactsError, aws, fact_key, load_key, public_bytes, seal, unseal)
from ansible_collections.waldman.anchor.plugins.plugin_utils.anchor_identity import host_id, verified_key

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
        readers = [node] if args["readers"] is None else args["readers"]

        # This host is the one whose key is used, named by its id (Anchor spec 13).
        key = load_key(args["key"])
        my_public = public_bytes(key)
        me = host_id(my_public)
        dynamodb = boto3.resource("dynamodb", region_name=region)
        facts = dynamodb.Table(args["table"])
        fact = fact_key(node, name, me)
        about = "%s from %s" % (name, task_vars["inventory_hostname"])

        # 1. What is stored: the value and the readers map (id -> hostname), from the own copy.
        stored, stored_readers = None, {}
        with aws(args["table"], region):
            own = facts.get_item(Key={"reader": me, "fact": fact}).get("Item")
        if own:
            try:
                stored = unseal(key, my_public, node, name, me, me, own, about)
                stored_readers = dict(own.get("readers", {}))
            except FactsError:
                pass  # rewritten below, as if missing

        # 2. The members of readers (as anchor_hosts returns them), plus this host.
        members, skipped = {}, {}
        with aws(args["state_table"], region):
            state = dynamodb.Table(args["state_table"])
            for reader_node in readers:
                for record in query(state, reader_node):
                    if "networking" not in record:
                        continue
                    if "public_key" not in record:
                        skipped[record["id"]] = record["hostname"]
                        continue
                    public = verified_key(record)
                    if public is None:
                        Display().warning("anchor_facts: no copy for %s (%s): its id is not the hash of "
                                          "its public_key" % (record.get("hostname"), record.get("id")))
                        continue
                    members[record["id"]] = (record["hostname"], public)
        members.setdefault(me, (task_vars["inventory_hostname"], my_public))
        wanted = {i: hostname for i, (hostname, _) in members.items()}

        result = {"changed": stored != value or stored_readers != wanted,
                  "readers": listed(wanted), "skipped": listed(skipped)}
        if not result["changed"] or self._task.check_mode:
            return result

        # 3. Write the copies that changed. 4. Delete those of hosts that left.
        # A renamed reader changes only the map, in the own copy.
        if stored != value:
            writes = [i for i in members if i != me]
        else:
            writes = [i for i in members if i != me and i not in stored_readers]
        deletes = [i for i in stored_readers if i not in wanted]
        with aws(args["table"], region):
            with facts.batch_writer() as batch:
                for i in writes:
                    batch.put_item(Item=seal(key, members[i][1], node, name, me, i, value))
                for i in deletes:
                    batch.delete_item(Key={"reader": i, "fact": fact})
            # 5. The own copy last: a run that stops halfway is redone on the next.
            item = seal(key, my_public, node, name, me, me, value)
            item["readers"] = wanted
            facts.put_item(Item=item)
        return result


def listed(hosts):
    """[{host, id}] from id -> hostname, sorted by hostname, then id."""
    return [{"host": h, "id": i} for i, h in sorted(hosts.items(), key=lambda e: (e[1], e[0]))]
