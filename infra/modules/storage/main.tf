variable "prefix" { type = string }
variable "reader" { type = string }
variable "trainer" { type = string }
variable "publisher" { type = string }
variable "nodes" { type = string }

resource "yandex_storage_bucket" "data" {
  bucket = "${var.prefix}-dvc"
  versioning {
    enabled = true
  }
  anonymous_access_flags {
    read        = false
    list        = false
    config_read = false
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "yandex_storage_bucket_iam_binding" "read" {
  bucket  = yandex_storage_bucket.data.bucket
  role    = "storage.viewer"
  members = ["serviceAccount:${var.reader}"]
}

resource "yandex_storage_bucket_iam_binding" "write" {
  bucket  = yandex_storage_bucket.data.bucket
  role    = "storage.editor"
  members = ["serviceAccount:${var.trainer}"]
}

resource "yandex_container_registry" "images" {
  name = "${var.prefix}-images"
}

resource "yandex_container_registry_iam_binding" "pull" {
  registry_id = yandex_container_registry.images.id
  role        = "container-registry.images.puller"
  members     = ["serviceAccount:${var.nodes}"]
}

resource "yandex_container_registry_iam_binding" "push" {
  registry_id = yandex_container_registry.images.id
  role        = "container-registry.images.pusher"
  members     = ["serviceAccount:${var.publisher}"]
}

output "bucket" { value = yandex_storage_bucket.data.bucket }
output "registry" { value = yandex_container_registry.images.id }
