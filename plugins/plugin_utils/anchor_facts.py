#
# anchor_facts.py — what the anchor_facts action and lookup share (specs/02_anchor_facts.md)
#
import base64
import contextlib
import hashlib
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

try:
    from botocore.exceptions import BotoCoreError, ClientError
    AWS_ERRORS = (BotoCoreError, ClientError)
except ImportError:
    AWS_ERRORS = ()

INFO = b"anchor-facts v1"


class FactsError(Exception):
    """A failure the task reports with this message."""


@contextlib.contextmanager
def aws(table, region):
    """Turn an AWS error into a FactsError naming the table."""
    try:
        yield
    except AWS_ERRORS as e:
        raise FactsError("cannot use table %s in %s: %s" % (table, region, e))


def load_key(path):
    try:
        with open(path, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
    except (OSError, ValueError, TypeError) as e:
        raise FactsError("cannot load the host key %s: %s" % (path, e))
    if not isinstance(key, X25519PrivateKey):
        raise FactsError("the host key %s is not an X25519 key" % path)
    return key


def public_bytes(key):
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def fingerprint(public):
    """As in Anchor spec 12."""
    return hashlib.sha256(public).hexdigest()[:16]


def published_key(record):
    """The raw public key in a state record, or None when it has none."""
    text = record.get("public_key")
    if text is None:
        return None
    try:
        public = base64.b64decode(text, validate=True)
    except ValueError:
        public = b""
    if len(public) != 32:
        raise FactsError("the state record of %s has an invalid public_key" % record["hostname"])
    return public


def fact_key(node, name, saver):
    return "%s#%s#%s" % (node, name, saver)


def _cipher(own_key, peer_public, saver_public, reader_public):
    shared = own_key.exchange(X25519PublicKey.from_public_bytes(peer_public))
    hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=INFO + saver_public + reader_public)
    return ChaCha20Poly1305(hkdf.derive(shared))


def _aad(node, name, saver, reader):
    return ("%s\n%s\n%s\n%s" % (node, name, saver, reader)).encode()


def seal(saver_key, reader_public, node, name, saver, reader, value):
    """The item holding reader's copy of value."""
    saver_public = public_bytes(saver_key)
    nonce = os.urandom(12)
    cipher = _cipher(saver_key, reader_public, saver_public, reader_public)
    return {
        "reader": reader,
        "fact": fact_key(node, name, saver),
        "nonce": nonce,
        "ciphertext": cipher.encrypt(nonce, value.encode(), _aad(node, name, saver, reader)),
        "saver_key": fingerprint(saver_public),
        "reader_key": fingerprint(reader_public),
    }


def unseal(reader_key, saver_public, node, name, saver, reader, item):
    """The value in reader's copy, checked against both hosts' keys."""
    about = "%s from %s for %s" % (name, saver, reader)
    reader_public = public_bytes(reader_key)
    if item.get("reader_key") != fingerprint(reader_public):
        raise FactsError("%s: %s's key changed since the copy was made; wait for %s's next run"
                         % (about, reader, saver))
    if saver_public is None or item.get("saver_key") != fingerprint(saver_public):
        raise FactsError("%s: %s's key changed since it made the copy; wait for its next run" % (about, saver))
    try:
        cipher = _cipher(reader_key, saver_public, saver_public, reader_public)
        value = cipher.decrypt(_bytes(item["nonce"]), _bytes(item["ciphertext"]),
                               _aad(node, name, saver, reader))
    except (InvalidTag, ValueError, KeyError):
        raise FactsError("%s: the copy is damaged or forged" % about)
    return value.decode()


def _bytes(binary):
    return getattr(binary, "value", binary)  # boto3 wraps binary attributes
