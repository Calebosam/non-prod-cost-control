resource "aws_iam_policy" "log_hygiene" {
  name        = "${var.name_prefix}-log-hygiene"
  description = "Allows the cost governance dispatcher to manage CloudWatch log retention"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "logs:DescribeLogGroups",
          "logs:PutRetentionPolicy",
          "logs:ListTagsForResource"
        ]
        Resource = "*"
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "log_hygiene" {
  role       = var.scheduler_role_name
  policy_arn = aws_iam_policy.log_hygiene.arn
}
