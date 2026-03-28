output "policy_arn" {
  description = "ARN of the EKS lifecycle IAM policy"
  value       = aws_iam_policy.eks_lifecycle.arn
}
