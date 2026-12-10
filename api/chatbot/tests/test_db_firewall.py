"""
Tests for chatbot.services.db_firewall: one address at a time on the database
bastion's security group (inbound TCP 22, SSH, from <ip>/32).

EC2 is faked with botocore's Stubber, which checks each call against the real
API and against the exact parameters expected; nothing reaches the network.
"""

from unittest.mock import patch

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from chatbot.services import db_firewall

GROUP = "sg-0123456789abcdef0"
BOTO3_CLIENT = "chatbot.services.db_firewall.boto3.client"


def rule(ip, description=None):
    ip_range = {"CidrIp": f"{ip}/32"}
    if description is not None:
        ip_range["Description"] = description
    return {
        "GroupId": GROUP,
        "IpPermissions": [
            {
                "IpProtocol": "tcp",
                "FromPort": 22,
                "ToPort": 22,
                "IpRanges": [ip_range],
            }
        ],
    }


@pytest.fixture
def ec2(monkeypatch):
    """A Stubber on the client db_firewall gets; every queued answer must be used."""
    monkeypatch.setenv("DB_BASTION_SECURITY_GROUP_ID", GROUP)
    client = boto3.session.Session().client(
        "ec2",
        region_name="us-east-1",
        aws_access_key_id="x",
        aws_secret_access_key="x",
    )
    with Stubber(client) as stubber, patch(BOTO3_CLIENT, return_value=client):
        yield stubber
        stubber.assert_no_pending_responses()


@pytest.fixture
def no_aws(monkeypatch):
    """The group is configured, and creating a client fails the test."""
    monkeypatch.setenv("DB_BASTION_SECURITY_GROUP_ID", GROUP)
    with patch(BOTO3_CLIENT, side_effect=AssertionError("AWS was called")) as factory:
        yield
        factory.assert_not_called()


# --- enabled() and the missing setting ---


