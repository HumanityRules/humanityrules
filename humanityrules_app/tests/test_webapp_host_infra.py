"""CDK synth tests for environment wildcard DNS and webapp host routing."""

from aws_cdk import App
from aws_cdk import aws_ec2 as ec2
from aws_cdk.assertions import Template
from django.test import SimpleTestCase

from humanityrules_app.services.infra_customer import deploy_app, deploy_base
from humanityrules_app.services.infra_customer.appconfig import AppConfig, ContainerConfig, ImageSource


HOSTED_ZONE = "humr.example.com"


def _render_app_stack(enable_webapp_hosts: bool) -> Template:
    cdk_app = App()
    stack = deploy_app.AppStack(
        scope=cdk_app,
        construct_id="TestAppStack",
        app_config=AppConfig(
            app_name="wolfie",
            cpu=512,
            memory=1024,
            alb_target_container="agent",
            containers=[
                ContainerConfig(
                    name="agent",
                    image_source=ImageSource.TEMPLATE,
                    template_path="hermes_agent",
                    container_port=8787,
                ),
            ],
            enable_webapp_hosts=enable_webapp_hosts,
        ),
        image_tags={"hermes_agent": "test"},
        env_slug="staging",
        resource_prefix="humr-staging-wolfie",
        subdomain="wolfie",
        shared_alb_hosted_zone=HOSTED_ZONE,
        app_secret_arn=None,
        auth_base_url=None,
    )
    return Template.from_stack(stack)


def _listener_rule_host_values(template: Template) -> list[list[str]]:
    rules = [
        resource
        for resource in template.to_json()["Resources"].values()
        if resource["Type"] == "AWS::ElasticLoadBalancingV2::ListenerRule"
    ]
    return [
        next(
            condition["HostHeaderConfig"]["Values"]
            for condition in rule["Properties"]["Conditions"]
            if condition["Field"] == "host-header"
        )
        for rule in rules
    ]


class AppStackWebappHostTests(SimpleTestCase):

    def test_webapp_hosts_widen_the_single_https_rule_without_app_dns_or_cert_attachment(self) -> None:
        template = _render_app_stack(enable_webapp_hosts=True)

        # One HTTPS host rule per agent; :80 redirects to HTTPS via listener default.
        self.assertEqual(
            _listener_rule_host_values(template=template),
            [[f"wolfie.{HOSTED_ZONE}", f"*-wolfie.{HOSTED_ZONE}"]],
        )
        template.resource_count_is("AWS::ElasticLoadBalancingV2::ListenerRule", 1)
        template.resource_count_is("AWS::Route53::RecordSet", 0)
        template.resource_count_is("AWS::ElasticLoadBalancingV2::ListenerCertificate", 0)

    def test_disabled_webapp_hosts_match_only_agent_host_without_app_dns(self) -> None:
        template = _render_app_stack(enable_webapp_hosts=False)

        self.assertEqual(_listener_rule_host_values(template=template), [[f"wolfie.{HOSTED_ZONE}"]])
        template.resource_count_is("AWS::ElasticLoadBalancingV2::ListenerRule", 1)
        template.resource_count_is("AWS::Route53::RecordSet", 0)


class ClusterStackWildcardDnsTests(SimpleTestCase):

    def test_hosted_zone_has_one_wildcard_alias_to_shared_alb(self) -> None:
        cdk_app = App()
        vpc_stack = deploy_base.VpcStack(
            scope=cdk_app,
            construct_id="TestVpcStack",
            env_slug="staging",
            vpc_cidr="10.90.0.0/16",
            existing_network=None,
        )
        cluster_stack = deploy_base.EcsClusterStack(
            scope=cdk_app,
            construct_id="TestClusterStack",
            env_slug="staging",
            vpc=vpc_stack.vpc,
            container_instance_type=ec2.InstanceType("t4g.large"),
            shared_hosted_zone_name=HOSTED_ZONE,
            shared_hosted_zone_id="Z1234567890",
            existing_certificate_arn="arn:aws:acm:us-east-1:123456789012:certificate/test",
            existing_network=None,
        )
        resources = Template.from_stack(cluster_stack).to_json()["Resources"]
        alb_logical_id = next(
            logical_id
            for logical_id, resource in resources.items()
            if resource["Type"] == "AWS::ElasticLoadBalancingV2::LoadBalancer"
        )
        records = [resource for resource in resources.values() if resource["Type"] == "AWS::Route53::RecordSet"]

        self.assertEqual(len(records), 1)
        properties = records[0]["Properties"]
        self.assertEqual(properties["Name"], f"*.{HOSTED_ZONE}.")
        self.assertEqual(properties["Type"], "A")
        self.assertEqual(
            properties["AliasTarget"]["DNSName"],
            {"Fn::Join": ["", ["dualstack.", {"Fn::GetAtt": [alb_logical_id, "DNSName"]}]]},
        )
        self.assertEqual(properties["AliasTarget"]["HostedZoneId"], {"Fn::GetAtt": [alb_logical_id, "CanonicalHostedZoneID"]})

    def test_http_listener_default_redirects_to_https_when_hosted_zone_configured(self) -> None:
        cdk_app = App()
        vpc_stack = deploy_base.VpcStack(
            scope=cdk_app,
            construct_id="TestVpcStack",
            env_slug="staging",
            vpc_cidr="10.90.0.0/16",
            existing_network=None,
        )
        cluster_stack = deploy_base.EcsClusterStack(
            scope=cdk_app,
            construct_id="TestClusterStack",
            env_slug="staging",
            vpc=vpc_stack.vpc,
            container_instance_type=ec2.InstanceType("t4g.large"),
            shared_hosted_zone_name=HOSTED_ZONE,
            shared_hosted_zone_id="Z1234567890",
            existing_certificate_arn="arn:aws:acm:us-east-1:123456789012:certificate/test",
            existing_network=None,
        )
        template = Template.from_stack(cluster_stack)

        template.has_resource_properties(
            "AWS::ElasticLoadBalancingV2::Listener",
            {
                "Port": 80,
                "DefaultActions": [
                    {
                        "Type": "redirect",
                        "RedirectConfig": {"Protocol": "HTTPS", "Port": "443", "StatusCode": "HTTP_301"},
                    }
                ],
            },
        )


