#!/bin/bash
set -e

PROJECT_DIR="/home/beck/matter-watchdog"
cd "$PROJECT_DIR"

# pull first, while everything still runs: the devices are only unwatched for the restart itself
echo "Pulling latest container images..."
docker compose pull

echo "Stopping existing containers cleanly..."
# 'down' removes network bindings, frees up /dev/ttyUSB0 and DBus sockets, 
# and prevents container name conflicts before updating.
docker compose down

echo "Starting updated services..."
docker compose up -d

echo "Pruning old, unused images..."
docker image prune -f

