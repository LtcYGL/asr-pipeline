#!/bin/bash
set -x
cp /etc/systemd/system/docker.service.d/proxy.conf /root/docker-proxy.conf.bak
cat > /etc/systemd/system/docker.service.d/proxy.conf <<'CONF'
# 2026-11-26: mihomo 节点整体失效，dockerd 走代理导致所有镜像拉取 EOF；直连 + registry mirror 可用
[Service]
Environment="NO_PROXY=localhost,127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,.local,.lan"
CONF
systemctl daemon-reload
systemctl restart docker
sleep 6
docker ps --format '{{.Names}}' | wc -l
timeout 90 docker pull hello-world:latest 2>&1 | tail -2
