# -----------------------------------------------------------------------------
# bastion.tf — a person's own SQL tool reaches the private database
#
#   laptop (SQL tool, "SSH tunnel" tab) ──22──▶ bastion ──3306──▶ database
#
# The database stays private, and everything between the laptop and the
# bastion is encrypted by SSH. The bastion carries tunnels and does nothing
# else: no AWS permissions, no stored data, no shell for the tunnel user.
#
# Who may use it is decided in the app's "Database access" admin page:
#   - addresses: the app adds and removes single addresses on the bastion's
#     security group (the instance role's permission is below). Terraform
#     declares no inbound rule here, so an apply never removes them, and a
#     new bastion is reachable by nobody.
#   - keys: at every sign-in sshd asks the app for the current public keys
#     (public data, so the request needs no secret). If the app is down,
#     nobody signs in.
# sshd, not the key list, limits what a key can do, so a wrong line from the
# app cannot widen access.
#
# Exists only while database_bastion_enabled is true. Turning it on or off
# restarts the application once (it adds or removes three environment settings).
# The database does not restart.
# -----------------------------------------------------------------------------

locals {
  bastion_count = var.database_bastion_enabled ? 1 : 0
}

data "aws_ami" "bastion" {
  count       = local.bastion_count
  most_recent = true
  owners      = ["amazon"]

  filter {
    name   = "name"
    values = ["al2023-ami-2023.*-kernel-*-arm64"]
  }
}

resource "aws_security_group" "bastion" {
  count       = local.bastion_count
  name        = "${local.name_prefix}-db-bastion"
  description = "I allow SSH to the database bastion from the addresses listed on the Database access admin page. The app manages those rules."
  vpc_id      = aws_vpc.main.id

  egress {
    description = "I allow outbound traffic so the bastion can reach the database, the key list and its security updates"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name = "${local.name_prefix}-db-bastion-sg"
  }
}

resource "aws_instance" "bastion" {
  count                       = local.bastion_count
  ami                         = data.aws_ami.bastion[0].id
  instance_type               = "t4g.nano"
  subnet_id                   = aws_subnet.public[0].id
  vpc_security_group_ids      = [aws_security_group.bastion[0].id]
  user_data_replace_on_change = true

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    encrypted = true
  }

  user_data = <<-EOT
    #!/bin/bash
    set -eu
    useradd --create-home --shell /sbin/nologin tunnel

    # The app's key list; anything that is not a bare public key is dropped.
    cat > /usr/local/bin/db-tunnel-keys <<'SCRIPT'
    #!/bin/bash
    curl -fsS --max-time 5 ${local.site_url}/api/db-access/keys/ \
      | grep -E '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) [A-Za-z0-9+/=]+$'
    SCRIPT
    chmod 755 /usr/local/bin/db-tunnel-keys

    cat > /etc/ssh/sshd_config.d/10-db-tunnel.conf <<'CONF'
    Match User tunnel
      AuthorizedKeysFile none
      AuthorizedKeysCommand /usr/local/bin/db-tunnel-keys
      AuthorizedKeysCommandUser nobody
      PasswordAuthentication no
      AllowTcpForwarding local
      PermitOpen ${aws_db_instance.main.address}:3306
      AllowStreamLocalForwarding no
      PermitListen none
      PermitTunnel no
      GatewayPorts no
      AllowAgentForwarding no
      X11Forwarding no
      PermitTTY no
      ForceCommand /sbin/nologin
    CONF
    sshd -t
    systemctl restart sshd

    # Security updates install themselves.
    echo latest > /etc/dnf/vars/releasever
    dnf -y install dnf-automatic
    systemctl enable --now dnf-automatic-install.timer
  EOT

  lifecycle {
    # A newer image must not rebuild the bastion on every apply.
    ignore_changes = [ami]

    precondition {
      condition     = local.site_url != ""
      error_message = "database_bastion_enabled needs site_url or domain_name: the bastion reads its key list from the app."
    }
  }

  tags = {
    Name = "${local.name_prefix}-db-bastion"
  }
}

# A fixed address, so the host in a researcher's tool survives a rebuild.
resource "aws_eip" "bastion" {
  count    = local.bastion_count
  domain   = "vpc"
  instance = aws_instance.bastion[0].id

  tags = {
    Name = "${local.name_prefix}-db-bastion"
  }
}

# The app servers add and remove single addresses on the bastion's group
# (api/chatbot/services/db_firewall.py). Only that group; the describe calls
# take no resource.
resource "aws_iam_role_policy" "eb_instance_bastion_firewall" {
  count = local.bastion_count
  name  = "${local.name_prefix}-db-bastion-firewall"
  role  = aws_iam_role.eb_instance_role.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ChangeBastionInboundRules"
        Effect   = "Allow"
        Action   = ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress"]
        Resource = aws_security_group.bastion[0].arn
      },
      {
        Sid      = "ReadSecurityGroups"
        Effect   = "Allow"
        Action   = ["ec2:DescribeSecurityGroupRules", "ec2:DescribeSecurityGroups"]
        Resource = "*"
      },
    ]
  })
}
