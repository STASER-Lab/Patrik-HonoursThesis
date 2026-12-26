# The experiment cluster.

# --- Look up existing OpenStack resources -------------------------------------

data "openstack_networking_network_v2" "private" {
  name = var.network_name
}

data "openstack_images_image_v2" "ubuntu" {
  name        = var.image_name
  most_recent = true
}

data "openstack_compute_flavor_v2" "data" {
  name = var.data_flavor
}

data "openstack_compute_flavor_v2" "tooling" {
  name = var.tooling_flavor
}

# Created in cluster/storage, so destroying this cluster never deletes it.
data "openstack_blockstorage_volume_v3" "tooling" {
  name = var.tooling_volume_name
}

# --- Access -------------------------------------------------------------------

resource "openstack_compute_keypair_v2" "admin" {
  name       = "${var.name_prefix}-admin"
  public_key = file(pathexpand(var.public_key_path))
}

# --- Firewall -----------------------------------------------------------------

resource "openstack_networking_secgroup_v2" "ssh" {
  name        = "${var.name_prefix}-ssh"
  description = "SSH from the admin's addresses only"
}

resource "openstack_networking_secgroup_rule_v2" "ssh_in" {
  for_each          = toset(var.ssh_allowed_cidrs)
  security_group_id = openstack_networking_secgroup_v2.ssh.id
  direction         = "ingress"
  ethertype         = "IPv4"
  protocol          = "tcp"
  port_range_min    = 22
  port_range_max    = 22
  remote_ip_prefix  = each.value
}

resource "openstack_networking_secgroup_v2" "cluster" {
  name        = "${var.name_prefix}-cluster"
  description = "All traffic between cluster VMs"
}

resource "openstack_networking_secgroup_rule_v2" "cluster_in" {
  security_group_id = openstack_networking_secgroup_v2.cluster.id
  direction         = "ingress"
  ethertype         = "IPv4"
  remote_group_id   = openstack_networking_secgroup_v2.cluster.id
}

# --- Placement ----------------------------------------------------------------

# Anti-affinity: OpenStack must put every VM on a different physical server, so that no
# two compete for one. That includes the tooling VM, which sends the load. A build fails
# if too few servers are free.
resource "openstack_compute_servergroup_v2" "data" {
  name     = "${var.name_prefix}-data"
  policies = ["anti-affinity"]
}

# --- Data VMs -----------------------------------------------------------------

resource "openstack_networking_port_v2" "data" {
  count              = var.data_node_count
  name               = "${var.name_prefix}-data-${count.index + 1}"
  network_id         = data.openstack_networking_network_v2.private.id
  security_group_ids = [openstack_networking_secgroup_v2.cluster.id]
}

resource "openstack_compute_instance_v2" "data" {
  count     = var.data_node_count
  name      = "${var.name_prefix}-data-${count.index + 1}"
  image_id  = data.openstack_images_image_v2.ubuntu.id
  flavor_id = data.openstack_compute_flavor_v2.data.id
  key_pair  = openstack_compute_keypair_v2.admin.name
  user_data = file("${path.module}/cloud-init-data.yaml")

  network {
    port = openstack_networking_port_v2.data[count.index].id
  }

  scheduler_hints {
    group = openstack_compute_servergroup_v2.data.id
  }

  # Changing the first two would replace a running VM or reinstall it, and a VM cannot
  # change group. To apply a change on purpose, destroy the cluster and build it again.
  lifecycle {
    ignore_changes = [user_data, image_id, scheduler_hints]
  }
}

# --- Tooling VM ---------------------------------------------------------------

resource "openstack_networking_port_v2" "tooling" {
  name       = "${var.name_prefix}-tooling"
  network_id = data.openstack_networking_network_v2.private.id
  security_group_ids = [
    openstack_networking_secgroup_v2.cluster.id,
    openstack_networking_secgroup_v2.ssh.id,
  ]
}

resource "openstack_compute_instance_v2" "tooling" {
  name      = "${var.name_prefix}-tooling"
  image_id  = data.openstack_images_image_v2.ubuntu.id
  flavor_id = data.openstack_compute_flavor_v2.tooling.id
  key_pair  = openstack_compute_keypair_v2.admin.name
  user_data = file("${path.module}/cloud-init-tooling.yaml")

  network {
    port = openstack_networking_port_v2.tooling.id
  }

  scheduler_hints {
    group = openstack_compute_servergroup_v2.data.id
  }

  # As for the data VMs
  lifecycle {
    ignore_changes = [user_data, image_id, scheduler_hints]
  }
}

# setup-tooling.sh mounts it at /data.
resource "openstack_compute_volume_attach_v2" "tooling" {
  instance_id = openstack_compute_instance_v2.tooling.id
  volume_id   = data.openstack_blockstorage_volume_v3.tooling.id
}

resource "openstack_networking_floatingip_v2" "tooling" {
  pool = var.floating_ip_pool
}

resource "openstack_networking_floatingip_associate_v2" "tooling" {
  floating_ip = openstack_networking_floatingip_v2.tooling.address
  port_id     = openstack_networking_port_v2.tooling.id
}
