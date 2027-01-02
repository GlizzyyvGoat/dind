export REPOSITORY=github
export PATH=/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin
LOG=/workspaces/$REPOSITORY/poststart.log
exec >> $LOG 2>&1
echo "==== postStart $(date)"
df -h / /tmp /workspaces || true
free -g || true

rm --force /var/run/docker.pid
rm --force /var/run/docker/containerd/containerd.pid

sysctl --write net.ipv4.ip_forward=1
sysctl --write net.ipv6.conf.all.forwarding=1

ethtool --features eth0 rx-udp-gro-forwarding on
ethtool --features eth0 rx-gro-list off

# small swap only (16G swap was filling the 32GB disk)
swapoff /tmp/swap 2>/dev/null
rm --force /tmp/swap
fallocate --length 2G /tmp/swap && chmod 600 /tmp/swap && mkswap /tmp/swap && swapon /tmp/swap

nohup dockerd --seccomp-profile unconfined --experimental > /workspaces/$REPOSITORY/dockerd.log 2>&1 &
(
  for i in $(seq 1 90); do docker info >/dev/null 2>&1 && break; sleep 2; done
  echo "docker ready: $(docker info --format '{{.ServerVersion}}' 2>&1)"
  for t in 1 2 3; do
    docker compose --file /workspaces/$REPOSITORY/windows/windows.yaml up -d && break
    echo "compose attempt $t failed"; sleep 15
  done
  sleep 60
  docker ps -a
  docker logs --tail 30 windows
  df -h /workspaces
) >> $LOG 2>&1 &
