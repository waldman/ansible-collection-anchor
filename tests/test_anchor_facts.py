#
# test_anchor_facts.py — specs/02_anchor_facts.md
#
import base64
import hashlib
import itertools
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


def host_id(public_raw):
    return hashlib.sha256(public_raw).hexdigest()


_clock = itertools.count()


class Host:
    """A host as Anchor leaves it: a key file, and a record in the state table."""

    def __init__(self, fleet, hostname, node):
        self.fleet, self.hostname, self.node = fleet, hostname, node
        self.key_path = fleet.tmp / ("%s-%d.key" % (hostname, next(_clock)))
        self.rekey()

    def rekey(self):
        """Replace the key file, as a rebuilt host would. publish() makes it public, as
        a new record: a new id, with a later first run."""
        self.key = X25519PrivateKey.generate()
        self.first_run_time = "2026-01-01T00:%02d:%02dZ" % divmod(next(_clock) % 3600, 60)
        self.key_path.write_bytes(self.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))

    @property
    def public(self):
        return raw(self.key.public_key())

    @property
    def id(self):
        return host_id(self.public)

    @property
    def short(self):
        return self.id[:7]

    def entry(self, value=VALUE):
        """What the lookup returns for a copy this host saved."""
        return {"host": self.hostname, "id": self.id, "value": value}

    def publish(self, public_key=True):
        """Write its record; a rekeyed host writes a new record, under its new id."""
        record = {
            "id": self.id, "hostname": self.hostname, "node": self.node,
            "first_run_time": self.first_run_time, "sha": "abc1234", "status": "success",
            "networking": {"ip": {"default": "10.0.1.15"}, "prefix": {"default": 24},
                           "network": {"default": "10.0.1.0/24"}},
        }
        if public_key:
            record["public_key"] = base64.b64encode(self.public).decode()
        self.fleet.state.put_item(Item=record)
        return self

    def leave(self):
        """Its record leaves the state table (TTL, or anchor forget)."""
        self.fleet.state.delete_item(Key={"id": self.id})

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

    def fact(self, saver, name=NAME, node=MON):
        return "%s#%s#%s" % (node, name, saver.id)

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
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "id", "AttributeType": "S"},
                {"AttributeName": "node", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "node-index",
                "KeySchema": [
                    {"AttributeName": "node", "KeyType": "HASH"},
                    {"AttributeName": "id", "KeyType": "RANGE"},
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
    assert read(osd, MON) == [mon.entry()]
    assert read(osd, MON, host="mon-1") == VALUE


@pytest.mark.parametrize("reference", ["hostname", "full id", "short id", "longer prefix"])
def test_host_takes_a_hostname_or_an_id(fleet, reference):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    ref = {"hostname": "mon-1", "full id": mon.id, "short id": mon.short, "longer prefix": mon.id[:20]}
    assert read(osd, MON, host=ref[reference]) == VALUE


def test_each_saving_host_has_its_own_copy_oldest_first(fleet):
    mon1, mon2, osd = fleet.host("mon-1", MON), fleet.host("mon-2", MON), fleet.host("osd-1", OSD)
    saved(mon2, readers=[OSD], value="two")
    saved(mon1, readers=[OSD], value="one")
    assert read(osd, MON) == [mon1.entry("one"), mon2.entry("two")]
    assert read(osd, MON, host="mon-2") == "two"


def test_readers_default_to_the_saving_hosts_node(fleet):
    mon1, mon2, osd = fleet.host("mon-1", MON), fleet.host("mon-2", MON), fleet.host("osd-1", OSD)
    assert saved(mon1)["readers"] == [{"host": "mon-1", "id": mon1.id}, {"host": "mon-2", "id": mon2.id}]
    assert read(mon2, MON) == [mon1.entry()]
    assert read(osd, MON) == []


def test_saving_host_always_keeps_a_copy_for_itself(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    assert read(mon, MON, host="mon-1") == VALUE


def test_saving_host_is_found_by_its_key_not_its_inventory_hostname(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD], variables=dict(mon.vars, inventory_hostname="localhost"))
    assert read(osd, MON) == [mon.entry()]


def test_host_outside_readers_gets_nothing(fleet):
    mon, other = fleet.host("mon-1", MON), fleet.host("other-1", OTHER)
    fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    assert read(other, MON) == []
    with pytest.raises(AnsibleError, match=r"no copy of %s from mon-1 \(%s\) for other-1 \(%s\) yet; "
                                           r"it is written on mon-1's next run" % (NAME, mon.short, other.short)):
        read(other, MON, host="mon-1")


def test_result_lists_readers_and_skipped_and_never_the_value(fleet):
    mon = fleet.host("mon-1", MON)
    osd1 = fleet.host("osd-1", OSD)
    osd2 = fleet.host("osd-2", OSD, public_key=False)
    result = saved(mon, readers=[OSD])
    assert result["changed"] is True
    assert result["readers"] == [{"host": "mon-1", "id": mon.id}, {"host": "osd-1", "id": osd1.id}]
    assert result["skipped"] == [{"host": "osd-2", "id": osd2.id}]
    assert VALUE not in repr(result)
    assert osd2.id not in {reader for reader, _ in fleet.items()}


def test_copies_follow_the_spec_layout_and_encryption(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    fact = "%s#%s#%s" % (MON, NAME, mon.id)
    items = fleet.items()
    assert set(items) == {(mon.id, fact), (osd.id, fact)}

    copy = items[(osd.id, fact)]
    assert len(copy["nonce"].value) == 12
    assert set(copy) == {"reader", "fact", "nonce", "ciphertext"}
    assert items[(mon.id, fact)]["readers"] == {mon.id: "mon-1", osd.id: "osd-1"}

    # Decrypt as the reader would, from the construction in the spec alone.
    shared = osd.key.exchange(X25519PublicKey.from_public_bytes(mon.public))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=b"anchor-facts v1" + mon.public + osd.public).derive(shared)
    aad = ("%s\n%s\n%s\n%s" % (MON, NAME, mon.id, osd.id)).encode()
    plain = ChaCha20Poly1305(key).decrypt(copy["nonce"].value, copy["ciphertext"].value, aad)
    assert plain.decode() == VALUE


# Hosts with the same hostname


def test_savers_with_the_same_hostname_keep_separate_copies(fleet):
    web1, web2, osd = fleet.host("web", MON), fleet.host("web", MON), fleet.host("osd-1", OSD)
    saved(web1, readers=[OSD], value="one")
    saved(web2, readers=[OSD], value="two")
    assert read(osd, MON) == [web1.entry("one"), web2.entry("two")]
    assert read(osd, MON, host=web2.id) == "two"
    assert read(osd, MON, host=web1.short) == "one"


def test_host_naming_several_members_fails_and_lists_them(fleet):
    web1, web2, osd = fleet.host("web", MON), fleet.host("web", MON), fleet.host("osd-1", OSD)
    saved(web1, readers=[OSD])
    with pytest.raises(AnsibleError, match=r"host=web matches 2 members of %s: web \(%s\), web \(%s\)"
                                           % (MON, web1.id[:7], web2.id[:7])):
        read(osd, MON, host="web")


def test_readers_with_the_same_hostname_each_get_a_copy(fleet):
    mon, web1, web2 = fleet.host("mon-1", MON), fleet.host("web", OSD), fleet.host("web", OSD)
    result = saved(mon, readers=[OSD])
    assert {r["id"] for r in result["readers"]} == {mon.id, web1.id, web2.id}
    assert read(web1, MON) == [mon.entry()]
    assert read(web2, MON) == [mon.entry()]


def test_a_six_character_prefix_is_a_hostname_not_an_id(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    with pytest.raises(AnsibleError, match="host=%s is not a member of %s" % (mon.id[:6], MON)):
        read(osd, MON, host=mon.id[:6])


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
    assert read(osd, MON) == [mon.entry("new")]


def test_new_member_gets_a_copy_and_nothing_else_is_rewritten(fleet):
    mon = fleet.host("mon-1", MON)
    osd1 = fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    before = fleet.nonces()
    osd2 = fleet.host("osd-2", OSD)
    assert saved(mon, readers=[OSD])["changed"] is True
    assert read(osd2, MON) == [mon.entry()]
    after = fleet.nonces()
    assert after[(osd1.id, fleet.fact(mon))] == before[(osd1.id, fleet.fact(mon))]


def test_reader_with_a_new_key_is_a_new_reader(fleet):
    mon, osd1, osd2 = fleet.host("mon-1", MON), fleet.host("osd-1", OSD), fleet.host("osd-2", OSD)
    saved(mon, readers=[OSD])
    before = fleet.nonces()
    old_id = osd1.id
    osd1.rekey()
    osd1.publish()
    assert saved(mon, readers=[OSD])["changed"] is True
    assert read(osd1, MON) == [mon.entry()]
    after = fleet.nonces()
    assert (osd1.id, fleet.fact(mon)) in after
    # The old id is still a member until its record leaves; only then is its copy deleted.
    assert after[(old_id, fleet.fact(mon))] == before[(old_id, fleet.fact(mon))]
    assert after[(osd2.id, fleet.fact(mon))] == before[(osd2.id, fleet.fact(mon))]
    fleet.state.delete_item(Key={"id": old_id})
    saved(mon, readers=[OSD])
    assert (old_id, fleet.fact(mon)) not in fleet.items()


def test_renamed_reader_only_rewrites_the_own_copy(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    before = fleet.nonces()
    osd.hostname = "osd-renamed"
    osd.publish()
    assert saved(mon, readers=[OSD])["changed"] is True
    after = fleet.nonces()
    assert after[(osd.id, fleet.fact(mon))] == before[(osd.id, fleet.fact(mon))]
    assert fleet.items()[(mon.id, fleet.fact(mon))]["readers"][osd.id] == "osd-renamed"


def test_host_that_left_loses_its_copy(fleet):
    mon = fleet.host("mon-1", MON)
    osd1 = fleet.host("osd-1", OSD)
    osd2 = fleet.host("osd-2", OSD)
    saved(mon, readers=[OSD])
    osd2.leave()
    result = saved(mon, readers=[OSD])
    assert result["changed"] is True
    assert result["readers"] == [{"host": "mon-1", "id": mon.id}, {"host": "osd-1", "id": osd1.id}]
    assert {reader for reader, _ in fleet.items()} == {mon.id, osd1.id}


def test_host_moved_to_another_node_loses_its_copy(fleet):
    mon = fleet.host("mon-1", MON)
    osd1 = fleet.host("osd-1", OSD)
    moved = fleet.host("osd-2", OSD)
    saved(mon, readers=[OSD])
    moved.node = OTHER
    moved.publish()
    assert saved(mon, readers=[OSD])["changed"] is True
    assert {reader for reader, _ in fleet.items()} == {mon.id, osd1.id}


def test_damaged_own_copy_rewrites_every_copy(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    before = fleet.nonces()
    fleet.facts.update_item(Key={"reader": mon.id, "fact": fleet.fact(mon)},
                            UpdateExpression="SET ciphertext = :c",
                            ExpressionAttributeValues={":c": b"garbage"})
    assert saved(mon, readers=[OSD])["changed"] is True
    after = fleet.nonces()
    assert all(after[k] != before[k] for k in before)
    assert read(osd, MON) == [mon.entry()]


def test_check_mode_reports_the_change_and_writes_nothing(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    assert save(mon, check=True, readers=[OSD])["changed"] is True
    assert fleet.items() == {}

    saved(mon, readers=[OSD], value="old")
    before = fleet.nonces()
    assert save(mon, check=True, readers=[OSD], value="old")["changed"] is False
    assert save(mon, check=True, readers=[OSD], value="new")["changed"] is True
    assert fleet.nonces() == before
    assert read(osd, MON) == [mon.entry("old")]


# Which copies the lookup accepts


def test_copy_from_a_host_that_left_is_ignored(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    mon.leave()
    assert read(osd, MON) == []
    with pytest.raises(AnsibleError, match="host=mon-1 is not a member of %s" % MON):
        read(osd, MON, host="mon-1")


def test_copy_from_a_host_now_in_another_node_is_ignored(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    mon.node = OTHER
    mon.publish()
    assert read(osd, MON) == []
    with pytest.raises(AnsibleError, match="mon-1"):
        read(osd, MON, host="mon-1")


def test_saving_host_with_a_new_key_is_a_new_saver(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    old = mon.entry()
    mon.rekey()
    mon.publish()
    # The old record (the old id) is still a member: its copy still counts.
    assert read(osd, MON) == [old]
    saved(mon, readers=[OSD], value="new")
    assert read(osd, MON) == [old, mon.entry("new")]
    with pytest.raises(AnsibleError, match="host=mon-1 matches 2 members"):
        read(osd, MON, host="mon-1")
    assert read(osd, MON, host=mon.id) == "new"


def test_reader_with_a_new_key_waits_for_the_saving_host(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    osd.rekey()
    assert read(osd, MON) == []
    with pytest.raises(AnsibleError, match="no copy of %s from mon-1" % NAME):
        read(osd, MON, host="mon-1")
    osd.publish()
    saved(mon, readers=[OSD])
    assert read(osd, MON, host="mon-1") == VALUE


@pytest.mark.parametrize("damage", [
    {"public_key": base64.b64encode(b"\x01" * 32).decode()},
    {"public_key": "not base64!"},
])
def test_saver_whose_record_does_not_match_its_id_is_ignored(fleet, damage):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    # A writer of the state table replaces mon-1's record, keeping its id, with another key.
    fleet.state.update_item(Key={"id": mon.id}, UpdateExpression="SET public_key = :k",
                            ExpressionAttributeValues={":k": damage["public_key"]})
    assert read(osd, MON) == []


def test_reader_whose_record_does_not_match_its_id_gets_no_copy(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    fleet.state.update_item(Key={"id": osd.id}, UpdateExpression="SET public_key = :k",
                            ExpressionAttributeValues={":k": base64.b64encode(b"\x01" * 32).decode()})
    result = saved(mon, readers=[OSD])
    assert result["readers"] == [{"host": "mon-1", "id": mon.id}]
    assert osd.id not in {reader for reader, _ in fleet.items()}


def test_damaged_copy_fails(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    copy = {"reader": osd.id, "fact": fleet.fact(mon)}
    item = fleet.facts.get_item(Key=copy)["Item"]
    damaged = bytes([item["ciphertext"].value[0] ^ 1]) + item["ciphertext"].value[1:]
    fleet.facts.update_item(Key=copy, UpdateExpression="SET ciphertext = :c",
                            ExpressionAttributeValues={":c": damaged})
    with pytest.raises(AnsibleError, match="damaged or forged"):
        read(osd, MON)


def test_copy_moved_to_another_value_fails(fleet):
    mon, osd = fleet.host("mon-1", MON), fleet.host("osd-1", OSD)
    saved(mon, readers=[OSD])
    item = fleet.facts.get_item(Key={"reader": osd.id, "fact": fleet.fact(mon)})["Item"]
    item["fact"] = fleet.fact(mon, name="other_value")
    fleet.facts.put_item(Item=item)
    with pytest.raises(AnsibleError, match="damaged or forged"):
        read(osd, MON, "other_value")


def test_copy_forged_by_another_host_fails(fleet):
    mon, osd, other = fleet.host("mon-1", MON), fleet.host("osd-1", OSD), fleet.host("other-1", OTHER)
    # other-1 can write the facts table, so it writes a copy that claims to be from mon-1.
    shared = other.key.exchange(X25519PublicKey.from_public_bytes(osd.public))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=b"anchor-facts v1" + mon.public + osd.public).derive(shared)
    aad = ("%s\n%s\n%s\n%s" % (MON, NAME, mon.id, osd.id)).encode()
    nonce = b"\0" * 12
    fleet.facts.put_item(Item={
        "reader": osd.id, "fact": fleet.fact(mon), "nonce": nonce,
        "ciphertext": ChaCha20Poly1305(key).encrypt(nonce, b"forged", aad),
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
        [mon.entry()]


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
    assert [e["host"] for e in read(osd, MON)] == ["mon-%d" % i for i in range(5)]
