#
# test_anchor_hosts.py — specs/01_anchor_hosts.md
#
import base64
import hashlib
import itertools
import os

import boto3
import pytest
from ansible.errors import AnsibleError
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar
from moto import mock_aws

try:
    from ansible.template import trust_as_template  # ansible-core 2.19+
except ImportError:
    def trust_as_template(value):
        return value

TABLE = "fleet-state"
REGION = "us-east-1"
VARS = {"anchor_state_table": TABLE, "anchor_aws_region": REGION}
ZK = "home/production/zookeeper"


@pytest.fixture
def table(monkeypatch):
    for var in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(var, "testing")
    for var in ("AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(var, raising=False)
    with mock_aws():
        yield boto3.resource("dynamodb", region_name=REGION).create_table(
            TableName=TABLE,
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


def networking(ip):
    return {
        "ip": {"default": ip, "eth0": ip},
        "prefix": {"default": 24, "eth0": 24},
        "network": {"default": "10.0.1.0/24", "eth0": "10.0.1.0/24"},
    }


_clock = itertools.count()


def add(table, hostname, node=ZK, ip="10.0.1.15", public=None, **extra):
    """Write a record as an Anchor daemon would; returns it. Each new record has a
    later first_run_time than the one before, unless one is given."""
    public = public or os.urandom(32)
    record = {
        "id": hashlib.sha256(public).hexdigest(), "hostname": hostname, "node": node,
        "sha": "abc1234", "status": "success",
        "first_run_time": "2026-01-01T00:%02d:%02dZ" % divmod(next(_clock) % 3600, 60),
        "apply_time": "2026-01-01T00:00:00Z", "networking": networking(ip),
        "public_key": base64.b64encode(public).decode(),
    }
    record.update(extra)
    record = {k: v for k, v in record.items() if v is not None}
    table.put_item(Item=record)
    return record


def lookup(args, variables=VARS):
    expression = "{{ lookup('waldman.anchor.anchor_hosts', %s) }}" % args
    return Templar(loader=DataLoader(), variables=dict(variables)).template(trust_as_template(expression))


def names(hosts):
    return [h["hostname"] for h in hosts]


@pytest.mark.parametrize("count", [0, 1, 3])
def test_always_a_list(table, count):
    for i in range(count):
        add(table, "zk-0%d" % i)
    hosts = lookup("'%s'" % ZK)
    assert isinstance(hosts, list)
    assert len(hosts) == count


def test_returns_only_hostname_id_first_run_time_node_and_networking(table):
    r = add(table, "zk-01", ip="10.0.1.15")
    hosts = lookup("'%s'" % ZK)
    assert hosts == [{"hostname": "zk-01", "id": r["id"], "first_run_time": r["first_run_time"],
                      "node": ZK, "networking": networking("10.0.1.15")}]
    assert isinstance(hosts[0]["networking"]["prefix"]["eth0"], int)


def test_only_the_exact_node(table):
    add(table, "zk-01")
    add(table, "zk-dev", node="home/dev/zookeeper")
    add(table, "zk-obs", node=ZK + "_observer")
    assert names(lookup("'%s'" % ZK)) == ["zk-01"]


def test_several_nodes_give_one_list_oldest_first(table):
    add(table, "c-region", node="p/q/region")
    add(table, "a-region", node="p/q/region")
    add(table, "b-master", node="p/q/master")
    assert names(lookup("'p/q/region', 'p/q/master'")) == ["c-region", "a-region", "b-master"]


def test_a_later_host_is_never_first_whatever_its_id(table):
    low, high = sorted([os.urandom(32), os.urandom(32)], key=lambda k: hashlib.sha256(k).hexdigest())
    old = add(table, "zk-01", first_run_time="2026-01-01T00:00:00Z", public=high)
    new = add(table, "zk-02", first_run_time="2026-06-01T00:00:00Z", public=low)
    assert new["id"] < old["id"]
    assert [h["id"] for h in lookup("'%s'" % ZK)] == [old["id"], new["id"]]


def test_same_first_run_time_is_ordered_by_id(table):
    a = add(table, "zk-01", first_run_time="2026-01-01T00:00:00Z")
    b = add(table, "zk-02", first_run_time="2026-01-01T00:00:00Z")
    assert [h["id"] for h in lookup("'%s'" % ZK)] == sorted([a["id"], b["id"]])


def test_hosts_with_the_same_hostname_are_separate(table):
    a = add(table, "web")
    b = add(table, "web")
    hosts = lookup("'%s'" % ZK)
    assert names(hosts) == ["web", "web"]
    assert [h["id"] for h in hosts] == [a["id"], b["id"]]


def test_same_node_twice_lists_each_host_once(table):
    add(table, "zk-01")
    assert names(lookup("'%s', '%s'" % (ZK, ZK))) == ["zk-01"]


@pytest.mark.parametrize("damage", [
    {"id": "0" * 64},                                     # claims an id that is not its key's
    {"public_key": base64.b64encode(os.urandom(32)).decode()},  # another key under this id
    {"public_key": "not base64!"},
    {"public_key": base64.b64encode(b"short").decode()},
    {"public_key": None},
])
def test_record_whose_id_is_not_its_keys_hash_is_skipped_with_a_warning(table, damage, monkeypatch):
    warnings = []
    monkeypatch.setattr("ansible.utils.display.Display.warning",
                        lambda self, msg, *a, **k: warnings.append(msg))
    add(table, "zk-01")
    bad = add(table, "zk-bad", **damage)
    assert names(lookup("'%s'" % ZK)) == ["zk-01"]
    assert len(warnings) == 1
    assert "zk-bad" in warnings[0] and bad["id"] in warnings[0]


def test_record_without_networking_is_left_out(table):
    add(table, "zk-01")
    add(table, "zk-old", networking=None)
    assert names(lookup("'%s'" % ZK)) == ["zk-01"]


def test_old_and_failed_records_are_returned(table):
    add(table, "zk-dead", apply_time="1999-01-01T00:00:00Z")
    add(table, "zk-failed", status="failed")
    assert names(lookup("'%s'" % ZK)) == ["zk-dead", "zk-failed"]


def test_reads_every_page(table):
    # A DynamoDB page holds at most 1 MB; this is about 1.5 MB.
    for i in range(30):
        add(table, "zk-%02d" % i, error="x" * 50000)
    assert len(lookup("'%s'" % ZK)) == 30


def test_table_and_region_can_be_passed(table):
    add(table, "zk-01")
    args = "'%s', table='%s', region='%s'" % (ZK, TABLE, REGION)
    assert names(lookup(args, variables={})) == ["zk-01"]


@pytest.mark.parametrize("missing", ["anchor_state_table", "anchor_aws_region"])
def test_missing_option_fails_and_names_the_variable(table, missing):
    variables = {k: v for k, v in VARS.items() if k != missing}
    with pytest.raises(AnsibleError, match=missing):
        lookup("'%s'" % ZK, variables=variables)


def test_no_node_fails(table):
    with pytest.raises(AnsibleError, match="node"):
        lookup("table='%s'" % TABLE)


def test_aws_error_fails_instead_of_returning_an_empty_list(table):
    with pytest.raises(AnsibleError, match="no-such-table"):
        lookup("'%s', table='no-such-table'" % ZK)
