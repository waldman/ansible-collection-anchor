#
# test_anchor_facts.py — specs/02_anchor_facts.md
#
import base64
import hashlib
from unittest.mock import MagicMock

import boto3
import pytest
from ansible.errors import AnsibleError
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import action_loader
from ansible.template import Templar
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from moto import mock_aws

try:
    from ansible.template import trust_as_template  # ansible-core 2.19+
except ImportError:
    def trust_as_template(value):
        return value

STATE = "fleet-state"
FACTS = "fleet-state-facts"
REGION = "us-east-1"
MON = "home/production/ceph-mon"
OSD = "home/production/ceph-osd"
OTHER = "home/production/other"
NAME = "ceph_admin_pubkey"
VALUE = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample admin@mon-1"


def raw(public_key):
    return public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def fingerprint(public_raw):
    return hashlib.sha256(public_raw).hexdigest()[:16]


class Host:
    """A host as Anchor leaves it: a key file, and a record in the state table."""

    def __init__(self, fleet, hostname, node):
        self.fleet, self.hostname, self.node = fleet, hostname, node
        self.key_path = fleet.tmp / ("%s.key" % hostname)
        self.rekey()

    def rekey(self):
        """Replace the key file, as a rebuilt host would. publish() makes it public."""
        self.key = X25519PrivateKey.generate()
        self.key_path.write_bytes(self.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))

    @property
    def public(self):
        return raw(self.key.public_key())

    def publish(self, public_key=True):
        record = {
            "hostname": self.hostname, "node": self.node, "sha": "abc1234", "status": "success",
            "networking": {"ip": {"default": "10.0.1.15"}, "prefix": {"default": 24},
                           "network": {"default": "10.0.1.0/24"}},
        }
        if public_key:
            record["public_key"] = base64.b64encode(self.public).decode()
        self.fleet.state.put_item(Item=record)
        return self

    @property
    def vars(self):
        return {
            "inventory_hostname": self.hostname, "anchor_node": self.node,
            "anchor_facts_table": FACTS, "anchor_state_table": STATE,
            "anchor_aws_region": REGION, "anchor_host_key": str(self.key_path),
        }


class Fleet:
    def __init__(self, tmp, state, facts):
        self.tmp, self.state, self.facts = tmp, state, facts

    def host(self, hostname, node, public_key=True):
        return Host(self, hostname, node).publish(public_key)

    def items(self):
        return {(i["reader"], i["fact"]): i for i in self.facts.scan()["Items"]}

    def nonces(self):
        return {k: i["nonce"].value for k, i in self.items().items()}


@pytest.fixture
def fleet(monkeypatch, tmp_path):
    for var in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(var, "testing")
    for var in ("AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(var, raising=False)
    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name=REGION)
        state = dynamodb.create_table(
            TableName=STATE,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "hostname", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "hostname", "AttributeType": "S"},
                {"AttributeName": "node", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "node-index",
                "KeySchema": [
                    {"AttributeName": "node", "KeyType": "HASH"},
                    {"AttributeName": "hostname", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }],
        )
        facts = dynamodb.create_table(
            TableName=FACTS,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[
                {"AttributeName": "reader", "KeyType": "HASH"},
                {"AttributeName": "fact", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "reader", "AttributeType": "S"},
                {"AttributeName": "fact", "AttributeType": "S"},
            ],
        )
        yield Fleet(tmp_path, state, facts)


def save(host, check=False, variables=None, **args):
    """Run the module task on host, as Ansible would."""
    args.setdefault("name", NAME)
    args.setdefault("value", VALUE)
    task = MagicMock(args=args, check_mode=check, async_val=0, action="waldman.anchor.anchor_facts")
    loader = DataLoader()
    action = action_loader.get(
        "waldman.anchor.anchor_facts", task=task, connection=MagicMock(), play_context=MagicMock(),
        loader=loader, templar=Templar(loader=loader), shared_loader_obj=None)
    return action.run(task_vars=host.vars if variables is None else variables)


def saved(host, **args):
    result = save(host, **args)
    assert not result.get("failed"), result
    return result


def read(on, node, name=NAME, variables=None, **kwargs):
    """Call the lookup on the host on, as a template would."""
    expression = "{{ lookup('waldman.anchor.anchor_facts', _node, _name, **_kwargs) }}"
    variables = dict(on.vars if variables is None else variables, _node=node, _name=name, _kwargs=kwargs)
    return Templar(loader=DataLoader(), variables=variables).template(trust_as_template(expression))


# Saving and reading


