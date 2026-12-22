# Storage that outlives the cluster: the snapshot bucket and the tooling volume.

variable "bucket_name" {
  description = "Must be unique across all of Arbutus object storage."
  type        = string
  default     = "ctb-gerope-hons-snapshots"
}

resource "openstack_objectstorage_container_v1" "snapshots" {
  name = var.bucket_name

  lifecycle {
    prevent_destroy = true
  }
}

variable "tooling_volume_size" {
  description = "Size of the tooling volume in GB. It can grow later, but never shrink."
  type        = number
  default     = 50
}

# Everything worth keeping on the tooling VM: repository, data and results.
resource "openstack_blockstorage_volume_v3" "tooling" {
  name                 = "hons-tooling-data"
  size                 = var.tooling_volume_size
  enable_online_resize = true

  lifecycle {
    prevent_destroy = true
  }
}

output "bucket_name" {
  value = openstack_objectstorage_container_v1.snapshots.name
}
