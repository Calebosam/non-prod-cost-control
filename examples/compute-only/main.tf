module "scheduler" {
  source = "../../modules/scheduler"

  name_prefix = var.name_prefix
  region      = var.region
  tags        = var.tags

  schedule_profiles = {
    "office-hours" = {
      start_cron = "cron(0 8 ? * MON-FRI *)"
      stop_cron  = "cron(0 18 ? * MON-FRI *)"
    }
  }
}

module "ec2_lifecycle" {
  source              = "../../modules/ec2-lifecycle"
  scheduler_role_name = module.scheduler.dispatcher_role_name
  region              = var.region
  name_prefix         = var.name_prefix
  tags                = var.tags
}

module "ecs_lifecycle" {
  source              = "../../modules/ecs-lifecycle"
  scheduler_role_name = module.scheduler.dispatcher_role_name
  region              = var.region
  name_prefix         = var.name_prefix
  tags                = var.tags
}
