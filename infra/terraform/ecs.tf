resource "aws_ecs_cluster" "this" {
  name = "${var.project_name}-cluster"
}

# --- Security groups ---

resource "aws_security_group" "alb" {
  name_prefix = "${var.project_name}-alb-"
  vpc_id      = module.vpc.vpc_id

  ingress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  ingress {
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "backend" {
  name_prefix = "${var.project_name}-backend-"
  vpc_id      = module.vpc.vpc_id

  ingress {
    from_port       = 8000
    to_port         = 8000
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id, aws_security_group.frontend.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "frontend" {
  name_prefix = "${var.project_name}-frontend-"
  vpc_id      = module.vpc.vpc_id

  ingress {
    from_port       = 3000
    to_port         = 3000
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# --- Load balancer ---

resource "aws_lb" "this" {
  name                       = "${var.project_name}-alb"
  internal                   = false
  load_balancer_type         = "application"
  drop_invalid_header_fields = true
  enable_deletion_protection = var.enable_alb_deletion_protection
  security_groups            = [aws_security_group.alb.id]
  subnets                    = module.vpc.public_subnets
}

resource "aws_lb_target_group" "backend" {
  name        = "${var.project_name}-backend-tg"
  port        = 8000
  protocol    = "HTTP"
  vpc_id      = module.vpc.vpc_id
  target_type = "ip"
  health_check {
    path = "/health"
  }
}

resource "aws_lb_target_group" "frontend" {
  name        = "${var.project_name}-frontend-tg"
  port        = 3000
  protocol    = "HTTP"
  vpc_id      = module.vpc.vpc_id
  target_type = "ip"
  health_check {
    path = "/login"
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type = "redirect"
    redirect {
      port        = "443"
      protocol    = "HTTPS"
      status_code = "HTTP_301"
    }
  }
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.this.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.acm_certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.frontend.arn
  }
}

# AWS ALB supports at most 5 path_pattern values per listener rule; split exact collection & subpath routes cleanly.
resource "aws_lb_listener_rule" "api_core" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 100

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.backend.arn
  }

  condition {
    path_pattern {
      values = ["/auth/*", "/products", "/products/*", "/transactions", "/transactions/*"]
    }
  }
}

resource "aws_lb_listener_rule" "api_social" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 101

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.backend.arn
  }

  condition {
    path_pattern {
      values = ["/chat/*", "/notifications", "/notifications/*", "/saved-searches", "/saved-searches/*"]
    }
  }
}

resource "aws_lb_listener_rule" "api_trust_and_media" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 102

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.backend.arn
  }

  condition {
    path_pattern {
      values = ["/reviews", "/reviews/*", "/reports", "/reports/*", "/users/*"]
    }
  }
}

resource "aws_lb_listener_rule" "api_admin_and_ops" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 103

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.backend.arn
  }

  condition {
    path_pattern {
      values = ["/ai/*", "/uploads/*", "/admin/*", "/health"]
    }
  }
}

# --- IAM ---

resource "aws_iam_role" "ecs_execution" {
  name = "${var.project_name}-ecs-execution"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "ecs_execution" {
  role       = aws_iam_role.ecs_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

locals {
  ecs_secret_arns = compact([
    var.db_url_secret_arn,
    var.jwt_secret_arn,
    var.handshake_secret_arn,
    var.voice_encryption_key_arn,
    var.voice_encryption_old_keys_arn,
    var.supabase_key_secret_arn,
    var.supabase_anon_key_secret_arn,
    var.supabase_service_role_key_secret_arn,
    var.redis_url_secret_arn,
  ])
  api_internal_base = var.api_internal_base != "" ? var.api_internal_base : "http://backend.${var.project_name}.local:8000"
}

resource "aws_service_discovery_private_dns_namespace" "internal" {
  name = "${var.project_name}.local"
  vpc  = module.vpc.vpc_id
}

resource "aws_service_discovery_service" "backend" {
  name = "backend"
  dns_config {
    namespace_id = aws_service_discovery_private_dns_namespace.internal.id
    dns_records {
      ttl  = 10
      type = "A"
    }
    routing_policy = "MULTIVALUE"
  }
  health_check_custom_config {
    failure_threshold = 1
  }
}

resource "aws_iam_role_policy" "ecs_execution_secrets" {
  count = length(local.ecs_secret_arns) > 0 ? 1 : 0
  name  = "${var.project_name}-ecs-secrets"
  role  = aws_iam_role.ecs_execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = local.ecs_secret_arns
    }]
  })
}

