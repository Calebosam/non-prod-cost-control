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

variable "karpenter_mode" {
  type        = bool
  default     = false
  description = "If true, skip ASG scaling and emit a warning instead"
}
