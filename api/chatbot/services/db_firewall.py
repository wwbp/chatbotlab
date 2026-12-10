"""
The firewall of the database bastion: its security group lets one address at
a time reach TCP 22 (SSH), each as its own <ip>/32 rule.

The server's role may only authorize and revoke ingress on this one group and
describe; nothing here calls any other API (no tags, no rule updates).
"""

import ipaddress
import os
import re

import boto3
from botocore.exceptions import ClientError

PORT = 22


def enabled() -> bool:
    return bool(os.getenv("DB_BASTION_SECURITY_GROUP_ID"))


def _group_id():
    group_id = os.getenv("DB_BASTION_SECURITY_GROUP_ID")
    if not group_id:
        raise RuntimeError("DB_BASTION_SECURITY_GROUP_ID is not set")
    return group_id


def _client():
    return boto3.client("ec2", region_name=os.getenv("AWS_REGION", "us-east-1"))


def _rule(ip, **extra):
    """The request for one public IPv4 address; ValueError for anything else."""
    # IPv4Address also takes an int or 4 bytes, hence str(); from a str it takes
    # nothing but four plain decimal numbers (no spaces, /32 or leading zeros).
    address = ipaddress.IPv4Address(str(ip))
    # is_global is false for private, loopback, link-local, reserved,
    # unspecified and shared (100.64/10) addresses, but not for all multicast.
    if not address.is_global or address.is_multicast:
        raise ValueError(f"not a public address: {ip}")
    return {
        "GroupId": _group_id(),
        "IpPermissions": [
            {
                "IpProtocol": "tcp",
                "FromPort": PORT,
                "ToPort": PORT,
                "IpRanges": [{"CidrIp": f"{address}/32", **extra}],
            }
        ],
    }


def allow(ip: str, label: str) -> None:
    # What AWS accepts in a rule description; the rest becomes "_".
    description = re.sub(r"[^a-zA-Z0-9. _\-:/()#,@\[\]+=&;{}!$*]", "_", label)[:255]
    rule = _rule(ip, Description=description)
    try:
        _client().authorize_security_group_ingress(**rule)
    except ClientError as error:
        # Already allowed. The rule keeps its first description.
        if error.response["Error"]["Code"] != "InvalidPermission.Duplicate":
            raise


def disallow(ip: str) -> None:
    rule = _rule(ip)
    try:
        _client().revoke_security_group_ingress(**rule)
    except ClientError as error:
        if error.response["Error"]["Code"] != "InvalidPermission.NotFound":
            raise


def allowed() -> set[str]:
    """The single IPv4 addresses allowed on exactly TCP 22; no other rule."""
    group_id = _group_id()
    groups = _client().describe_security_groups(GroupIds=[group_id])
    return {
        ip_range["CidrIp"].removesuffix("/32")
        for permission in groups["SecurityGroups"][0]["IpPermissions"]
        if permission["IpProtocol"] == "tcp"
        and permission.get("FromPort") == permission.get("ToPort") == PORT
        for ip_range in permission.get("IpRanges", [])
        if ip_range["CidrIp"].endswith("/32")
    }
