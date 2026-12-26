# Storage that outlives the cluster: the snapshot bucket and the tooling volume.

resource "openstack_objectstorage_container_v1" "snapshots" {
  name = var.bucket_name

  lifecycle {
    prevent_destroy = true
  }
}

# Everything worth keeping on the tooling VM: repository, data and results.
# cluster/opentofu looks it up by this name.
resource "openstack_blockstorage_volume_v3" "tooling" {
  name                 = "hons-tooling-data"
  size                 = var.tooling_volume_size
  enable_online_resize = true

  lifecycle {
    prevent_destroy = true
  }
}
