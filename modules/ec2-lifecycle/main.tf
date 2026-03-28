resource "aws_iam_policy" "ec2_lifecycle" {
  name        = "${var.name_prefix}-ec2-lifecycle"
  description = "Allows the cost governance dispatcher to manage EC2 instances"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ec2:DescribeInstances",
          "ec2:StartInstances",
          "ec2:StopInstances",
          "ec2:DescribeTags"
        ]
        Resource = "*"
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "ec2_lifecycle" {
  role       = var.scheduler_role_name
  policy_arn = aws_iam_policy.ec2_lifecycle.arn
}
