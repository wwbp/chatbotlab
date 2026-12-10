# -----------------------------------------------------------------------------
# bastion.tf — SSH tunnel to the private database, for a person's own SQL tool
#
#   laptop (any SQL tool, "SSH tunnel" tab) ──22──▶ bastion ──3306──▶ database
#
# The database stays private. The bastion exists only while
# bastion_public_keys is not empty. It has no AWS permissions and no key pair;
# each listed key may forward to the database port and do nothing else (no
# shell). Changing bastion_allowed_cidrs updates one firewall rule in place;
# changing the keys rebuilds the bastion (seconds; its address stays, its SSH
# host key changes). Neither touches the application or the database.
# -----------------------------------------------------------------------------

locals {
  bastion_count = length(var.bastion_public_keys) > 0 ? 1 : 0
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
  name        = "${local.name_prefix}-bastion"
  description = "I allow SSH to the database bastion from the listed addresses only."
  vpc_id      = aws_vpc.main.id

  ingress {
    description = "SSH from the addresses in bastion_allowed_cidrs"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = var.bastion_allowed_cidrs
  }

  egress {
    description = "I allow outbound traffic so the bastion can reach the database and its security updates"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name = "${local.name_prefix}-bastion-sg"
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

  # The user `tunnel` has no shell, and each key is limited to forwarding to
  # the database port. Security updates install themselves.
  user_data = <<-EOT
    #!/bin/bash
    set -eu
    useradd --create-home --shell /sbin/nologin tunnel
    install -d -m 700 -o tunnel -g tunnel /home/tunnel/.ssh
    cat > /home/tunnel/.ssh/authorized_keys <<'KEYS'
    %{for key in var.bastion_public_keys~}
    restrict,port-forwarding,permitopen="${aws_db_instance.main.address}:3306" ${key}
    %{endfor~}
    KEYS
    chown tunnel:tunnel /home/tunnel/.ssh/authorized_keys
    chmod 600 /home/tunnel/.ssh/authorized_keys
    echo latest > /etc/dnf/vars/releasever
    dnf -y install dnf-automatic
    systemctl enable --now dnf-automatic-install.timer
  EOT

  # A newer image must not rebuild the bastion on every apply.
  lifecycle {
    ignore_changes = [ami]
  }

  tags = {
    Name = "${local.name_prefix}-bastion"
  }
}

# A fixed address, so the host in a researcher's tool survives a rebuild.
resource "aws_eip" "bastion" {
  count    = local.bastion_count
  domain   = "vpc"
  instance = aws_instance.bastion[0].id

  tags = {
    Name = "${local.name_prefix}-bastion"
  }
}
