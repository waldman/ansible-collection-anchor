#
# anchor_facts.py — what the anchor_facts action and lookup share (specs/02_anchor_facts.md)
#
import contextlib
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


def fact_key(node, name, saver_id):
    return "%s#%s#%s" % (node, name, saver_id)


def _cipher(own_key, peer_public, saver_public, reader_public):
    shared = own_key.exchange(X25519PublicKey.from_public_bytes(peer_public))
    hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=INFO + saver_public + reader_public)
    return ChaCha20Poly1305(hkdf.derive(shared))


def _aad(node, name, saver, reader):
    return ("%s\n%s\n%s\n%s" % (node, name, saver, reader)).encode()


def seal(saver_key, reader_public, node, name, saver_id, reader_id, value):
    """The item holding the reader's copy of value. Hosts are named by id: a copy
    is bound to both keys by its place (specs/02_anchor_facts.md)."""
    saver_public = public_bytes(saver_key)
    nonce = os.urandom(12)
    cipher = _cipher(saver_key, reader_public, saver_public, reader_public)
    return {
        "reader": reader_id,
        "fact": fact_key(node, name, saver_id),
        "nonce": nonce,
        "ciphertext": cipher.encrypt(nonce, value.encode(), _aad(node, name, saver_id, reader_id)),
    }


def unseal(reader_key, saver_public, node, name, saver_id, reader_id, item, about):
    """The value in the reader's copy; about names it in the error."""
    reader_public = public_bytes(reader_key)
    try:
        cipher = _cipher(reader_key, saver_public, saver_public, reader_public)
        value = cipher.decrypt(_bytes(item["nonce"]), _bytes(item["ciphertext"]),
                               _aad(node, name, saver_id, reader_id))
    except (InvalidTag, ValueError, KeyError):
        raise FactsError("%s: the copy is damaged or forged" % about)
    return value.decode()


def _bytes(binary):
    return getattr(binary, "value", binary)  # boto3 wraps binary attributes
