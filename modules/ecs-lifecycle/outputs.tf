output "policy_arn" {
  description = "ARN of the ECS lifecycle IAM policy"
  value       = aws_iam_policy.ecs_lifecycle.arn
}
