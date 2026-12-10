# -----------------------------------------------------------------------------
# relay.tf — a person's own SQL tool reaches the private database
#
#   laptop (any SQL tool) ──3306──▶ relay ──3306──▶ database
#
# The database stays private. The relay forwards the MySQL port and does
# nothing else: no SSH, no AWS permissions, no stored data. Who may reach it
# is decided in the app's "Database access" admin page, which adds and removes
# single addresses on the relay's security group (the instance role's
# permission is below) and creates each person's read-only database login.
# Terraform declares no inbound rule here, so an apply never removes those
# addresses, and a new relay is reachable by nobody.
#
# Exists only while database_relay_enabled is true. Turning it on or off does
# not restart the application or the database.
# -----------------------------------------------------------------------------

locals {
  relay_count = var.database_relay_enabled ? 1 : 0
}

data "aws_ami" "relay" {
  count       = local.relay_count
  most_recent = true
  owners      = ["amazon"]

  filter {
    name   = "name"
    values = ["al2023-ami-2023.*-kernel-*-arm64"]
  }
}

resource "aws_security_group" "relay" {
  count       = local.relay_count
  name        = "${local.name_prefix}-db-relay"
  description = "I allow MySQL to the database relay from the addresses the app's Database access page lists. The app manages those rules."
  vpc_id      = aws_vpc.main.id

  egress {
    description = "I allow outbound traffic so the relay can reach the database and its security updates"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name = "${local.name_prefix}-db-relay-sg"
  }
}

resource "aws_instance" "relay" {
  count                       = local.relay_count
  ami                         = data.aws_ami.relay[0].id
  instance_type               = "t4g.nano"
  subnet_id                   = aws_subnet.public[0].id
  vpc_security_group_ids      = [aws_security_group.relay[0].id]
  user_data_replace_on_change = true

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    encrypted = true
  }

  # systemd's own socket proxy: nothing to install. Security updates install
  # themselves.
  user_data = <<-EOT
    #!/bin/bash
    set -eu
    systemctl disable --now sshd
    cat > /etc/systemd/system/db-relay.socket <<'UNIT'
    [Socket]
    ListenStream=3306
    [Install]
    WantedBy=sockets.target
    UNIT
    cat > /etc/systemd/system/db-relay.service <<'UNIT'
    [Unit]
    Requires=db-relay.socket
    After=db-relay.socket
    [Service]
    ExecStart=/usr/lib/systemd/systemd-socket-proxyd ${aws_db_instance.main.address}:3306
    DynamicUser=yes
    PrivateTmp=yes
    UNIT
    systemctl daemon-reload
    systemctl enable --now db-relay.socket
    echo latest > /etc/dnf/vars/releasever
    dnf -y install dnf-automatic
    systemctl enable --now dnf-automatic-install.timer
  EOT

  # A newer image must not rebuild the relay on every apply.
  lifecycle {
    ignore_changes = [ami]
  }

  tags = {
    Name = "${local.name_prefix}-db-relay"
  }
}

# A fixed address, so the host in a researcher's tool survives a rebuild.
resource "aws_eip" "relay" {
  count    = local.relay_count
  domain   = "vpc"
  instance = aws_instance.relay[0].id

  tags = {
    Name = "${local.name_prefix}-db-relay"
  }
}

# The app servers add and remove single addresses on the relay's group
# (api/chatbot/services/db_firewall.py). Only that group; the describe calls
# take no resource.
resource "aws_iam_role_policy" "eb_instance_relay_firewall" {
  count = local.relay_count
  name  = "${local.name_prefix}-db-relay-firewall"
  role  = aws_iam_role.eb_instance_role.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ChangeRelayInboundRules"
        Effect   = "Allow"
        Action   = ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress"]
        Resource = aws_security_group.relay[0].arn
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
