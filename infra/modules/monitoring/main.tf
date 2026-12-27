variable "name" { type = string }

resource "yandex_logging_group" "cluster" {
  name = "${var.name}-logs"
}

output "log_group" { value = yandex_logging_group.cluster.id }