EXISTING_NETWORK = deploy_base.ExistingNetwork(
    vpc_id="vpc-0123",
    vpc_cidr="10.0.0.0/16",
    availability_zones=["us-east-1a", "us-east-1b"],
    public_subnet_ids=["subnet-pub1", "subnet-pub2"],
    public_route_table_ids=["rtb-pub1", "rtb-pub2"],
    private_subnet_ids=["subnet-priv1", "subnet-priv2"],
    private_route_table_ids=["rtb-priv1", "rtb-priv2"],
    alb_arn="arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/humr-prod-alb/abc",
    alb_dns_name="humr-prod-alb-123.us-east-1.elb.amazonaws.com",
    alb_canonical_hosted_zone_id="Z35SXDOTRQ7X7K",
    alb_security_group_id="sg-alb",
    alb_http_listener_arn="arn:aws:elasticloadbalancing:us-east-1:123456789012:listener/app/humr-prod-alb/abc/http",
    alb_https_listener_arn="arn:aws:elasticloadbalancing:us-east-1:123456789012:listener/app/humr-prod-alb/abc/https",
)


class AdoptedNetworkTests(SimpleTestCase):

    def _render(self) -> tuple[Template, Template]:
        cdk_app = App()
        vpc_stack = deploy_base.VpcStack(
            scope=cdk_app,
            construct_id="TestVpcStack",
            env_slug="sandbox",
            vpc_cidr=EXISTING_NETWORK.vpc_cidr,
            existing_network=EXISTING_NETWORK,
        )
        cluster_stack = deploy_base.EcsClusterStack(
            scope=cdk_app,
            construct_id="TestClusterStack",
            env_slug="sandbox",
            vpc=vpc_stack.vpc,
            container_instance_type=ec2.InstanceType("r8g.medium"),
            shared_hosted_zone_name=HOSTED_ZONE,
            shared_hosted_zone_id="Z1234567890",
            existing_certificate_arn="arn:aws:acm:us-east-1:123456789012:certificate/test",
            existing_network=EXISTING_NETWORK,
        )
        return Template.from_stack(vpc_stack), Template.from_stack(cluster_stack)

    def test_vpc_stack_creates_no_network_and_exports_the_adopted_ids(self) -> None:
        vpc_template, _ = self._render()

        vpc_template.resource_count_is("AWS::EC2::VPC", 0)
        vpc_template.resource_count_is("AWS::EC2::NatGateway", 0)
        outputs = vpc_template.to_json()["Outputs"]
        self.assertEqual(outputs["VpcId"]["Value"], "vpc-0123")
        self.assertEqual(outputs["VpcCidr"]["Value"], "10.0.0.0/16")
        self.assertEqual(outputs["PrivateSubnet2Id"]["Value"], "subnet-priv2")
        self.assertEqual(outputs["PrivateRouteTableId"]["Value"], "rtb-priv1")
        self.assertEqual(outputs["AvailabilityZone2"]["Value"], "us-east-1b")

    def test_cluster_stack_attaches_its_cert_to_the_adopted_listener_and_creates_no_alb(self) -> None:
        _, cluster_template = self._render()

        cluster_template.resource_count_is("AWS::ElasticLoadBalancingV2::LoadBalancer", 0)
        cluster_template.resource_count_is("AWS::ElasticLoadBalancingV2::Listener", 0)
        cluster_template.has_resource_properties(
            "AWS::ElasticLoadBalancingV2::ListenerCertificate",
            {
                "ListenerArn": EXISTING_NETWORK.alb_https_listener_arn,
                "Certificates": [{"CertificateArn": "arn:aws:acm:us-east-1:123456789012:certificate/test"}],
            },
        )
        cluster_template.has_resource_properties(
            "AWS::Route53::RecordSet",
            {
                "Name": f"*.{HOSTED_ZONE}.",
                "AliasTarget": {"DNSName": f"dualstack.{EXISTING_NETWORK.alb_dns_name}", "HostedZoneId": "Z35SXDOTRQ7X7K"},
            },
        )
        outputs = cluster_template.to_json()["Outputs"]
        self.assertEqual(outputs["SharedAlbHttpsListenerArn"]["Value"], EXISTING_NETWORK.alb_https_listener_arn)
        self.assertEqual(outputs["SharedAlbHttpListenerArn"]["Value"], EXISTING_NETWORK.alb_http_listener_arn)
        self.assertEqual(outputs["SharedAlbSecurityGroupId"]["Value"], "sg-alb")
        self.assertEqual(outputs["SharedAlbCanonicalHostedZoneId"]["Value"], "Z35SXDOTRQ7X7K")
