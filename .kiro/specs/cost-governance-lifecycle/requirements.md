# Requirements Document

## Introduction

This feature delivers a modular Terraform library that automatically schedules non-production AWS infrastructure to shut down outside business hours. The framework covers EC2 instances, RDS instances and Aurora clusters, ECS services, EKS managed node groups, and CloudWatch log retention. Teams opt in by tagging resources and composing Terraform modules. All runtime state is stored in SSM Parameter Store. A pre-existing scheduler module provides the EventBridge rules, dispatcher Lambda, and manual override endpoint; this feature builds the lifecycle handler modules that the dispatcher invokes.

## Glossary

- **Scheduler**: The pre-existing Terraform module that creates EventBridge cron rules, a dispatcher Lambda, and a manual override Lambda Function URL
- **Dispatcher**: The Lambda function within the Scheduler module that receives EventBridge events and fans out to per-resource-type handlers
- **Handler**: A Python module exposing a `handle(ctx)` function that performs start/stop/retention actions for a specific AWS resource type
- **Lifecycle_Module**: A Terraform module that provisions IAM permissions and contains a handler for a specific AWS resource type (EC2, RDS, ECS, EKS, or CloudWatch Logs)
- **SSM_State_Store**: AWS Systems Manager Parameter Store, used as the sole state backend under the path `/cost-governance/state/`
- **Managed_Tag**: The AWS resource tag `cost:managed=true` that opts a resource into the framework
- **Exclude_Tag**: The AWS resource tag `cost:exclude=true` that hard-excludes a resource from all framework actions
- **Schedule_Profile**: A named schedule configuration (e.g. `office-hours`, `extended`) that maps to EventBridge cron rules
- **Aurora_Restop**: The workaround mechanism that re-stops Aurora clusters after AWS automatically restarts them at the 7-day limit
- **Override**: A manual start/stop/clear action issued via the Lambda Function URL that temporarily pauses or extends the normal schedule
- **Context_Object**: The Python dictionary (`ctx`) passed by the Dispatcher to each Handler containing action, config mode, tags, and state paths
- **Desired_Count**: The ECS service `desiredCount` or EKS node group `desiredCapacity` value saved to SSM before scaling to zero

## Requirements

### Requirement 1: EC2 Instance Lifecycle Management

**User Story:** As a platform engineer, I want EC2 instances tagged for cost governance to be automatically stopped and started on schedule, so that non-prod compute costs are reduced outside business hours.

#### Acceptance Criteria

1. WHEN the Dispatcher invokes the EC2 Handler with `action=stop`, THE EC2_Handler SHALL stop all EC2 instances that carry the Managed_Tag and are in the `running` state.
2. WHEN the Dispatcher invokes the EC2 Handler with `action=start`, THE EC2_Handler SHALL start all EC2 instances that carry the Managed_Tag and are in the `stopped` state.
3. THE EC2_Handler SHALL skip instances that carry the Exclude_Tag regardless of the requested action.
4. WHEN `config_mode` is `config` or `both`, THE EC2_Handler SHALL include instance IDs listed in `central_cfg.resources.ec2.instance_ids` in addition to tag-discovered instances.
5. THE EC2_Handler SHALL de-duplicate the combined list of tag-discovered and config-discovered instances before performing any action.
6. WHEN an instance is already in the desired state (stopped for stop, running for start), THE EC2_Handler SHALL skip that instance and include its ID in the `skipped` list.
7. IF an error occurs while stopping or starting an individual instance, THEN THE EC2_Handler SHALL catch the error, log the error, and include the instance ID and error detail in the `errors` list.
8. THE EC2_Handler SHALL return a result dictionary containing `actioned`, `skipped`, and `errors` lists.

### Requirement 2: EC2 Lifecycle IAM Permissions

**User Story:** As a platform engineer, I want the EC2 lifecycle module to attach the required IAM permissions to the existing scheduler role, so that the dispatcher Lambda can manage EC2 instances without manual IAM configuration.

#### Acceptance Criteria

