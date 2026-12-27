variable "name" { type = string }
variable "zone" { type = string }
variable "cidr" { type = string }
variable "allowed_cidrs" {
  type = list(string)
  validation {
    condition     = length(var.allowed_cidrs) > 0 && alltrue([for cidr in var.allowed_cidrs : can(cidrnetmask(cidr)) && !endswith(cidr, "/0")])
    error_message = "Укажите сети администратора и CI, доступ со всего интернета запрещён."
  }
}

resource "yandex_vpc_network" "main" {
  name = var.name
}

# Узлы получают исходящий доступ без публичных IP.
resource "yandex_vpc_gateway" "nat" {
  name = "${var.name}-nat"
  shared_egress_gateway {}
}

resource "yandex_vpc_route_table" "routes" {
  network_id = yandex_vpc_network.main.id
  static_route {
    destination_prefix = "0.0.0.0/0"
    gateway_id         = yandex_vpc_gateway.nat.id
  }
}

resource "yandex_vpc_subnet" "nodes" {
  name           = "${var.name}-nodes"
  network_id     = yandex_vpc_network.main.id
  zone           = var.zone
  v4_cidr_blocks = [var.cidr]
  route_table_id = yandex_vpc_route_table.routes.id
}

resource "yandex_vpc_security_group" "cluster" {
  name       = "${var.name}-internal"
  network_id = yandex_vpc_network.main.id

  ingress {
    protocol          = "ANY"
    predefined_target = "self_security_group"
    from_port         = 0
    to_port           = 65535
  }
  ingress {
    protocol       = "ANY"
    v4_cidr_blocks = ["10.112.0.0/16", "10.96.0.0/16", var.cidr]
    from_port      = 0
    to_port        = 65535
  }
  ingress {
    protocol          = "TCP"
    predefined_target = "loadbalancer_healthchecks"
    from_port         = 0
    to_port           = 65535
  }
  ingress {
    protocol       = "TCP"
    v4_cidr_blocks = var.allowed_cidrs
    port           = 443
  }
  ingress {
    protocol       = "TCP"
    v4_cidr_blocks = var.allowed_cidrs
    from_port      = 30000
    to_port        = 32767
  }
  egress {
    protocol       = "ANY"
    v4_cidr_blocks = ["0.0.0.0/0"]
    from_port      = 0
    to_port        = 65535
  }
}

output "network" { value = yandex_vpc_network.main.id }
output "subnet" { value = yandex_vpc_subnet.nodes.id }
output "security_group" { value = yandex_vpc_security_group.cluster.id }
