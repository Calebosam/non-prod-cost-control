variable "scheduler_role_name" {
  type        = string
  description = "IAM role name of the scheduler dispatcher Lambda"
}

variable "region" {
  type        = string
  description = "AWS region"
}

variable "name_prefix" {
  type        = string
  description = "Prefix for resource naming"
}

variable "tags" {
  type        = map(string)
  default     = {}
  description = "Common tags applied to all resources"
}

variable "aurora_restop_enabled" {
  type        = bool
  default     = true
  description = "Deploy a daily re-stop check for Aurora clusters that AWS auto-restarts after 7 days"
}

variable "aurora_restop_schedule" {
  type        = string
  default     = "cron(0 9 * * ? *)"
  description = "Daily EventBridge cron expression (UTC) for the Aurora re-stop check"
}

variable "dispatcher_lambda_arn" {
  type        = string
  default     = ""
  description = "ARN of the dispatcher Lambda function (required when aurora_restop_enabled is true)"
}