1. THE EC2_Lifecycle_Module SHALL attach an IAM policy to the Scheduler dispatcher role granting `ec2:DescribeInstances`, `ec2:StartInstances`, `ec2:StopInstances`, and `ec2:DescribeTags` permissions.
2. THE EC2_Lifecycle_Module SHALL accept the `scheduler_role_name` variable from the Scheduler module output.
3. THE EC2_Lifecycle_Module SHALL tag all created IAM resources with the common tags provided via the `tags` variable.

### Requirement 3: RDS Instance Lifecycle Management

**User Story:** As a platform engineer, I want RDS instances tagged for cost governance to be automatically stopped and started on schedule, so that non-prod database costs are reduced outside business hours.

#### Acceptance Criteria

1. WHEN the Dispatcher invokes the RDS Handler with `action=stop`, THE RDS_Handler SHALL stop all RDS instances that carry the Managed_Tag and have a status of `available`.
2. WHEN the Dispatcher invokes the RDS Handler with `action=start`, THE RDS_Handler SHALL start all RDS instances that carry the Managed_Tag and have a status of `stopped`.
3. THE RDS_Handler SHALL skip RDS instances that carry the Exclude_Tag regardless of the requested action.
4. WHEN an RDS instance is already in the desired state, THE RDS_Handler SHALL skip that instance and include its identifier in the `skipped` list.
5. IF an error occurs while stopping or starting an individual RDS instance, THEN THE RDS_Handler SHALL catch the error, log the error, and include the instance identifier and error detail in the `errors` list.
6. THE RDS_Handler SHALL return a result dictionary with separate `instances` and `clusters` keys, each containing `actioned`, `skipped`, and `errors` lists.

### Requirement 4: Aurora Cluster Lifecycle Management

**User Story:** As a platform engineer, I want Aurora clusters tagged for cost governance to be stopped and started at the cluster level, so that all cluster instances are managed together and non-prod Aurora costs are reduced.

#### Acceptance Criteria

1. WHEN the Dispatcher invokes the RDS Handler with `action=stop`, THE RDS_Handler SHALL stop Aurora clusters that carry the Managed_Tag by issuing a cluster-level stop (not individual instance stops).
2. WHEN the Dispatcher invokes the RDS Handler with `action=start`, THE RDS_Handler SHALL start Aurora clusters that carry the Managed_Tag by issuing a cluster-level start.
3. THE RDS_Handler SHALL skip Aurora clusters that carry the Exclude_Tag regardless of the requested action.
4. WHEN an Aurora cluster is stopped, THE RDS_Handler SHALL write the cluster ARN and stopped timestamp to SSM_State_Store at the path `/cost-governance/state/aurora/{cluster_id}`.
5. WHEN an Aurora cluster is started, THE RDS_Handler SHALL delete the corresponding SSM_State_Store entry for that cluster.

### Requirement 5: Aurora 7-Day Auto-Restart Workaround

**User Story:** As a platform engineer, I want Aurora clusters that AWS automatically restarts after 7 days to be re-stopped automatically, so that non-prod Aurora clusters remain stopped during scheduled off-hours without manual intervention.

#### Acceptance Criteria

1. WHERE `aurora_restop_enabled` is true, THE RDS_Lifecycle_Module SHALL create a daily EventBridge rule using the `aurora_restop_schedule` cron expression.
2. WHEN the daily Aurora re-stop check fires, THE RDS_Handler SHALL query SSM_State_Store for Aurora clusters that were intentionally stopped.
3. WHEN an intentionally-stopped Aurora cluster is found in a `running` state (AWS restarted the cluster), THE RDS_Handler SHALL stop the cluster again.
4. WHEN an Aurora cluster has been stopped for more than 6 days, THE RDS_Handler SHALL log a warning indicating the cluster is approaching the 7-day auto-restart limit.
5. WHERE `aurora_restop_enabled` is false, THE RDS_Lifecycle_Module SHALL not create the daily EventBridge rule.

### Requirement 6: RDS Lifecycle IAM Permissions

**User Story:** As a platform engineer, I want the RDS lifecycle module to attach the required IAM permissions to the existing scheduler role, so that the dispatcher Lambda can manage RDS instances and Aurora clusters.

