"""
SSH public keys for the "Database access" feature.

The database bastion's sshd trusts whatever keys the app hands it, so a key is
checked here before it is stored: one line, a known type, and a blob that
really is a key of that type.
"""

import base64

# Key type -> how many length-prefixed fields its blob holds, the type name
# first (RFC 4253 6.6, RFC 5656 3.1, RFC 8709 4).
FIELDS = {
    "ssh-ed25519": 2,
    "ssh-rsa": 3,
    "ecdsa-sha2-nistp256": 3,
    "ecdsa-sha2-nistp384": 3,
    "ecdsa-sha2-nistp521": 3,
}
MIN_RSA_BITS = 2048
NOT_A_KEY = f"Not an SSH public key of a supported type ({', '.join(FIELDS)})."


def _fields(blob: bytes) -> list[bytes]:
    fields = []
    while blob:
        end = 4 + int.from_bytes(blob[:4], "big")
        if len(blob) < end:
            raise ValueError("cut short")
        fields.append(blob[4:end])
        blob = blob[end:]
    return fields


def clean_public_key(text: str) -> str:
    """Return "<type> <base64>" for one OpenSSH public key line, or raise ValueError."""
    if len(text.strip().splitlines()) != 1:
        raise ValueError("Enter one line: the SSH public key (the .pub file).")
    # Options before the key (command="...") fail here: the type must come first.
    key_type, encoded, *_comment = [*text.split(), "", ""][:3]
    if key_type not in FIELDS:
        raise ValueError(NOT_A_KEY)
    try:
        blob = base64.b64decode(encoded, validate=True)
        fields = _fields(blob)
    except ValueError:  # binascii.Error is one
        raise ValueError(NOT_A_KEY) from None
    if len(fields) != FIELDS[key_type] or fields[0] != key_type.encode():
        raise ValueError(NOT_A_KEY)
    # An RSA blob is the type, the exponent, then the modulus.
    if key_type == "ssh-rsa" and int.from_bytes(fields[2], "big").bit_length() < (
        MIN_RSA_BITS
    ):
        raise ValueError(f"This RSA public key is shorter than {MIN_RSA_BITS} bits.")
    return f"{key_type} {base64.b64encode(blob).decode()}"
