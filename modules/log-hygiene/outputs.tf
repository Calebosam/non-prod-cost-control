output "policy_arn" {
  description = "ARN of the log hygiene IAM policy"
  value       = aws_iam_policy.log_hygiene.arn
}