@pytest.mark.parametrize(
    ("value", "expected"), [(GROUP, True), ("", False), (None, False)]
)
def test_enabled_only_with_a_group_id(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("DB_BASTION_SECURITY_GROUP_ID", raising=False)
    else:
        monkeypatch.setenv("DB_BASTION_SECURITY_GROUP_ID", value)
    assert db_firewall.enabled() is expected


@pytest.mark.parametrize(
    "call",
    [
        lambda: db_firewall.allow("8.8.8.8", "label"),
        lambda: db_firewall.disallow("8.8.8.8"),
        lambda: db_firewall.allowed(),
    ],
)
def test_without_a_group_id_every_call_says_so(no_aws, monkeypatch, call):
    monkeypatch.setenv("DB_BASTION_SECURITY_GROUP_ID", "")
    with pytest.raises(RuntimeError, match="DB_BASTION_SECURITY_GROUP_ID"):
        call()


@pytest.mark.parametrize(
    ("region", "expected"), [("us-east-2", "us-east-2"), (None, "us-east-1")]
)
def test_region_follows_aws_region(monkeypatch, region, expected):
    monkeypatch.setenv("DB_BASTION_SECURITY_GROUP_ID", GROUP)
    if region is None:
        monkeypatch.delenv("AWS_REGION", raising=False)
    else:
        monkeypatch.setenv("AWS_REGION", region)
    with patch(BOTO3_CLIENT) as factory:
        factory.return_value.describe_security_groups.return_value = {
            "SecurityGroups": [{"IpPermissions": []}]
        }
        db_firewall.allowed()
    factory.assert_called_once_with("ec2", region_name=expected)


# --- allow() ---


def test_allow_authorizes_ssh_from_the_single_address(ec2):
    ec2.add_response(
        "authorize_security_group_ingress",
        {"Return": True},
        rule("8.8.8.8", "researcher@upenn.edu (id 7)"),
    )
    assert db_firewall.allow("8.8.8.8", "researcher@upenn.edu (id 7)") is None


def test_allow_again_is_not_an_error(ec2):
    ec2.add_client_error(
        "authorize_security_group_ingress",
        "InvalidPermission.Duplicate",
        expected_params=rule("8.8.8.8", "label"),
    )
    db_firewall.allow("8.8.8.8", "label")


def test_allow_reraises_any_other_aws_error(ec2):
    ec2.add_client_error(
        "authorize_security_group_ingress",
        "UnauthorizedOperation",
        expected_params=rule("8.8.8.8", "label"),
    )
    with pytest.raises(ClientError, match="UnauthorizedOperation"):
        db_firewall.allow("8.8.8.8", "label")


# --- disallow() ---


def test_disallow_revokes_the_same_rule(ec2):
    ec2.add_response("revoke_security_group_ingress", {"Return": True}, rule("8.8.8.8"))
    assert db_firewall.disallow("8.8.8.8") is None


def test_disallow_of_an_absent_address_is_not_an_error(ec2):
    ec2.add_client_error(
        "revoke_security_group_ingress",
        "InvalidPermission.NotFound",
        expected_params=rule("8.8.8.8"),
    )
    db_firewall.disallow("8.8.8.8")


def test_disallow_reraises_any_other_aws_error(ec2):
    ec2.add_client_error(
        "revoke_security_group_ingress",
        "InvalidGroup.NotFound",
        expected_params=rule("8.8.8.8"),
    )
    with pytest.raises(ClientError, match=r"InvalidGroup\.NotFound"):
        db_firewall.disallow("8.8.8.8")


# --- allowed() ---


def test_allowed_lists_only_single_ipv4_addresses_on_ssh(ec2):
    def permission(protocol="tcp", low=22, high=22, **sources):
        ranges = {"IpRanges": [], "Ipv6Ranges": [], "UserIdGroupPairs": []}
        return {
            "IpProtocol": protocol,
            "FromPort": low,
            "ToPort": high,
            **ranges,
            **sources,
        }

    ec2.add_response(
        "describe_security_groups",
        {
            "SecurityGroups": [
                {
                    "GroupId": GROUP,
                    "IpPermissions": [
                        permission(
                            IpRanges=[
                                {"CidrIp": "8.8.8.8/32", "Description": "ours"},
                                {"CidrIp": "1.1.1.1/32"},
                                {"CidrIp": "9.9.9.0/24"},
                                {"CidrIp": "0.0.0.0/0"},
                            ],
                            Ipv6Ranges=[{"CidrIpv6": "2001:4860:4860::8888/128"}],
                            UserIdGroupPairs=[{"GroupId": "sg-0aaaaaaaaaaaaaaaa"}],
                        ),
                        permission(
                            low=3306, high=3306, IpRanges=[{"CidrIp": "2.2.2.2/32"}]
                        ),
                        permission(
                            low=20, high=30, IpRanges=[{"CidrIp": "3.3.3.3/32"}]
                        ),
                        permission("udp", IpRanges=[{"CidrIp": "4.4.4.4/32"}]),
                        # All traffic: no ports at all.
                        {"IpProtocol": "-1", "IpRanges": [{"CidrIp": "5.5.5.5/32"}]},
                    ],
                }
            ]
        },
        {"GroupIds": [GROUP]},
    )
    assert db_firewall.allowed() == {"8.8.8.8", "1.1.1.1"}


def test_allowed_is_empty_for_a_group_without_rules(ec2):
    ec2.add_response(
        "describe_security_groups",
        {"SecurityGroups": [{"GroupId": GROUP, "IpPermissions": []}]},
        {"GroupIds": [GROUP]},
    )
    assert db_firewall.allowed() == set()


# --- the address ---

BAD_ADDRESSES = [
    # not one bare address
    "",
    " ",
    "8.8.8.8/32",
    "8.8.8.0/24",
    "8.8.8.8-8.8.8.9",
    "8.8.8.8,1.1.1.1",
    "8.8.8.8 1.1.1.1",
    " 8.8.8.8",
    "8.8.8.8 ",
    "8.8.8.8\n",
    "\t8.8.8.8",
    "8.8.8.8\x00",
    "8.8.8.8; DROP TABLE users",
    "8.8.8.8/32, 0.0.0.0/0",
    "http://8.8.8.8",
    "8.8.8.8:3306",
    "example.com",
    "localhost",
    # other spellings of an address
    "8.8.8",
    "8.8.8.8.8",
    "8.8.8.256",
    "08.8.8.8",
    "0x8.8.8.8",
    "134744072",
    "\u0668.8.8.8",  # Arabic-Indic digit eight
    "\uff18.8.8.8",  # fullwidth digit eight
    # IPv6
    "::1",
    "2001:4860:4860::8888",
    "::ffff:8.8.8.8",
    # not public
    "0.0.0.0",
    "10.0.0.1",
    "172.16.0.1",
    "192.168.1.1",
    "100.64.0.1",
    "127.0.0.1",
    "169.254.169.254",
    "192.0.2.1",
    "224.0.0.1",
    "224.0.1.1",
    "239.1.1.1",
    "240.0.0.1",
    "255.255.255.255",
    # not a string
    None,
    134744072,
    b"\x08\x08\x08\x08",
    ["8.8.8.8"],
]


# Any ValueError: most messages are the ipaddress module's own.
@pytest.mark.parametrize("ip", BAD_ADDRESSES, ids=repr)
def test_allow_refuses_anything_but_one_public_ipv4_address(no_aws, ip):
    with pytest.raises(ValueError):  # noqa: PT011
        db_firewall.allow(ip, "label")


@pytest.mark.parametrize("ip", BAD_ADDRESSES, ids=repr)
def test_disallow_refuses_anything_but_one_public_ipv4_address(no_aws, ip):
    with pytest.raises(ValueError):  # noqa: PT011
        db_firewall.disallow(ip)


# --- the label ---


@pytest.mark.parametrize(
    ("label", "description"),
    [
        # Everything AWS allows goes through unchanged.
        ("a-zA-Z0-9. _-:/()#,@[]+=&;{}!$*", "a-zA-Z0-9. _-:/()#,@[]+=&;{}!$*"),
        ("", ""),
        # Anything else becomes "_", one for one.
        ("Zoë O'Neil <z@upenn.edu>", "Zo_ O_Neil _z@upenn.edu_"),
        ('a"b\\c`d|e~f^g%h?i', "a_b_c_d_e_f_g_h_i"),
        ("line\nbreak\ttab\x00nul", "line_break_tab_nul"),
        # At most 255 characters, counted after the replacement.
        ("a" * 300, "a" * 255),
        ("é" * 300, "_" * 255),
    ],
)
def test_label_is_made_safe_for_aws(ec2, label, description):
    ec2.add_response(
        "authorize_security_group_ingress",
        {"Return": True},
        rule("8.8.8.8", description),
    )
    db_firewall.allow("8.8.8.8", label)