resource "aws_cloudwatch_log_group" "backend" {
  name              = "/ecs/${var.project_name}-backend"
  retention_in_days = 30
}

resource "aws_cloudwatch_log_group" "frontend" {
  name              = "/ecs/${var.project_name}-frontend"
  retention_in_days = 30
}

# --- Task definitions & services ---

resource "aws_ecs_task_definition" "backend" {
  family                   = "${var.project_name}-backend"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                       = "512"
  memory                    = "1024"
  execution_role_arn        = aws_iam_role.ecs_execution.arn

  container_definitions = jsonencode([{
    name  = "backend"
    image = var.backend_image
    portMappings = [{ containerPort = 8000 }]
    environment = concat(
      [
        { name = "ENV", value = "production" },
        { name = "STORAGE_BACKEND", value = "supabase" },
        { name = "SUPABASE_URL", value = var.supabase_url },
        { name = "SUPABASE_BUCKET", value = var.supabase_bucket },
        { name = "AUTH_COOKIE_SAMESITE", value = "lax" },
        { name = "CORS_ORIGINS", value = jsonencode(var.frontend_origins) },
        { name = "TRUSTED_PROXIES", value = jsonencode(var.trusted_proxies) },
      ],
      var.redis_url_secret_arn == "" ? [
        { name = "REDIS_URL", value = "rediss://${aws_elasticache_replication_group.redis.primary_endpoint_address}:6379/0" }
      ] : []
    )
    secrets = concat(
      [
        { name = "DATABASE_URL", valueFrom = var.db_url_secret_arn },
        { name = "JWT_SECRET", valueFrom = var.jwt_secret_arn },
      ],
      var.handshake_secret_arn != "" ? [{ name = "HANDSHAKE_SECRET", valueFrom = var.handshake_secret_arn }] : [],
      var.voice_encryption_key_arn != "" ? [{ name = "VOICE_ENCRYPTION_KEY", valueFrom = var.voice_encryption_key_arn }] : [],
      var.voice_encryption_old_keys_arn != "" ? [{ name = "VOICE_ENCRYPTION_OLD_KEYS", valueFrom = var.voice_encryption_old_keys_arn }] : [],
      var.supabase_key_secret_arn != "" ? [{ name = "SUPABASE_KEY", valueFrom = var.supabase_key_secret_arn }] : [],
      var.supabase_anon_key_secret_arn != "" ? [{ name = "SUPABASE_ANON_KEY", valueFrom = var.supabase_anon_key_secret_arn }] : [],
      var.supabase_service_role_key_secret_arn != "" ? [{ name = "SUPABASE_SERVICE_ROLE_KEY", valueFrom = var.supabase_service_role_key_secret_arn }] : [],
      var.redis_url_secret_arn != "" ? [{ name = "REDIS_URL", valueFrom = var.redis_url_secret_arn }] : []
    )
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = "/ecs/${var.project_name}-backend"
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "backend"
      }
    }
  }])
}

resource "aws_ecs_service" "backend" {
  name            = "${var.project_name}-backend"
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.backend.arn
  desired_count   = 2
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = module.vpc.private_subnets
    security_groups  = [aws_security_group.backend.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.backend.arn
    container_name   = "backend"
    container_port   = 8000
  }

  service_registries {
    registry_arn = aws_service_discovery_service.backend.arn
  }

  depends_on = [aws_lb_listener.https]
}

resource "aws_ecs_task_definition" "frontend" {
  family                   = "${var.project_name}-frontend"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                       = "256"
  memory                    = "512"
  execution_role_arn        = aws_iam_role.ecs_execution.arn

  container_definitions = jsonencode([{
    name  = "frontend"
    image = var.frontend_image
    portMappings = [{ containerPort = 3000 }]
    environment = [
      # Runtime proxy destination for Next.js /api/* rewrites over VPC Cloud Map (no NAT hairpin / ACM mismatch)
      { name = "API_INTERNAL_BASE", value = local.api_internal_base }
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = "/ecs/${var.project_name}-frontend"
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "frontend"
      }
    }
  }])
}

resource "aws_ecs_service" "frontend" {
  name            = "${var.project_name}-frontend"
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.frontend.arn
  desired_count   = 2
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = module.vpc.private_subnets
    security_groups  = [aws_security_group.frontend.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.frontend.arn
    container_name   = "frontend"
    container_port   = 3000
  }

  depends_on = [aws_lb_listener.https]
}