def test_reader_gets_the_value(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    assert read(osd, MON) == {"mon-1": VALUE}
    assert read(osd, MON, host="mon-1") == VALUE


def test_each_saving_host_has_its_own_copy(fleet):
    mon1, mon2, osd = fleet.host("mon-1", MON), fleet.host("mon-2", MON), fleet.host("osd-1", OSD)
    saved(mon1, readers=[OSD], value="one")
    saved(mon2, readers=[OSD], value="two")
    assert read(osd, MON) == {"mon-1": "one", "mon-2": "two"}
    assert read(osd, MON, host="mon-2") == "two"


def test_readers_default_to_the_saving_hosts_node(fleet):
    mon1, mon2, osd = fleet.host("mon-1", MON), fleet.host("mon-2", MON), fleet.host("osd-1", OSD)
    assert saved(mon1)["readers"] == ["mon-1", "mon-2"]
    assert read(mon2, MON) == {"mon-1": VALUE}
    assert read(osd, MON) == {}


def test_saving_host_always_keeps_a_copy_for_itself(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    assert read(mon, MON, host="mon-1") == VALUE


def test_host_outside_readers_gets_nothing(fleet):
    mon, other = fleet.host("mon-1", MON), fleet.host("other-1", OTHER)
    fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    assert read(other, MON) == {}
    with pytest.raises(AnsibleError, match="no copy of %s from mon-1 for other-1 yet; "
                                           "it is written on mon-1's next run" % NAME):
        read(other, MON, host="mon-1")


def test_result_lists_readers_and_skipped_and_never_the_value(fleet):
    mon = fleet.host("mon-1", MON)
    fleet.host("osd-1", OSD)
    fleet.host("osd-2", OSD, public_key=False)
    result = saved(mon, readers=[OSD])
    assert result["changed"] is True
    assert result["readers"] == ["mon-1", "osd-1"]
    assert result["skipped"] == ["osd-2"]
    assert VALUE not in repr(result)
    assert "osd-2" not in {reader for reader, _ in fleet.items()}


def test_copies_follow_the_spec_layout_and_encryption(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    fact = "%s#%s#mon-1" % (MON, NAME)
    items = fleet.items()
    assert set(items) == {("mon-1", fact), ("osd-1", fact)}

    copy = items[("osd-1", fact)]
    assert len(copy["nonce"].value) == 12
    assert copy["saver_key"] == fingerprint(mon.public)
    assert copy["reader_key"] == fingerprint(osd.public)
    assert "readers" not in copy
    assert items[("mon-1", fact)]["readers"] == {
        "mon-1": fingerprint(mon.public), "osd-1": fingerprint(osd.public)}

    # Decrypt as the reader would, from the construction in the spec alone.
    shared = osd.key.exchange(X25519PublicKey.from_public_bytes(mon.public))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=b"anchor-facts v1" + mon.public + osd.public).derive(shared)
    aad = ("%s\n%s\nmon-1\nosd-1" % (MON, NAME)).encode()
    plain = ChaCha20Poly1305(key).decrypt(copy["nonce"].value, copy["ciphertext"].value, aad)
    assert plain.decode() == VALUE


# Writes only when something changed


def test_unchanged_save_writes_nothing(fleet):
    mon = fleet.host("mon-1", MON)
    fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    before = fleet.nonces()
    assert saved(mon, readers=[OSD])["changed"] is False
    assert fleet.nonces() == before


def test_new_value_rewrites_every_copy(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD], value="old")
    before = fleet.nonces()
    assert saved(mon, readers=[OSD], value="new")["changed"] is True
    after = fleet.nonces()
    assert set(after) == set(before)
    assert all(after[k] != before[k] for k in before)
    assert read(osd, MON) == {"mon-1": "new"}


def test_new_member_gets_a_copy_and_nothing_else_is_rewritten(fleet):
    mon = fleet.host("mon-1", MON)
    fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    before = fleet.nonces()
    osd2 = fleet.host("osd-2", OSD)
    assert saved(mon, readers=[OSD])["changed"] is True
    assert read(osd2, MON) == {"mon-1": VALUE}
    after = fleet.nonces()
    assert after[("osd-1", "%s#%s#mon-1" % (MON, NAME))] == before[("osd-1", "%s#%s#mon-1" % (MON, NAME))]


def test_reader_with_a_new_key_gets_a_new_copy_and_only_it(fleet):
    mon, osd1 = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    fleet.host("osd-2", OSD)
    saved(mon, readers=[OSD])
    before = fleet.nonces()
    osd1.rekey()
    osd1.publish()
    assert saved(mon, readers=[OSD])["changed"] is True
    assert read(osd1, MON) == {"mon-1": VALUE}
    after = fleet.nonces()
    fact = "%s#%s#mon-1" % (MON, NAME)
    assert after[("osd-1", fact)] != before[("osd-1", fact)]
    assert after[("osd-2", fact)] == before[("osd-2", fact)]


def test_host_that_left_loses_its_copy(fleet):
    mon = fleet.host("mon-1", MON)
    fleet.host("osd-1", OSD)
    fleet.host("osd-2", OSD)
    saved(mon, readers=[OSD])
    fleet.state.delete_item(Key={"hostname": "osd-2"})
    result = saved(mon, readers=[OSD])
    assert result["changed"] is True
    assert result["readers"] == ["mon-1", "osd-1"]
    assert {reader for reader, _ in fleet.items()} == {"mon-1", "osd-1"}


def test_host_moved_to_another_node_loses_its_copy(fleet):
    mon = fleet.host("mon-1", MON)
    fleet.host("osd-1", OSD)
    moved = fleet.host("osd-2", OSD)
    saved(mon, readers=[OSD])
    moved.node = OTHER
    moved.publish()
    assert saved(mon, readers=[OSD])["changed"] is True
    assert {reader for reader, _ in fleet.items()} == {"mon-1", "osd-1"}


def test_damaged_own_copy_rewrites_every_copy(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    before = fleet.nonces()
    own = {"reader": "mon-1", "fact": "%s#%s#mon-1" % (MON, NAME)}
    fleet.facts.update_item(Key=own, UpdateExpression="SET ciphertext = :c",
                            ExpressionAttributeValues={":c": b"garbage"})
    assert saved(mon, readers=[OSD])["changed"] is True
    after = fleet.nonces()
    assert all(after[k] != before[k] for k in before)
    assert read(osd, MON) == {"mon-1": VALUE}


def test_check_mode_reports_the_change_and_writes_nothing(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    assert save(mon, check=True, readers=[OSD])["changed"] is True
    assert fleet.items() == {}

    saved(mon, readers=[OSD], value="old")
    before = fleet.nonces()
    assert save(mon, check=True, readers=[OSD], value="old")["changed"] is False
    assert save(mon, check=True, readers=[OSD], value="new")["changed"] is True
    assert fleet.nonces() == before
    assert read(osd, MON) == {"mon-1": "old"}


# Which copies the lookup accepts


def test_copy_from_a_host_that_left_is_ignored(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    fleet.state.delete_item(Key={"hostname": "mon-1"})
    assert read(osd, MON) == {}
    with pytest.raises(AnsibleError, match="mon-1"):
        read(osd, MON, host="mon-1")


def test_copy_from_a_host_now_in_another_node_is_ignored(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    mon.node = OTHER
    mon.publish()
    assert read(osd, MON) == {}
    with pytest.raises(AnsibleError, match="mon-1"):
        read(osd, MON, host="mon-1")


def test_saving_host_with_a_new_key_fails_until_it_saves_again(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    mon.rekey()
    mon.publish()
    with pytest.raises(AnsibleError, match="mon-1's key changed"):
        read(osd, MON)
    saved(mon, readers=[OSD])
    assert read(osd, MON) == {"mon-1": VALUE}


def test_reader_with_a_new_key_fails_until_the_saving_host_saves_again(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    osd.rekey()
    with pytest.raises(AnsibleError, match="osd-1's key changed"):
        read(osd, MON, host="mon-1")
    osd.publish()
    saved(mon, readers=[OSD])
    assert read(osd, MON, host="mon-1") == VALUE


def test_damaged_copy_fails(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    copy = {"reader": "osd-1", "fact": "%s#%s#mon-1" % (MON, NAME)}
    item = fleet.facts.get_item(Key=copy)["Item"]
    damaged = bytes([item["ciphertext"].value[0] ^ 1]) + item["ciphertext"].value[1:]
    fleet.facts.update_item(Key=copy, UpdateExpression="SET ciphertext = :c",
                            ExpressionAttributeValues={":c": damaged})
    with pytest.raises(AnsibleError, match="damaged or forged"):
        read(osd, MON)


def test_copy_moved_to_another_value_fails(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    item = fleet.facts.get_item(Key={"reader": "osd-1", "fact": "%s#%s#mon-1" % (MON, NAME)})["Item"]
    item["fact"] = "%s#other_value#mon-1" % MON
    fleet.facts.put_item(Item=item)
    with pytest.raises(AnsibleError, match="damaged or forged"):
        read(osd, MON, "other_value")


def test_copy_forged_by_another_host_fails(fleet):
    mon, osd, other = fleet.host("mon-1", MON), fleet.host("osd-1", OSD), fleet.host("other-1", OTHER)
    # other-1 can write the facts table, so it writes a copy that claims to be from mon-1.
    shared = other.key.exchange(X25519PublicKey.from_public_bytes(osd.public))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=b"anchor-facts v1" + mon.public + osd.public).derive(shared)
    aad = ("%s\n%s\nmon-1\nosd-1" % (MON, NAME)).encode()
    nonce = b"\0" * 12
    fleet.facts.put_item(Item={
        "reader": "osd-1", "fact": "%s#%s#mon-1" % (MON, NAME), "nonce": nonce,
        "ciphertext": ChaCha20Poly1305(key).encrypt(nonce, b"forged", aad),
        "saver_key": fingerprint(mon.public), "reader_key": fingerprint(osd.public),
    })
    with pytest.raises(AnsibleError, match="damaged or forged"):
        read(osd, MON)


# Options and errors


@pytest.mark.parametrize("name", ["Upper", "with-dash", "with#hash", ""])
def test_invalid_name_fails(fleet, name):
    result = save(fleet.host("mon-1", MON), name=name)
    assert result["failed"] is True
    assert "name" in result["msg"]


def test_value_up_to_256_kb(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD], value="x" * 256 * 1024)
    assert read(osd, MON, host="mon-1") == "x" * 256 * 1024
    result = save(mon, readers=[OSD], value="x" * (256 * 1024 + 1))
    assert result["failed"] is True
    assert "256 KB" in result["msg"]


@pytest.mark.parametrize("missing", [
    "anchor_facts_table", "anchor_state_table", "anchor_aws_region", "anchor_host_key", "anchor_node"])
def test_save_without_a_variable_fails_and_names_it(fleet, missing):
    mon = fleet.host("mon-1", MON)
    variables = {k: v for k, v in mon.vars.items() if k != missing}
    result = save(mon, variables=variables)
    assert result["failed"] is True
    assert missing in result["msg"]
    assert fleet.items() == {}


@pytest.mark.parametrize("missing", [
    "anchor_facts_table", "anchor_state_table", "anchor_aws_region", "anchor_host_key"])
def test_lookup_without_a_variable_fails_and_names_it(fleet, missing):
    osd = fleet.host("osd-1", OSD)
    variables = {k: v for k, v in osd.vars.items() if k != missing}
    with pytest.raises(AnsibleError, match=missing):
        read(osd, MON, variables=variables)


def test_options_replace_the_variables(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    keep = ("inventory_hostname", "anchor_node")
    options = {"table": FACTS, "state_table": STATE, "region": REGION}
    saved(mon, variables={k: mon.vars[k] for k in keep}, readers=[OSD], key=str(mon.key_path), **options)
    assert read(osd, MON, variables={k: osd.vars[k] for k in keep}, key=str(osd.key_path), **options) == \
        {"mon-1": VALUE}


def test_aws_error_fails_and_names_the_table(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    result = save(mon, readers=[OSD], table="no-such-table")
    assert result["failed"] is True
    assert "no-such-table" in result["msg"]
    with pytest.raises(AnsibleError, match="no-such-table"):
        read(osd, MON, table="no-such-table")


def test_invalid_host_key_fails(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    for host in (mon, osd):
        host.key_path.write_text("not a key\n")
    result = save(mon, readers=[OSD])
    assert result["failed"] is True
    assert str(mon.key_path) in result["msg"]
    with pytest.raises(AnsibleError, match=str(osd.key_path)):
        read(osd, MON)


def test_lookup_needs_a_node_and_a_name(fleet):
    osd = fleet.host("osd-1", OSD)
    expression = "{{ lookup('waldman.anchor.anchor_facts', 'home/production/ceph-mon') }}"
    with pytest.raises(AnsibleError, match="node and a value name"):
        Templar(loader=DataLoader(), variables=osd.vars).template(trust_as_template(expression))


# Scale


def test_more_readers_than_one_write_batch(fleet):
    mon = fleet.host("mon-1", MON)
    osds = [fleet.host("osd-%02d" % i, OSD) for i in range(30)]
    assert len(saved(mon, readers=[OSD])["readers"]) == 31
    assert len(fleet.items()) == 31
    assert read(osds[-1], MON, host="mon-1") == VALUE


def test_lookup_reads_every_page(fleet):
    # A DynamoDB page holds at most 1 MB; this is about 1.25 MB.
    osd = fleet.host("osd-1", OSD)
    for i in range(5):
        saved(fleet.host("mon-%d" % i, MON), readers=[OSD], value=str(i) * 250 * 1024)
    assert sorted(read(osd, MON)) == ["mon-%d" % i for i in range(5)]
