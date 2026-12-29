# Database stays private — only reachable from the backend's security group, never public.

resource "aws_security_group" "db" {
  name_prefix = "${var.project_name}-db-"
  vpc_id      = module.vpc.vpc_id

  ingress {
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.backend.id]
  }

  egress {
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = [module.vpc.vpc_cidr_block]
  }
}

resource "aws_db_subnet_group" "this" {
  name       = "${var.project_name}-db-subnets"
  subnet_ids = module.vpc.private_subnets
}

resource "aws_db_parameter_group" "postgres" {
  name   = "${var.project_name}-${var.environment}-pg16"
  family = "postgres16"

  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }
}

resource "aws_db_instance" "postgres" {
  identifier                  = "${var.project_name}-${var.environment}"
  engine                      = "postgres"
  engine_version              = "16.4" # RDS PostgreSQL 16 supports the postgis extension
  instance_class              = var.db_instance_class
  allocated_storage           = 20
  max_allocated_storage       = 100
  storage_encrypted           = true
  auto_minor_version_upgrade  = true
  db_name                     = "productxchange"
  username                    = var.db_username
  manage_master_user_password = var.db_password == "" ? true : null
  password                    = var.db_password != "" ? var.db_password : null
  parameter_group_name        = aws_db_parameter_group.postgres.name
  db_subnet_group_name        = aws_db_subnet_group.this.name
  vpc_security_group_ids      = [aws_security_group.db.id]
  publicly_accessible         = false
  skip_final_snapshot         = false
  final_snapshot_identifier   = "${var.project_name}-final-snapshot"
  backup_retention_period     = 7
  deletion_protection         = true

  tags = {
    Project     = var.project_name
    Environment = var.environment
  }
}

# After the instance is up, connect once and run:
#   CREATE EXTENSION IF NOT EXISTS postgis;
#   CREATE EXTENSION IF NOT EXISTS vector;
# (Alembic's initial migration does this automatically on first `alembic upgrade head`
# against this instance, as long as the DB user has rds_superuser — RDS grants this by default.)
