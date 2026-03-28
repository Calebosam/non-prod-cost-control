# EC2 Lifecycle Module

Stop and start EC2 instances based on schedule tags or central configuration. This module attaches an IAM policy to the scheduler dispatcher role granting the permissions needed to manage EC2 instance lifecycle.

## Inputs

| Name | Type | Required | Default | Description |
|------|------|----------|---------|-------------|
| `scheduler_role_name` | `string` | yes | — | IAM role name of the scheduler dispatcher Lambda |
| `region` | `string` | yes | — | AWS region |
| `name_prefix` | `string` | yes | — | Prefix for resource naming |
| `tags` | `map(string)` | no | `{}` | Common tags applied to all resources |

## Outputs

| Name | Type | Description |
|------|------|-------------|
| `policy_arn` | `string` | ARN of the EC2 lifecycle IAM policy |

## Usage

```hcl
module "ec2_lifecycle" {
  source = "../../modules/ec2-lifecycle"

  scheduler_role_name = module.scheduler.dispatcher_role_name
  region              = var.region
  name_prefix         = var.name_prefix
  tags                = var.tags
}
```
