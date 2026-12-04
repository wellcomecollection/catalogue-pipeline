module "orders_reader_new" {
  source = "../sierra_reader"

  resource_type      = "orders"
  windows_topic_arns = var.orders_windows_topic_arns
  sierra_fields      = local.sierra_orders_fields

  reader_bucket          = aws_s3_bucket.sierra_adapter.id
  namespace              = local.namespace_hyphen
  lambda_error_alarm_arn = var.lambda_error_alarm_arn

  subnet_ids         = var.private_subnets
  security_group_ids = [var.egress_security_group_id]
}

module "orders_linker" {
  source = "./../sierra_linker"

  resource_type = "orders"

  demultiplexer_topic_arn = module.orders_reader_new.topic_arn

  container_image = local.sierra_linker_image

  namespace_id = aws_service_discovery_private_dns_namespace.namespace.id
  namespace    = local.namespace_hyphen

  interservice_security_group_id = var.interservice_security_group_id

  fargate_service_boilerplate = local.fargate_service_boilerplate
}

module "orders_merger" {
  source = "./../sierra_merger"

  resource_type     = "orders"
  updates_topic_arn = module.orders_linker.topic_arn

  container_image = local.sierra_merger_image

  vhs_table_name        = module.vhs_sierra.table_name
  vhs_bucket_name       = module.vhs_sierra.bucket_name
  vhs_read_write_policy = module.vhs_sierra.full_access_policy

  namespace_id = aws_service_discovery_private_dns_namespace.namespace.id
  namespace    = local.namespace_hyphen

  interservice_security_group_id = var.interservice_security_group_id

  fargate_service_boilerplate = local.fargate_service_boilerplate
}
