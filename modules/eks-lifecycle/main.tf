resource "aws_iam_policy" "eks_lifecycle" {
  name        = "${var.name_prefix}-eks-lifecycle"
  description = "Allows the cost governance dispatcher to manage EKS node groups and persist state"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "eks:ListClusters",
          "eks:ListNodegroups",
          "eks:DescribeNodegroup",
          "autoscaling:UpdateAutoScalingGroup",
          "autoscaling:DescribeAutoScalingGroups"
        ]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "ssm:PutParameter",
          "ssm:GetParameter",
          "ssm:DeleteParameter"
        ]
        Resource = "arn:aws:ssm:*:*:parameter/cost-governance/state/eks/*"
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "eks_lifecycle" {
  role       = var.scheduler_role_name
  policy_arn = aws_iam_policy.eks_lifecycle.arn
}
