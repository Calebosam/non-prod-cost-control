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

variable "default_retention_days" {
  type        = number
  default     = 7
  description = "Default retention period in days applied to managed log groups"
}

variable "sweep_untagged" {
  type        = bool
  default     = false
  description = "If true, also apply retention to log groups with no tags at all"
}
