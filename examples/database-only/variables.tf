variable "region" {
  type        = string
  default     = "us-east-1"
  description = "AWS region"
}

variable "name_prefix" {
  type        = string
  default     = "cost-gov"
  description = "Prefix for resource naming"
}

variable "tags" {
  type        = map(string)
  default     = {}
  description = "Common tags"
}
