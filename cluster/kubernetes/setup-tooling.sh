#!/usr/bin/env bash
# Prepare the tooling VM to run the project's Python code against the cluster.
set -euo pipefail

REPO_URL="https://github.com/STASER-Lab/Patrik-HonoursThesis.git"
SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=10)

cd "$(dirname "$0")"
TOOLING_PUBLIC=$(tofu -chdir=../opentofu output -raw tooling_public_ip)
VOLUME_ID=$(tofu -chdir=../opentofu output -raw tooling_volume_id)

ssh "${SSH_OPTS[@]}" "ubuntu@$TOOLING_PUBLIC" bash -s -- "$REPO_URL" "$VOLUME_ID" <<'REMOTE'
set -euo pipefail
REPO_URL=$1
VOLUME_ID=$2
REPO=/data/Patrik-HonoursThesis
k() { sudo k3s kubectl "$@"; }

echo "==> Persistent volume at /data"
# Found by its OpenStack ID, never by a name like /dev/vdb, which could be the scratch
# disk. The disk's serial number holds the first 20 characters of the ID.
DEVICE=""
for _ in $(seq 1 30); do
  DEVICE=$(find /dev/disk/by-id -name "*${VOLUME_ID:0:20}*" ! -name '*-part*' -print -quit 2>/dev/null) || true
  [ -n "$DEVICE" ] && break
  sleep 2
done
[ -n "$DEVICE" ] || { echo "Volume $VOLUME_ID is not attached" >&2; exit 1; }
DEVICE=$(readlink -f "$DEVICE")

if ! mountpoint -q /data; then
  # Only a blank disk is formatted. If wipefs fails, the script stops here.
  SIGNATURES=$(sudo wipefs --no-act "$DEVICE")
  if [ -z "$SIGNATURES" ]; then
    echo "Blank volume: formatting $DEVICE"
    sudo mkfs.ext4 -q -m 0 -L tooling-data "$DEVICE" </dev/null
  fi
  UUID=$(sudo blkid -p -s UUID -o value "$DEVICE")
  grep -q "^UUID=$UUID " /etc/fstab ||
    echo "UUID=$UUID /data ext4 defaults,noatime,nofail 0 2" | sudo tee -a /etc/fstab >/dev/null
  sudo mkdir -p /data
  sudo systemctl daemon-reload
  sudo mount /data
fi
MOUNTED=$(findmnt -n -o SOURCE --mountpoint /data)
[ "$MOUNTED" = "$DEVICE" ] || { echo "/data is $MOUNTED, not the volume $DEVICE" >&2; exit 1; }
sudo resize2fs "$DEVICE" # does nothing unless the volume has grown
# Read 8 MB ahead: each request to the network volume waits for a round trip, and the
# default 128 KB made reading files about 10 times slower. Lost when the VM reboots.
sudo blockdev --setra 16384 "$DEVICE"
sudo chown ubuntu:ubuntu /data
df -h /data

echo "==> Python 3.14"
if ! command -v python3.14 >/dev/null; then
  sudo add-apt-repository -y ppa:deadsnakes/ppa
  sudo apt-get install -y python3.14 python3.14-venv
fi

echo "==> Repository in $REPO"
sudo install -d -o ubuntu -g ubuntu "$REPO"
if [ -d "$REPO/.git" ]; then
  git -C "$REPO" pull --ff-only
else
  git clone "$REPO_URL" "$REPO"
fi
cd "$REPO"
[ -d .venv ] || python3.14 -m venv .venv
.venv/bin/pip install -q -r requirements.lock
.venv/bin/pip install -q -e . --no-deps

echo "==> Rally: Python 3.13 + esrally 2.13.0 in ~/.venvs/esrally"
# esrally does not support Python 3.14 yet, so it gets its own venv.
if ! command -v python3.13 >/dev/null; then
  sudo add-apt-repository -y ppa:deadsnakes/ppa
fi
sudo apt-get install -y python3.13 python3.13-venv python3.13-dev build-essential
[ -d ~/.venvs/esrally ] || python3.13 -m venv ~/.venvs/esrally
~/.venvs/esrally/bin/pip install -q esrally==2.13.0
~/.venvs/esrally/bin/esrally --version

echo "==> Elasticsearch connection settings in ~/es.env"
ES_HOST=hons-es-http.default.svc
ES_IP=$(k get svc hons-es-http -o jsonpath='{.spec.clusterIP}')
sudo sed -i "/ $ES_HOST\$/d" /etc/hosts
echo "$ES_IP $ES_HOST" | sudo tee -a /etc/hosts >/dev/null

install -d -m 700 ~/.es
k get secret hons-es-http-certs-public -o go-template='{{index .data "ca.crt" | base64decode}}' > ~/.es/ca.crt
PASSWORD=$(k get secret hons-es-elastic-user -o go-template='{{.data.elastic | base64decode}}')
umask 077
cat > ~/es.env <<ENV
export ES_URL=https://$ES_HOST:9200
export ES_USER=elastic
export ES_PASSWORD=$PASSWORD
export ES_CA_CERTS=$HOME/.es/ca.crt
ENV

echo "==> Connecting with ingest.load.connect.client()"
# shellcheck disable=SC1090
source ~/es.env
.venv/bin/python -c "from ingest.load.connect import client; v = client().info()['version']; print('Connected to Elasticsearch', v['number'])"
REMOTE
