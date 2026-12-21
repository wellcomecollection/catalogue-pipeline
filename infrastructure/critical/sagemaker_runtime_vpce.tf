# The image embedding endpoints run in eu-west-2, in the Machine Learning
# account. The inference manager calls them through this interface endpoint,
# so that the requests use no public address.
resource "aws_security_group" "sagemaker_runtime_vpce" {
  name        = "allow_sagemaker_runtime_vpce"
  description = "Members reach the SageMaker runtime interface endpoint for eu-west-2"
  vpc_id      = local.vpc_id_new

  ingress {
    from_port = 443
    to_port   = 443
    protocol  = "tcp"
    self      = true
  }

  tags = {
    Name = "allow_sagemaker_runtime_vpce"
  }
}

resource "aws_vpc_endpoint" "sagemaker_runtime_eu_west_2" {
  vpc_id             = local.vpc_id_new
  service_name       = "com.amazonaws.eu-west-2.sagemaker.runtime"
  service_region     = "eu-west-2"
  vpc_endpoint_type  = "Interface"
  subnet_ids         = slice(local.private_subnets_new, 0, 2)
  security_group_ids = [aws_security_group.sagemaker_runtime_vpce.id]

  # runtime.sagemaker.eu-west-2.amazonaws.com resolves to the endpoint in this VPC
  private_dns_enabled = true

  tags = {
    Name = "sagemaker-runtime-eu-west-2"
  }
}
