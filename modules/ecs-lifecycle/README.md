# ECS Lifecycle Module

Scale ECS service `desiredCount` to 0 on stop and restore the original count on start. State is persisted in SSM Parameter Store. This module attaches an IAM policy to the scheduler dispatcher role granting the permissions needed to manage ECS services and persist state.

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
| `policy_arn` | `string` | ARN of the ECS lifecycle IAM policy |

## Usage

```hcl
module "ecs_lifecycle" {
  source = "../../modules/ecs-lifecycle"

  scheduler_role_name = module.scheduler.dispatcher_role_name
  region              = var.region
  name_prefix         = var.name_prefix
  tags                = var.tags
}
```
