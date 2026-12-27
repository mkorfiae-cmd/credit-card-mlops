terraform {
  required_version = ">= 1.10, < 2.0"
  required_providers {
    yandex = {
      source  = "yandex-cloud/yandex"
      version = "0.216.0"
    }
  }

  # Передать имя бакета через init -backend-config="bucket=..." после bootstrap.
  backend "s3" {
    endpoints                   = { s3 = "https://storage.yandexcloud.net" }
    region                      = "ru-central1"
    key                         = "credit/production/terraform.tfstate"
    use_lockfile                = true
    skip_credentials_validation = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
    skip_s3_checksum            = true
    use_path_style              = true
  }
}

variable "folder_id" { type = string }
variable "zone" { type = string }
variable "nodes_sa" { type = string }
variable "allowed_cidrs" { type = list(string) }
variable "gpu" {
  type    = object({ platform = string, cores = number, memory = number, count = number })
  default = null
}

provider "yandex" {
  folder_id = var.folder_id
  zone      = var.zone
}

locals {
  name = "scoring-production"
}

module "vpc" {
  source        = "../../modules/vpc"
  name          = local.name
  zone          = var.zone
  cidr          = "10.20.0.0/24"
  allowed_cidrs = var.allowed_cidrs
}

module "monitoring" {
  source = "../../modules/monitoring"
  name   = local.name
}

module "kubernetes" {
  source         = "../../modules/kubernetes"
  name           = local.name
  folder_id      = var.folder_id
  zone           = var.zone
  nodes_sa       = var.nodes_sa
  network        = module.vpc.network
  subnet         = module.vpc.subnet
  security_group = module.vpc.security_group
  log_group      = module.monitoring.log_group
  cpu_count      = 3
  cpu_max_count  = 4
  gpu            = var.gpu
}

output "cluster_id" { value = module.kubernetes.cluster_id }
