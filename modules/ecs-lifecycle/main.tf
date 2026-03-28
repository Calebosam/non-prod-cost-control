resource "aws_iam_policy" "ecs_lifecycle" {
  name        = "${var.name_prefix}-ecs-lifecycle"
  description = "Allows the cost governance dispatcher to manage ECS services and persist state"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ecs:ListClusters",
          "ecs:ListServices",
          "ecs:DescribeServices",
          "ecs:UpdateService",
          "ecs:ListTagsForResource"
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
        Resource = "arn:aws:ssm:*:*:parameter/cost-governance/state/ecs/*"
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "ecs_lifecycle" {
  role       = var.scheduler_role_name
  policy_arn = aws_iam_policy.ecs_lifecycle.arn
}