#### Acceptance Criteria

1. THE RDS_Lifecycle_Module SHALL attach an IAM policy to the Scheduler dispatcher role granting permissions for `rds:DescribeDBInstances`, `rds:StopDBInstance`, `rds:StartDBInstance`, `rds:DescribeDBClusters`, `rds:StopDBCluster`, `rds:StartDBCluster`, and `rds:ListTagsForResource`.
2. THE RDS_Lifecycle_Module SHALL attach an IAM policy granting `ssm:PutParameter`, `ssm:GetParameter`, and `ssm:DeleteParameter` for the Aurora state path in SSM_State_Store.
3. THE RDS_Lifecycle_Module SHALL tag all created IAM resources with the common tags provided via the `tags` variable.

### Requirement 7: ECS Service Lifecycle Management

**User Story:** As a platform engineer, I want ECS services tagged for cost governance to be scaled to zero on stop and restored to their original desired count on start, so that non-prod ECS compute costs are eliminated outside business hours.

#### Acceptance Criteria

1. WHEN the Dispatcher invokes the ECS Handler with `action=stop`, THE ECS_Handler SHALL save the current `desiredCount` of each managed ECS service to SSM_State_Store at `/cost-governance/state/ecs/{cluster_name}/{service_name}` and then set `desiredCount` to 0.
2. WHEN the Dispatcher invokes the ECS Handler with `action=start`, THE ECS_Handler SHALL read the saved `desiredCount` from SSM_State_Store and restore the ECS service to that count.
3. WHEN the ECS Handler starts a service and the SSM_State_Store key is missing, THE ECS_Handler SHALL default the `desiredCount` to 1 and log a warning.
4. WHEN the ECS Handler successfully restores a service desired count on start, THE ECS_Handler SHALL delete the corresponding SSM_State_Store key.
5. THE ECS_Handler SHALL discover managed services by listing all clusters, listing services per cluster, and filtering by the Managed_Tag.
6. THE ECS_Handler SHALL skip services that carry the Exclude_Tag regardless of the requested action.
7. IF an error occurs while scaling an individual ECS service, THEN THE ECS_Handler SHALL catch the error, log the error, and include the service detail and error in the `errors` list.
8. THE ECS_Handler SHALL return a result dictionary containing `actioned` (with cluster, service, previous_count, and new_count per entry), `skipped`, and `errors` lists.

### Requirement 8: ECS Lifecycle IAM Permissions

**User Story:** As a platform engineer, I want the ECS lifecycle module to attach the required IAM permissions to the existing scheduler role, so that the dispatcher Lambda can manage ECS services and persist state.

#### Acceptance Criteria

1. THE ECS_Lifecycle_Module SHALL attach an IAM policy to the Scheduler dispatcher role granting permissions for `ecs:ListClusters`, `ecs:ListServices`, `ecs:DescribeServices`, `ecs:UpdateService`, and `ecs:ListTagsForResource`.
2. THE ECS_Lifecycle_Module SHALL attach an IAM policy granting `ssm:PutParameter`, `ssm:GetParameter`, and `ssm:DeleteParameter` for the ECS state path in SSM_State_Store.
3. THE ECS_Lifecycle_Module SHALL tag all created IAM resources with the common tags provided via the `tags` variable.

### Requirement 9: EKS Node Group Lifecycle Management

**User Story:** As a platform engineer, I want EKS managed node groups tagged for cost governance to be scaled to zero on stop and restored on start, so that non-prod EKS compute costs are eliminated outside business hours.

#### Acceptance Criteria

