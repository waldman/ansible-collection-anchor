#
# anchor_identity.py — host ids and host references (Anchor spec 13)
#
import base64
import hashlib
import re

SHORT = 7
ID_PREFIX = re.compile(r"[0-9a-f]{%d,64}" % SHORT)


def host_id(public):
    """The id of a raw 32-byte public key: its SHA-256, in hex."""
    return hashlib.sha256(public).hexdigest()


def verified_key(record):
    """The raw public key of a record whose id is the hash of it, else None."""
    try:
        public = base64.b64decode(record.get("public_key", ""), validate=True)
    except (ValueError, TypeError):
        return None
    if len(public) != 32 or host_id(public) != record.get("id"):
        return None
    return public


def oldest_first(record):
    """The order of anchor_hosts: first_run_time, then id."""
    return (record.get("first_run_time", ""), record["id"])


def short_ids(ids):
    """Each id's short form: 7 characters, more where two of ids share them."""
    ids = list(ids)
    short = {}
    for i in ids:
        length = SHORT
        while length < len(i) and any(o != i and o[:length] == i[:length] for o in ids):
            length += 1
        short[i] = i[:length]
    return short


def matches(reference, records):
    """The records a host reference names: by hostname, or by id prefix."""
    by_id = ID_PREFIX.fullmatch(reference) is not None
    return [r for r in records
            if r["hostname"] == reference or (by_id and r["id"].startswith(reference))]


def describe(records):
    """'web (3f9a2c1), web (8be0d47)': hostnames with short ids."""
    short = short_ids(r["id"] for r in records)
    return ", ".join("%s (%s)" % (r["hostname"], short[r["id"]]) for r in records)
