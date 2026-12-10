"""
clean_public_key (services/db_keys.py): the only door an SSH public key comes
in through before the database-access bastion is told to trust it.
"""

import base64
import re

import pytest

from chatbot.services.db_keys import clean_public_key

# What the bastion keeps; it drops any line that does not match.
BASTION_LINE = re.compile(
    r"(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) [A-Za-z0-9+/=]+"
)


@pytest.mark.parametrize(
    "args",
    [
        ("-t", "ed25519"),
        ("-t", "rsa", "-b", "2048"),
        ("-t", "ecdsa", "-b", "256"),
        ("-t", "ecdsa", "-b", "384"),
        ("-t", "ecdsa", "-b", "521"),
    ],
)
def test_real_key_is_accepted_and_loses_its_comment(ssh_keygen, args):
    line = ssh_keygen(*args, "-C", "ada@laptop with spaces")
    key_type, blob, _comment = line.split(" ", 2)

    assert clean_public_key(f"  {line}\n") == f"{key_type} {blob}"
    assert clean_public_key(f"{key_type} {blob}") == f"{key_type} {blob}"
    assert BASTION_LINE.fullmatch(clean_public_key(line))


def test_short_rsa_key_is_refused(ssh_keygen):
    with pytest.raises(ValueError, match="2048"):
        clean_public_key(ssh_keygen("-t", "rsa", "-b", "1024"))


def test_private_key_is_refused(ssh_keygen, tmp_path):
    ssh_keygen("-t", "ed25519")
    private = (tmp_path / "key").read_text()
    assert private.startswith("-----BEGIN")

    with pytest.raises(ValueError, match="one line"):
        clean_public_key(private)


def _blob(*fields):
    return base64.b64encode(
        b"".join(len(f).to_bytes(4, "big") + f for f in fields)
    ).decode()


def test_bad_input_is_refused(ssh_keygen):
    good = ssh_keygen("-t", "ed25519")
    key_type, blob = good.split(" ")[:2]
    other = ssh_keygen("-t", "ecdsa").split(" ")[1]
    bad = [
        "",
        "   ",
        "junk",
        key_type,
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        f"{good}\n{good}",
        f"{good}\rssh-ed25519 AAAA",
        f'command="/bin/sh" {good}',
        f"no-pty,no-port-forwarding {good}",
        f"ssh-dss {blob}",
        f"sk-ssh-ed25519@openssh.com {blob}",
        f"{key_type} not*base64",
        f"{key_type} {blob[:-6]}",  # cut short
        f"{key_type} {other}",  # says ed25519, is ecdsa
        f"ssh-rsa {blob}",
        f"{key_type} {_blob(b'ssh-ed25519')}",  # no key in it
        f"{key_type} {_blob(b'ssh-ed25519', b'k' * 32, b'extra')}",
        f"{key_type} {base64.b64encode(b'ssh-ed25519').decode()}",
    ]
    for text in bad:
        with pytest.raises(ValueError, match="public key"):
            clean_public_key(text)
