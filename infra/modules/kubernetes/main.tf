variable "name" { type = string }
variable "folder_id" { type = string }
variable "zone" { type = string }
variable "network" { type = string }
variable "subnet" { type = string }
variable "security_group" { type = string }
variable "nodes_sa" { type = string }
variable "log_group" { type = string }
variable "cpu_count" { type = number }
variable "cpu_max_count" { type = number }
variable "gpu" {
  type = object({ platform = string, cores = number, memory = number, count = number })
}

resource "yandex_iam_service_account" "master" {
  name = "${var.name}-master"
}

resource "yandex_resourcemanager_folder_iam_member" "master" {
  for_each  = toset(["k8s.clusters.agent", "vpc.publicAdmin", "load-balancer.admin", "logging.writer"])
  folder_id = var.folder_id
  role      = each.key
  member    = "serviceAccount:${yandex_iam_service_account.master.id}"
}

resource "yandex_kubernetes_cluster" "main" {
  name                    = var.name
  network_id              = var.network
  network_policy_provider = "CALICO"
  service_account_id      = yandex_iam_service_account.master.id
  node_service_account_id = var.nodes_sa
  cluster_ipv4_range      = "10.112.0.0/16"
  service_ipv4_range      = "10.96.0.0/16"

  master {
    public_ip          = true
    security_group_ids = [var.security_group]
    zonal {
      zone      = var.zone
      subnet_id = var.subnet
    }
    master_logging {
      enabled                = true
      log_group_id           = var.log_group
      kube_apiserver_enabled = true
      events_enabled         = true
    }
  }
  depends_on = [yandex_resourcemanager_folder_iam_member.master]
}

locals {
  cpu = { platform = "standard-v3", cores = 4, memory = 16, count = var.cpu_count }
  # GPU добавляется только после проверки квоты и выбора доступной платформы.
  pools = merge({ cpu = local.cpu }, var.gpu == null ? {} : { gpu = var.gpu })
}

resource "yandex_kubernetes_node_group" "pool" {
  for_each    = local.pools
  cluster_id  = yandex_kubernetes_cluster.main.id
  name        = "${var.name}-${each.key}"
  node_labels = { hardware = each.key }
  node_taints = each.key == "gpu" ? ["hardware=gpu:NoSchedule"] : []

  instance_template {
    platform_id = each.value.platform
    network_interface {
      nat                = false
      subnet_ids         = [var.subnet]
      security_group_ids = [var.security_group]
    }
    resources {
      cores  = each.value.cores
      memory = each.value.memory
      gpus   = each.key == "gpu" ? 1 : null
    }
    dynamic "gpu_settings" {
      for_each = each.key == "gpu" ? [1] : []
      content {
        gpu_environment = "runc_drivers_cuda"
      }
    }
    boot_disk {
      type = "network-ssd"
      size = 96
    }
    container_runtime {
      type = "containerd"
    }
  }
  scale_policy {
    # HPA создаёт pod, а автомасштабирование добавляет узел при нехватке ресурсов.
    dynamic "auto_scale" {
      for_each = each.key == "cpu" ? [1] : []
      content {
        min     = var.cpu_count
        initial = var.cpu_count
        max     = var.cpu_max_count
      }
    }
    dynamic "fixed_scale" {
      for_each = each.key == "gpu" ? [1] : []
      content {
        size = each.value.count
      }
    }
  }
  allocation_policy {
    location {
      zone = var.zone
    }
  }
}

output "cluster_id" { value = yandex_kubernetes_cluster.main.id }
