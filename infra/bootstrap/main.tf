terraform {
  required_version = ">= 1.10, < 2.0"
  required_providers {
    yandex = {
      source  = "yandex-cloud/yandex"
      version = "0.216.0"
    }
  }
}

variable "folder_id" { type = string }
variable "prefix" { type = string }

provider "yandex" {
  folder_id = var.folder_id
}

# Ключи доступа выпускаются отдельно и в состояние не попадают.
resource "yandex_iam_service_account" "identity" {
  for_each = toset(["state", "dvc-reader", "trainer", "publisher", "nodes"])
  name     = "${var.prefix}-${each.key}"
}

resource "yandex_storage_bucket" "state" {
  bucket = "${var.prefix}-tfstate"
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

resource "yandex_storage_bucket_iam_binding" "state" {
  bucket  = yandex_storage_bucket.state.bucket
  role    = "storage.editor"
  members = ["serviceAccount:${yandex_iam_service_account.identity["state"].id}"]
}

module "storage" {
  source    = "../modules/storage"
  prefix    = var.prefix
  reader    = yandex_iam_service_account.identity["dvc-reader"].id
  trainer   = yandex_iam_service_account.identity["trainer"].id
  publisher = yandex_iam_service_account.identity["publisher"].id
  nodes     = yandex_iam_service_account.identity["nodes"].id
}

output "state_bucket" { value = yandex_storage_bucket.state.bucket }
output "dvc_bucket" { value = module.storage.bucket }
output "registry_id" { value = module.storage.registry }
output "accounts" {
  value = { for name, sa in yandex_iam_service_account.identity : name => sa.id }
}
