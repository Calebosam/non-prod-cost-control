output "policy_arn" {
  description = "ARN of the RDS lifecycle IAM policy"
  value       = aws_iam_policy.rds_lifecycle.arn
}

output "aurora_restop_rule_arn" {
  description = "ARN of the Aurora re-stop EventBridge rule (empty string if disabled)"
  value       = try(aws_cloudwatch_event_rule.aurora_restop[0].arn, "")
}
