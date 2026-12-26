variable "bucket_name" {
  description = "Name of the snapshot bucket. Must be unique across all of Arbutus object storage."
  type        = string
  default     = "ctb-gerope-hons-snapshots"
}

variable "tooling_volume_size" {
  description = "Size of the tooling volume in GB. It can grow later, but never shrink."
  type        = number
  default     = 50
}
