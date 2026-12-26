# The scripts in cluster/kubernetes read the addresses and the volume ID.

locals {
  data_private_ips = { for p in openstack_networking_port_v2.data : p.name => p.all_fixed_ips[0] }
}

output "tooling_public_ip" {
  value = openstack_networking_floatingip_v2.tooling.address
}

output "tooling_private_ip" {
  value = openstack_networking_port_v2.tooling.all_fixed_ips[0]
}

output "tooling_volume_id" {
  value = openstack_compute_volume_attach_v2.tooling.volume_id
}

output "data_private_ips" {
  value = local.data_private_ips
}

output "ssh_tooling" {
  value = "ssh ubuntu@${openstack_networking_floatingip_v2.tooling.address}"
}

output "ssh_data" {
  value = { for name, ip in local.data_private_ips : name => "ssh -J ubuntu@${openstack_networking_floatingip_v2.tooling.address} ubuntu@${ip}" }
}