1. WHEN the Dispatcher invokes the EKS Handler with `action=stop`, THE EKS_Handler SHALL save the current `minSize` and `desiredCapacity` of each managed node group to SSM_State_Store at `/cost-governance/state/eks/{cluster_name}/{nodegroup_name}` as a JSON object, and then set both `minSize` and `desiredSize` to 0.
2. WHEN the Dispatcher invokes the EKS Handler with `action=start`, THE EKS_Handler SHALL read the saved `minSize` and `desiredCapacity` from SSM_State_Store and restore the node group scaling configuration.
3. THE EKS_Handler SHALL discover managed node groups by listing all clusters, listing node groups per cluster, and filtering by the Managed_Tag.
4. THE EKS_Handler SHALL skip node groups that carry the Exclude_Tag and log that the node group was skipped.
5. WHERE `karpenter_mode` is true, THE EKS_Handler SHALL skip all ASG scaling operations and return a warning in the result.
6. IF an error occurs while scaling an individual node group, THEN THE EKS_Handler SHALL catch the error, log the error, and include the node group detail and error in the `errors` list.
7. THE EKS_Handler SHALL return a result dictionary containing `actioned` (with cluster, nodegroup, previous_desired, and new_desired per entry), `skipped`, and `errors` lists.

### Requirement 10: EKS Lifecycle IAM Permissions

**User Story:** As a platform engineer, I want the EKS lifecycle module to attach the required IAM permissions to the existing scheduler role, so that the dispatcher Lambda can manage EKS node groups and persist state.

#### Acceptance Criteria

1. THE EKS_Lifecycle_Module SHALL attach an IAM policy to the Scheduler dispatcher role granting permissions for `eks:ListClusters`, `eks:ListNodegroups`, `eks:DescribeNodegroup`, and `autoscaling:UpdateAutoScalingGroup`, `autoscaling:DescribeAutoScalingGroups`.
2. THE EKS_Lifecycle_Module SHALL attach an IAM policy granting `ssm:PutParameter`, `ssm:GetParameter`, and `ssm:DeleteParameter` for the EKS state path in SSM_State_Store.
3. THE EKS_Lifecycle_Module SHALL tag all created IAM resources with the common tags provided via the `tags` variable.

### Requirement 11: CloudWatch Log Retention Management

**User Story:** As a platform engineer, I want CloudWatch log groups in non-prod accounts to have retention policies automatically applied, so that log storage costs are controlled and old logs are cleaned up.

#### Acceptance Criteria

1. THE Log_Hygiene_Handler SHALL apply the `default_retention_days` retention policy to all log groups that carry the Managed_Tag.
2. WHEN a managed log group has a `cost:log-retention-days` tag, THE Log_Hygiene_Handler SHALL use that tag value as the retention period instead of `default_retention_days`.
3. WHERE `sweep_untagged` is true, THE Log_Hygiene_Handler SHALL apply the `default_retention_days` retention policy to log groups that have no tags at all.
4. WHERE `sweep_untagged` is false, THE Log_Hygiene_Handler SHALL skip log groups that have no tags.
5. THE Log_Hygiene_Handler SHALL skip log groups that carry the Exclude_Tag.
6. THE Log_Hygiene_Handler SHALL paginate through all log groups when calling `describe_log_groups`.
7. THE Log_Hygiene_Handler SHALL return a count of log groups updated.

### Requirement 12: Log Hygiene IAM Permissions

**User Story:** As a platform engineer, I want the log hygiene module to attach the required IAM permissions to the existing scheduler role, so that the dispatcher Lambda can manage CloudWatch log retention policies.

#### Acceptance Criteria

1. THE Log_Hygiene_Module SHALL attach an IAM policy to the Scheduler dispatcher role granting permissions for `logs:DescribeLogGroups`, `logs:PutRetentionPolicy`, and `logs:ListTagsForResource`.
2. THE Log_Hygiene_Module SHALL tag all created IAM resources with the common tags provided via the `tags` variable.

### Requirement 13: Handler Contract and Error Resilience

**User Story:** As a platform engineer, I want all lifecycle handlers to follow a consistent contract and handle errors gracefully, so that a failure in one resource does not prevent other resources from being managed.

#### Acceptance Criteria

1. THE Dispatcher SHALL invoke each Handler by calling its `handle(ctx)` function with a Context_Object containing `action`, `config_mode`, `central_cfg`, `managed_tag`, `exclude_tag`, and `state_ssm_path` keys.
2. THE Handler SHALL return a structured result dictionary and SHALL NOT raise unhandled exceptions to the Dispatcher.
3. WHEN an error occurs for an individual resource, THE Handler SHALL catch the error, log the error using the Python `logging` module, and continue processing remaining resources.
4. THE Handler SHALL use the Python `logging` module for all log output and SHALL NOT use `print` statements.

