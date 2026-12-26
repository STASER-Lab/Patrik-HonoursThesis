# Shared by the scripts in this folder: how to reach the VMs that OpenTofu created.
# They run on the computer that holds the OpenTofu state, not on a VM.
# shellcheck shell=bash

SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=10)

cluster_output() { tofu -chdir=../opentofu output "$@"; }

TOOLING_PUBLIC=$(cluster_output -raw tooling_public_ip)

# Run a command on the tooling VM
# shellcheck disable=SC2029
tooling() { ssh "${SSH_OPTS[@]}" "ubuntu@$TOOLING_PUBLIC" "$@"; }

# Run a command on a data VM, given its private address. Only the tooling VM is public,
# so the connection goes through it
# shellcheck disable=SC2029
data_vm() {
  local ip=$1
  shift
  ssh "${SSH_OPTS[@]}" -J "ubuntu@$TOOLING_PUBLIC" "ubuntu@$ip" "$@"
}
