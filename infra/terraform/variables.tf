variable "aws_region" {
  default = "ap-south-1"
}

variable "project_name" {
  default = "productxchange"
}

variable "environment" {
  default = "production"
}

variable "db_username" {
  default = "productxchange"
}

variable "db_password" {
  description = "Leave blank (recommended) to use RDS Secrets Manager managed master password; never commit a real value."
  default     = ""
  sensitive   = true
}

variable "redis_node_type" {
  description = "ElastiCache Redis node type for shared multi-task rate limits, OTPs, WS tickets, and pub/sub."
  default     = "cache.t4g.micro"
}

variable "enable_alb_deletion_protection" {
  description = "Prevent accidental deletion of the production Application Load Balancer."
  type        = bool
  default     = true
}

variable "db_instance_class" {
  default = "db.t4g.micro" # bump to db.t4g.small+ once you have real traffic
}

variable "backend_image" {
  description = "ECR image URI for the backend, set by CI after build+push"
  default     = ""
}

variable "frontend_image" {
  description = "ECR image URI for the frontend, set by CI after build+push"
  default     = ""
}

variable "api_internal_base" {
  description = "Optional override for Next.js server-side /api/* proxy destination (defaults to VPC Cloud Map http://backend.<project>.local:8000)."
  default     = ""
}

variable "acm_certificate_arn" {
  description = "ACM TLS certificate ARN for ALB HTTPS listener."
  default     = ""
}

variable "db_url_secret_arn" {
  description = "AWS Secrets Manager ARN containing a full DATABASE_URL URI (postgresql+psycopg2://... with sslmode=require). Note: RDS manage_master_user_password stores JSON {username,password}, not a URI."
  default     = ""
}

variable "jwt_secret_arn" {
  description = "AWS Secrets Manager ARN containing JWT_SECRET (32+ random chars)."
  default     = ""
}

variable "handshake_secret_arn" {
  description = "AWS Secrets Manager ARN containing dedicated HANDSHAKE_SECRET."
  default     = ""
}

variable "voice_encryption_key_arn" {
  description = "AWS Secrets Manager ARN containing dedicated VOICE_ENCRYPTION_KEY (32+ random chars) for AES-256-GCM voice notes."
  default     = ""
}

variable "voice_encryption_old_keys_arn" {
  description = "Optional AWS Secrets Manager ARN containing comma-separated VOICE_ENCRYPTION_OLD_KEYS for seamless key rotation."
  default     = ""
}

variable "frontend_origins" {
  description = "Allowed frontend CORS origins."
  type        = list(string)
  default     = ["https://productxchange.vercel.app"]
}

variable "supabase_url" {
  default = ""
}

variable "supabase_bucket" {
  default = "products"
}

variable "supabase_key_secret_arn" {
  description = "Legacy AWS Secrets Manager ARN containing SUPABASE_KEY."
  default     = ""
}

variable "supabase_anon_key_secret_arn" {
  description = "AWS Secrets Manager ARN containing SUPABASE_ANON_KEY for Auth endpoints."
  default     = ""
}

variable "supabase_service_role_key_secret_arn" {
  description = "AWS Secrets Manager ARN containing server-only SUPABASE_SERVICE_ROLE_KEY for Storage writes/deletes."
  default     = ""
}

variable "redis_url_secret_arn" {
  description = "AWS Secrets Manager ARN containing REDIS_URL for shared multi-task rate limits, WS pub/sub, and token blacklist."
  default     = ""
}

variable "trusted_proxies" {
  description = "Trusted reverse-proxy IPs/CIDRs (e.g. ALB subnet IPs) allowed to set X-Forwarded-For."
  type        = list(string)
  default     = ["10.0.1.0/24", "10.0.2.0/24"]
}
