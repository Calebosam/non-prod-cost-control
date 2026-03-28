resource "aws_iam_policy" "rds_lifecycle" {
  name        = "${var.name_prefix}-rds-lifecycle"
  description = "Allows the cost governance dispatcher to manage RDS instances and Aurora clusters"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "rds:DescribeDBInstances",
          "rds:StopDBInstance",
          "rds:StartDBInstance",
          "rds:DescribeDBClusters",
          "rds:StopDBCluster",
          "rds:StartDBCluster",
          "rds:ListTagsForResource"
        ]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "ssm:PutParameter",
          "ssm:GetParameter",
          "ssm:DeleteParameter",
          "ssm:GetParametersByPath"
        ]
        Resource = "arn:aws:ssm:*:*:parameter/cost-governance/state/aurora/*"
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "rds_lifecycle" {
  role       = var.scheduler_role_name
  policy_arn = aws_iam_policy.rds_lifecycle.arn
}

resource "aws_cloudwatch_event_rule" "aurora_restop" {
  count = var.aurora_restop_enabled ? 1 : 0

  name                = "${var.name_prefix}-aurora-restop"
  schedule_expression = var.aurora_restop_schedule
  description         = "Daily check to re-stop Aurora clusters auto-restarted by AWS"

  tags = var.tags
}

resource "aws_cloudwatch_event_target" "aurora_restop" {
  count = var.aurora_restop_enabled ? 1 : 0

  rule = aws_cloudwatch_event_rule.aurora_restop[0].name
  arn  = var.dispatcher_lambda_arn
}
