#!/usr/bin/env bash
# Runs as root through cloud-init on the dedicated Ubuntu production VM.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

admin_cidr=${1:?Pass the administrator IPv4 CIDR}
apt-get update
apt-get install -y ca-certificates curl ufw unattended-upgrades fail2ban

install -d -m 0755 /etc/apt/keyrings
curl --fail --silent --show-error --location --retry 3 \
  https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod 0644 /etc/apt/keyrings/docker.asc
# shellcheck source=/dev/null
. /etc/os-release
cat >/etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: ${UBUNTU_CODENAME:-$VERSION_CODENAME}
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

cat >/etc/ssh/sshd_config.d/00-rahulmirji.conf <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
MaxAuthTries 3
X11Forwarding no
AllowTcpForwarding local
ClientAliveInterval 300
ClientAliveCountMax 2
EOF
sshd -t
systemctl reload ssh

cat >/etc/apt/apt.conf.d/52-rahulmirji-security <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
Unattended-Upgrade::Automatic-Reboot "false";
EOF
cat >/etc/fail2ban/jail.d/sshd.local <<'EOF'
[sshd]
enabled = true
backend = systemd
maxretry = 5
bantime = 3600
EOF
cat >/etc/sysctl.d/60-rahulmirji.conf <<'EOF'
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.default.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.default.send_redirects = 0
kernel.kptr_restrict = 2
kernel.dmesg_restrict = 1
EOF
sysctl --system

install -d -m 0755 /etc/docker
cat >/etc/docker/daemon.json <<'EOF'
{
  "log-driver": "local",
  "log-opts": { "max-size": "10m", "max-file": "3" },
  "live-restore": true
}
EOF
systemctl enable docker fail2ban
systemctl restart docker fail2ban

# Block container access to IMDS credentials; keep OCI DNS and host agents usable.
cat >/usr/local/sbin/rahulmirji-container-firewall <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
iptables -C DOCKER-USER -d 169.254.169.254/32 -p tcp --dport 80 -j REJECT 2>/dev/null || \
  iptables -I DOCKER-USER 1 -d 169.254.169.254/32 -p tcp --dport 80 -j REJECT
EOF
chmod 0755 /usr/local/sbin/rahulmirji-container-firewall
cat >/etc/systemd/system/rahulmirji-container-firewall.service <<'EOF'
[Unit]
Description=Restrict application container access to instance metadata
Requires=docker.service
After=docker.service ufw.service
PartOf=docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/rahulmirji-container-firewall
RemainAfterExit=yes

[Install]
WantedBy=docker.service
EOF

ufw default deny incoming
ufw default allow outgoing
ufw allow from "$admin_cidr" to any port 22 proto tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable
systemctl daemon-reload
systemctl enable --now rahulmirji-container-firewall.service

install -d -m 0755 /opt/rahulmirji /srv/rahulmirji-data
install -d -m 0700 /etc/rahulmirji
touch /var/lib/rahulmirji-host-ready
