output "policy_arn" {
  description = "ARN of the EC2 lifecycle IAM policy"
  value       = aws_iam_policy.ec2_lifecycle.arn
}