### Requirement 14: SSM Parameter Store State Management

**User Story:** As a platform engineer, I want all resource state to be stored in SSM Parameter Store under a consistent path hierarchy, so that state is centralized, auditable, and does not require additional infrastructure like DynamoDB.

#### Acceptance Criteria

1. THE ECS_Handler SHALL write state to SSM_State_Store at the path `/cost-governance/state/ecs/{cluster_name}/{service_name}`.
2. THE EKS_Handler SHALL write state to SSM_State_Store at the path `/cost-governance/state/eks/{cluster_name}/{nodegroup_name}` as a JSON string.
3. THE RDS_Handler SHALL write Aurora cluster state to SSM_State_Store at the path `/cost-governance/state/aurora/{cluster_id}`.
4. WHEN writing to SSM_State_Store, THE Handler SHALL set `Overwrite=True` on all `put_parameter` calls.
5. WHEN a resource is successfully restored on start, THE Handler SHALL delete the corresponding SSM_State_Store parameter.

### Requirement 15: Lambda Packaging

**User Story:** As a platform engineer, I want all handler Python code to be bundled into the dispatcher Lambda deployment package, so that a single Lambda function can invoke any resource handler without deploying separate functions.

#### Acceptance Criteria

1. THE build process SHALL place handler modules into the dispatcher source directory at `modules/scheduler/functions/dispatcher/handlers/` as `ec2.py`, `rds.py`, `ecs.py`, `eks.py`, and `logs.py`.
2. THE Dispatcher SHALL import and invoke handlers from the `handlers` package based on the resource types specified in the event.
3. THE Lambda deployment package SHALL include `pyyaml` and `boto3` as dependencies.

### Requirement 16: Terraform Module Interface Standards

**User Story:** As a platform engineer, I want each lifecycle module to follow consistent Terraform conventions, so that modules are composable, well-documented, and easy to integrate.

#### Acceptance Criteria

1. THE Lifecycle_Module SHALL expose `variables.tf`, `main.tf`, and `outputs.tf` files.
2. THE Lifecycle_Module SHALL accept `scheduler_role_name`, `region`, `name_prefix`, and `tags` as input variables.
3. THE Lifecycle_Module SHALL apply the `tags` variable to all created Terraform resources.
4. THE Lifecycle_Module SHALL use `count` or `for_each` for toggleable features instead of inline conditionals in resource blocks.
5. THE Lifecycle_Module SHALL include a `README.md` with a description, inputs table, outputs table, and a usage example.

### Requirement 17: Tag-Based Resource Discovery

**User Story:** As a platform engineer, I want resources to be discovered via AWS resource tags, so that teams can opt in or out of cost governance by simply tagging their resources.

#### Acceptance Criteria

1. THE Handler SHALL discover resources by querying for the Managed_Tag (`cost:managed=true`).
2. THE Handler SHALL exclude resources that carry the Exclude_Tag (`cost:exclude=true`) from all actions.
3. WHEN `config_mode` is `config` or `both`, THE Handler SHALL also include resources listed in the central configuration in addition to tag-discovered resources.
4. THE Handler SHALL de-duplicate resources discovered via tags and central configuration before performing actions.

### Requirement 18: Example Compositions

**User Story:** As a platform engineer, I want ready-to-use example Terraform compositions, so that teams can quickly adopt the framework with minimal configuration effort.

#### Acceptance Criteria

1. THE full-stack example SHALL compose the Scheduler, EC2_Lifecycle, RDS_Lifecycle, ECS_Lifecycle, EKS_Lifecycle, and Log_Hygiene modules together with two schedule profiles (`office-hours` and `extended`).
2. THE full-stack example SHALL include `variables.tf`, `outputs.tf` (exposing `override_function_url`), and a `terraform.tfvars.example` file.
3. THE compute-only example SHALL compose the Scheduler, EC2_Lifecycle, and ECS_Lifecycle modules.
4. THE database-only example SHALL compose the Scheduler and RDS_Lifecycle modules.
