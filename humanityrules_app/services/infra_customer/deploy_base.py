"""
Deploy shared HumanityRules infrastructure (VPC, ECS cluster, shared ALB, EFS) using AWS CDK.
"""

from dataclasses import dataclass
import logging

import boto3
from aws_cdk import App, Aws, CfnOutput, Fn, RemovalPolicy, Stack
from aws_cdk import aws_autoscaling as autoscaling
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_efs as efs
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_route53 as route53
from aws_cdk import aws_route53_targets as targets
from constructs import Construct

from . import acm_utils
from . import bedrock_logging_utils
from . import cdk_utils
from . import cloudformation_utils
from . import node_packing
from . import route53_utils
from . import vpc_utils


logger = logging.getLogger(__name__)


def ec2_capacity_provider_name(env_slug: str) -> str:
    """Deterministic ECS EC2 capacity provider name for an environment."""
    return f"humr-{env_slug}-ec2-capacity"


@dataclass(frozen=True)
class ExistingNetwork:
    """A VPC and internet-facing HTTPS ALB an environment adopts instead of creating its own.

    The shared sandbox runs inside the control plane's VPC, behind the control plane's ALB.
    Its base stacks still publish every `humr-{env}-*` export, pointing at these resources,
    so app, EFS and builder stacks consume them exactly as they would an owned VPC and ALB.
    Each list holds one entry per AZ, in AZ order.
    """

    vpc_id: str
    vpc_cidr: str
    availability_zones: list[str]
    public_subnet_ids: list[str]
    public_route_table_ids: list[str]
    private_subnet_ids: list[str]
    private_route_table_ids: list[str]
    alb_arn: str
    alb_dns_name: str
    alb_canonical_hosted_zone_id: str
    alb_security_group_id: str
    alb_http_listener_arn: str
    alb_https_listener_arn: str


# =============================================================================
# ENVIRONMENT INFRASTRUCTURE IMPORT
# =============================================================================


@dataclass
class EnvironmentInfrastructure:
    """Imported infrastructure from an environment's base stacks."""

    vpc: ec2.IVpc
    default_security_group: ec2.ISecurityGroup
    cluster: ecs.ICluster
    ec2_capacity_provider_name: str
    task_execution_role: iam.IRole
    log_group: logs.ILogGroup
    # Shared ALB resources
    shared_alb_http_listener_arn: str
    shared_alb_https_listener_arn: str | None
    shared_alb_security_group: ec2.ISecurityGroup
    shared_alb_hosted_zone: str | None
    # Builder resources (builder_instance_id is looked up at runtime via ec2_builder_utils)
    builder_security_group: ec2.ISecurityGroup | None
    # Shared EFS for persistent app workspaces (e.g., AI agent memory)
    efs_file_system_id: str
    efs_security_group: ec2.ISecurityGroup


def import_environment_infrastructure(scope: Construct, env_slug: str, shared_alb_hosted_zone: str | None) -> EnvironmentInfrastructure:
    """
    Import VPC, security group, cluster, shared ALB, and other base infrastructure from an environment.

    Must be called from within a Stack context since it creates CDK constructs.

    Args:
        scope: The CDK construct scope (typically 'self' from within a Stack).
        env_slug: Environment slug (e.g., "default", "prod").
        shared_alb_hosted_zone: The hosted zone for the shared ALB (used to determine if HTTPS is available).

    Returns:
        EnvironmentInfrastructure with all imported resources.
    """
    prefix = f"humr-{env_slug}"

    # Import VPC with full subnet configuration
    public_rt = Fn.import_value(f"{prefix}-public-rt")
    private_rt = Fn.import_value(f"{prefix}-private-rt")
    vpc = ec2.Vpc.from_vpc_attributes(
        scope, "ImportedVpc",
        vpc_id=Fn.import_value(f"{prefix}-vpc-id"),
        availability_zones=[Fn.import_value(f"{prefix}-az-1"), Fn.import_value(f"{prefix}-az-2")],
        public_subnet_ids=[Fn.import_value(f"{prefix}-public-subnet-1"), Fn.import_value(f"{prefix}-public-subnet-2")],
        public_subnet_route_table_ids=[public_rt, public_rt],
        private_subnet_ids=[Fn.import_value(f"{prefix}-private-subnet-1"), Fn.import_value(f"{prefix}-private-subnet-2")],
        private_subnet_route_table_ids=[private_rt, private_rt],
    )

    default_security_group = ec2.SecurityGroup.from_security_group_id(
        scope, "ImportedDefaultSg",
        Fn.import_value(f"{prefix}-default-sg-id"),
    )

    # Use literal string for cluster_name so .cluster_name returns actual value, not a CDK token.
    # VPC/subnet IDs must use Fn.import_value (AWS-generated), but cluster name is deterministic.
    cluster = ecs.Cluster.from_cluster_attributes(
        scope, "ImportedCluster",
        cluster_name=f"{prefix}-cluster",
        vpc=vpc,
        has_ec2_capacity=True,
        security_groups=[],
    )

    task_execution_role = iam.Role.from_role_arn(
        scope, "ImportedTaskExecutionRole",
        Fn.import_value(f"{prefix}-task-execution-role-arn"),
        mutable=False,
    )

    log_group = logs.LogGroup.from_log_group_name(
        scope, "ImportedLogGroup",
        Fn.import_value(f"{prefix}-ecs-log-group"),
    )

    # Import shared ALB resources (always present)
    shared_alb_http_listener_arn = Fn.import_value(f"{prefix}-shared-alb-http-listener-arn")
    shared_alb_security_group = ec2.SecurityGroup.from_security_group_id(
        scope, "ImportedSharedAlbSg",
        Fn.import_value(f"{prefix}-shared-alb-sg-id"),
    )

    # HTTPS listener is only present if hosted zone was configured
    shared_alb_https_listener_arn = None
    if shared_alb_hosted_zone:
        shared_alb_https_listener_arn = Fn.import_value(f"{prefix}-shared-alb-https-listener-arn")

    # Import builder security group
    builder_security_group = ec2.SecurityGroup.from_security_group_id(
        scope, "ImportedBuilderSg",
        Fn.import_value(f"{prefix}-builder-sg-id"),
    )

    # Import shared EFS resources
    efs_file_system_id = Fn.import_value(f"{prefix}-efs-id")
    efs_security_group = ec2.SecurityGroup.from_security_group_id(
        scope, "ImportedEfsSg",
        Fn.import_value(f"{prefix}-efs-sg-id"),
    )

    return EnvironmentInfrastructure(
        vpc=vpc,
        default_security_group=default_security_group,
        cluster=cluster,
        ec2_capacity_provider_name=ec2_capacity_provider_name(env_slug=env_slug),
        task_execution_role=task_execution_role,
        log_group=log_group,
        shared_alb_http_listener_arn=shared_alb_http_listener_arn,
        shared_alb_https_listener_arn=shared_alb_https_listener_arn,
        shared_alb_security_group=shared_alb_security_group,
        shared_alb_hosted_zone=shared_alb_hosted_zone,
        builder_security_group=builder_security_group,
        efs_file_system_id=efs_file_system_id,
        efs_security_group=efs_security_group,
    )


# =============================================================================
# CDK STACKS
# =============================================================================


class VpcStack(Stack):
    """
    HumanityRules VPC Stack - Public subnets for NAT Gateway, private subnets for Fargate tasks.

    With an ExistingNetwork it creates no VPC: it re-publishes the adopted VPC's IDs under
    this environment's export names, plus the environment's own default security group.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        env_slug: str,
        vpc_cidr: str,
        existing_network: ExistingNetwork | None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        if existing_network:
            self.vpc = ec2.Vpc.from_vpc_attributes(
                self, "Vpc",
                vpc_id=existing_network.vpc_id,
                vpc_cidr_block=existing_network.vpc_cidr,
                availability_zones=existing_network.availability_zones,
                public_subnet_ids=existing_network.public_subnet_ids,
                public_subnet_route_table_ids=existing_network.public_route_table_ids,
                private_subnet_ids=existing_network.private_subnet_ids,
                private_subnet_route_table_ids=existing_network.private_route_table_ids,
            )
        else:
            # We specify explicit AZs to avoid CDK using dummy values during cross-account synthesis
            self.vpc = ec2.Vpc(
                self,
                "Vpc",
                vpc_name=f"humr-{env_slug}-vpc",
                ip_addresses=ec2.IpAddresses.cidr(vpc_cidr),
                max_azs=2,
                nat_gateways=1,
                subnet_configuration=[
                    ec2.SubnetConfiguration(name="Public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24),
                    ec2.SubnetConfiguration(name="Private", subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS, cidr_mask=24),
                ],
            )

        self.default_security_group = ec2.SecurityGroup(
            self, "DefaultSecurityGroup",
            vpc=self.vpc,
            security_group_name=f"humr-{env_slug}-default-sg",
            description="Default security group - allows VPC inbound and all outbound",
            allow_all_outbound=True,
        )
        self.default_security_group.add_ingress_rule(
            peer=ec2.Peer.ipv4(vpc_cidr), connection=ec2.Port.all_traffic(), description="Allow all traffic from within VPC",
        )

        # Export names include env_slug for environment isolation
        prefix = f"humr-{env_slug}"
        CfnOutput(self, "VpcId", value=self.vpc.vpc_id, export_name=f"{prefix}-vpc-id")
        CfnOutput(self, "VpcCidr", value=vpc_cidr, export_name=f"{prefix}-vpc-cidr")
        CfnOutput(self, "PublicSubnet1Id", value=self.vpc.public_subnets[0].subnet_id, export_name=f"{prefix}-public-subnet-1")
        CfnOutput(self, "PublicSubnet2Id", value=self.vpc.public_subnets[1].subnet_id, export_name=f"{prefix}-public-subnet-2")
        CfnOutput(self, "PrivateSubnet1Id", value=self.vpc.private_subnets[0].subnet_id, export_name=f"{prefix}-private-subnet-1")
        CfnOutput(self, "PrivateSubnet2Id", value=self.vpc.private_subnets[1].subnet_id, export_name=f"{prefix}-private-subnet-2")
        CfnOutput(self, "DefaultSecurityGroupId", value=self.default_security_group.security_group_id, export_name=f"{prefix}-default-sg-id")
        # Route tables: importers reuse the first subnet's table for both subnets of a tier
        CfnOutput(self, "PublicRouteTableId", value=self.vpc.public_subnets[0].route_table.route_table_id, export_name=f"{prefix}-public-rt")
        CfnOutput(self, "PrivateRouteTableId", value=self.vpc.private_subnets[0].route_table.route_table_id, export_name=f"{prefix}-private-rt")
        # Availability zones (needed for cross-stack VPC references)
        CfnOutput(self, "AvailabilityZone1", value=self.vpc.availability_zones[0], export_name=f"{prefix}-az-1")
        CfnOutput(self, "AvailabilityZone2", value=self.vpc.availability_zones[1], export_name=f"{prefix}-az-2")


class EcsClusterStack(Stack):
    """
    HumanityRules ECS Cluster Stack - Fargate cluster, IAM roles, and shared ALB for app deployments.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        env_slug: str,
        vpc: ec2.IVpc,
        container_instance_type: ec2.InstanceType,
        shared_hosted_zone_name: str | None,
        shared_hosted_zone_id: str | None,
        existing_certificate_arn: str | None,
        existing_network: ExistingNetwork | None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = f"humr-{env_slug}"

        ecs_cluster_name = f"{prefix}-cluster"

        # ECS Cluster
        self.cluster = ecs.Cluster(
            self, "EcsCluster",
            cluster_name=ecs_cluster_name,
            vpc=vpc,
            container_insights_v2=ecs.ContainerInsights.DISABLED,
        )

        self.container_instance_role = iam.Role(
            self, "ContainerInstanceRole",
            role_name=f"{prefix}-ecs-container-instance-role",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AmazonEC2ContainerServiceforEC2Role"),
                iam.ManagedPolicy.from_aws_managed_policy_name("AmazonSSMManagedInstanceCore"),
            ],
        )
        self.container_instance_security_group = ec2.SecurityGroup(
            self, "ContainerInstanceSecurityGroup",
            vpc=vpc,
            security_group_name=f"{prefix}-ecs-container-instance-sg",
            description="Security group for ECS EC2 container instances - no inbound (SSM only)",
            allow_all_outbound=True,
        )
        container_instance_user_data = ec2.UserData.for_linux()
        container_instance_user_data.add_commands(
            "set -euxo pipefail",
            "KERNEL_MARKER=/var/lib/humr/kernel6.18-installed",
            "mkdir -p /etc/ecs \"$(dirname \"$KERNEL_MARKER\")\"",
            f"grep -qxF 'ECS_CLUSTER={ecs_cluster_name}' /etc/ecs/ecs.config 2>/dev/null || "
            f"echo 'ECS_CLUSTER={ecs_cluster_name}' >> /etc/ecs/ecs.config",
            "if ! uname -r | grep -q '^6\\.18'; then",
            "  dnf install -y kernel6.18",
            "  kernel_path=$(find /boot -maxdepth 1 -name 'vmlinuz-6.18*' -print | sort -V | tail -n1)",
            "  test -n \"$kernel_path\"",
            "  grubby --set-default \"$kernel_path\"",
            "  touch \"$KERNEL_MARKER\"",
            "  reboot",
            "  exit 0",
            "fi",
            "touch \"$KERNEL_MARKER\"",
        )
        self.container_instance_launch_template = ec2.LaunchTemplate(
            self, "ContainerInstanceLaunchTemplate",
            launch_template_name=f"{prefix}-ecs-container-instances",
            # Type comes from the environment's node profile (see
            # services/infra_customer/node_packing.py for the packing model).
            # On the burstable t-family default, HA nodes idle at ~3% CPU, far
            # under the 30% baseline, so credits never deplete; unlimited mode
            # (the default) means worst case is surplus billing, not throttling.
            instance_type=container_instance_type,
            machine_image=ecs.EcsOptimizedImage.amazon_linux2023(hardware_type=ecs.AmiHardwareType.ARM),
            role=self.container_instance_role,
            security_group=self.container_instance_security_group,
            user_data=container_instance_user_data,
            block_devices=[
                ec2.BlockDevice(
                    device_name="/dev/xvda",
                    volume=ec2.BlockDeviceVolume.ebs(
                        # Holds images plus every HA's live persistent root (one has reached 17 GiB;
                        # demo + wolfie together use ~25 GiB)
                        volume_size=50,
                        volume_type=ec2.EbsDeviceVolumeType.GP3,
                        delete_on_termination=True,
                    ),
                ),
            ],
        )
        self.container_instance_asg = autoscaling.AutoScalingGroup(
            self, "ContainerInstanceAsg",
            auto_scaling_group_name=f"{prefix}-ecs-container-instances",
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            launch_template=self.container_instance_launch_template,
            min_capacity=0,
            max_capacity=10,
            new_instances_protected_from_scale_in=False,
        )
        self.ec2_capacity_provider = ecs.AsgCapacityProvider(
            self, "Ec2CapacityProvider",
            capacity_provider_name=ec2_capacity_provider_name(env_slug=env_slug),
            auto_scaling_group=self.container_instance_asg,
            enable_managed_scaling=True,
            enable_managed_draining=True,
            enable_managed_termination_protection=False,
        )
        self.cluster.add_asg_capacity_provider(self.ec2_capacity_provider)

        # Task Execution Role
        self.task_execution_role = iam.Role(
            self, "TaskExecutionRole",
            role_name=f"{prefix}-task-execution-role",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
            managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AmazonECSTaskExecutionRolePolicy")],
        )
        # Allow ECS to inject secrets as env vars (e.g., per-app secrets, the app bearer token)
        self.task_execution_role.add_to_policy(iam.PolicyStatement(
            actions=["secretsmanager:GetSecretValue"],
            resources=[f"arn:aws:secretsmanager:{Aws.REGION}:{Aws.ACCOUNT_ID}:secret:humr/*"],
        ))

        # Log Group
        self.log_group = logs.LogGroup(
            self, "EcsLogGroup",
            log_group_name=f"/humr/{env_slug}/ecs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Note: Bedrock invocation logging is configured outside CDK. It is an account+Region
        # singleton, so its log group and IAM role are shared across environments and created
        # idempotently via boto3 on deploy. See bedrock_logging_utils.

        https_enabled = bool(shared_hosted_zone_name and shared_hosted_zone_id)
        if existing_network:
            if not https_enabled:
                raise ValueError("Adopting an existing ALB requires a shared hosted zone: only its HTTPS listener can serve agents")
            self._adopt_shared_alb(existing_network=existing_network)
        else:
            self._create_shared_alb(env_slug=env_slug, https_enabled=https_enabled)

        # HTTPS setup - only if hosted zone is provided
        self.wildcard_certificate = None
        if https_enabled:
            # Import the hosted zone
            hosted_zone = route53.HostedZone.from_hosted_zone_attributes(
                self, "HostedZone",
                hosted_zone_id=shared_hosted_zone_id,
                zone_name=shared_hosted_zone_name,
            )

            # Use existing certificate if available, otherwise create new
            if existing_certificate_arn:
                self.wildcard_certificate = acm.Certificate.from_certificate_arn(
                    self, "WildcardCertificate",
                    certificate_arn=existing_certificate_arn,
                )
            else:
                self.wildcard_certificate = acm.Certificate(
                    self, "WildcardCertificate",
                    domain_name=f"*.{shared_hosted_zone_name}",
                    validation=acm.CertificateValidation.from_dns(hosted_zone),
                )

            if existing_network:
                # The adopted listener already serves its owner's certificate; SNI picks ours for agent hosts
                elbv2.ApplicationListenerCertificate(
                    self, "WildcardListenerCertificate",
                    listener=self.https_listener,
                    certificates=[elbv2.ListenerCertificate.from_arn(self.wildcard_certificate.certificate_arn)],
                )
            else:
                self.alb_security_group.add_ingress_rule(
                    peer=ec2.Peer.any_ipv4(),
                    connection=ec2.Port.tcp(443),
                    description="Allow HTTPS from anywhere",
                )
                # HTTPS Listener with default 404 action
                self.https_listener = self.shared_alb.add_listener(
                    "HttpsListener",
                    port=443,
                    protocol=elbv2.ApplicationProtocol.HTTPS,
                    certificates=[self.wildcard_certificate],
                    ssl_policy=elbv2.SslPolicy.TLS13_RES,
                    default_action=elbv2.ListenerAction.fixed_response(
                        status_code=404,
                        content_type="text/plain",
                        message_body="No app configured for this host",
                    ),
                )

            # The environment owns its hosted zone. This record sends every
            # agent root and webapp host in the zone to the shared ALB, whose
            # listener rules dispatch traffic by hostname.
            route53.ARecord(
                self, "WildcardDnsRecord",
                zone=hosted_zone,
                record_name=f"*.{shared_hosted_zone_name}",
                target=route53.RecordTarget.from_alias(targets.LoadBalancerTarget(self.shared_alb)),
            )

            # Export HTTPS-specific values
            CfnOutput(self, "SharedAlbHttpsListenerArn", value=self.https_listener.listener_arn, export_name=f"{prefix}-shared-alb-https-listener-arn")
            CfnOutput(self, "SharedAlbHostedZone", value=shared_hosted_zone_name, export_name=f"{prefix}-shared-alb-hosted-zone")
            CfnOutput(self, "WildcardCertificateArn", value=self.wildcard_certificate.certificate_arn, export_name=f"{prefix}-wildcard-cert-arn")

        # Export cluster and role values
        CfnOutput(self, "ClusterArn", value=self.cluster.cluster_arn, export_name=f"{prefix}-cluster-arn")
        CfnOutput(self, "ClusterName", value=self.cluster.cluster_name, export_name=f"{prefix}-cluster-name")
        CfnOutput(self, "TaskExecutionRoleArn", value=self.task_execution_role.role_arn, export_name=f"{prefix}-task-execution-role-arn")
        CfnOutput(self, "LogGroupName", value=self.log_group.log_group_name, export_name=f"{prefix}-ecs-log-group")

        # Export shared ALB values (always present)
        CfnOutput(self, "SharedAlbArn", value=self.shared_alb.load_balancer_arn, export_name=f"{prefix}-shared-alb-arn")
        CfnOutput(self, "SharedAlbDns", value=self.shared_alb.load_balancer_dns_name, export_name=f"{prefix}-shared-alb-dns")
        CfnOutput(self, "SharedAlbSecurityGroupId", value=self.alb_security_group.security_group_id, export_name=f"{prefix}-shared-alb-sg-id")
        CfnOutput(self, "SharedAlbHttpListenerArn", value=self.http_listener.listener_arn, export_name=f"{prefix}-shared-alb-http-listener-arn")
        CfnOutput(self, "SharedAlbCanonicalHostedZoneId", value=self.shared_alb.load_balancer_canonical_hosted_zone_id, export_name=f"{prefix}-shared-alb-canonical-hz-id")
        CfnOutput(self, "Ec2CapacityProviderName", value=self.ec2_capacity_provider.capacity_provider_name, export_name=f"{prefix}-ec2-capacity-provider-name")

    def _create_shared_alb(self, env_slug: str, https_enabled: bool) -> None:
        """Create the environment's own internet-facing ALB with its HTTP listener (HTTPS is added by the caller)."""
        self.alb_security_group = ec2.SecurityGroup(
            self, "SharedAlbSecurityGroup",
            vpc=self.cluster.vpc,
            security_group_name=f"humr-{env_slug}-shared-alb-sg",
            description="Security group for shared ALB - allows HTTP (and HTTPS if hosted zone configured)",
            allow_all_outbound=True,
        )
        self.alb_security_group.add_ingress_rule(
            peer=ec2.Peer.any_ipv4(),
            connection=ec2.Port.tcp(80),
            description="Allow HTTP from anywhere",
        )

        self.shared_alb = elbv2.ApplicationLoadBalancer(
            self, "SharedAlb",
            load_balancer_name=f"humr-{env_slug}-shared"[:32],
            vpc=self.cluster.vpc,
            internet_facing=True,
            security_group=self.alb_security_group,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
        )

        # When HTTPS is configured, :80 carries no per-host rules. Its default
        # redirects every host to HTTPS, so each agent needs only one HTTPS
        # rule instead of a matched :80/:443 pair (halving ALB rule usage).
        # HTTP-only mode keeps the 404 default and routes per host on :80.
        if https_enabled:
            http_default_action = elbv2.ListenerAction.redirect(
                protocol="HTTPS",
                port="443",
                permanent=True,
            )
        else:
            http_default_action = elbv2.ListenerAction.fixed_response(
                status_code=404,
                content_type="text/plain",
                message_body="No app configured for this host",
            )

        self.http_listener = self.shared_alb.add_listener(
            "HttpListener",
            port=80,
            protocol=elbv2.ApplicationProtocol.HTTP,
            default_action=http_default_action,
        )
        self.https_listener = None

    def _adopt_shared_alb(self, existing_network: ExistingNetwork) -> None:
        """Import an ALB someone else owns. Its owner keeps its listeners, :80 redirect and ingress rules."""
        self.alb_security_group = ec2.SecurityGroup.from_security_group_id(
            self, "SharedAlbSecurityGroup", security_group_id=existing_network.alb_security_group_id, mutable=False,
        )
        self.shared_alb = elbv2.ApplicationLoadBalancer.from_application_load_balancer_attributes(
            self, "SharedAlb",
            load_balancer_arn=existing_network.alb_arn,
            security_group_id=existing_network.alb_security_group_id,
            load_balancer_dns_name=existing_network.alb_dns_name,
            load_balancer_canonical_hosted_zone_id=existing_network.alb_canonical_hosted_zone_id,
        )
        self.http_listener = elbv2.ApplicationListener.from_application_listener_attributes(
            self, "HttpListener", listener_arn=existing_network.alb_http_listener_arn, security_group=self.alb_security_group,
        )
        self.https_listener = elbv2.ApplicationListener.from_application_listener_attributes(
            self, "HttpsListener", listener_arn=existing_network.alb_https_listener_arn, security_group=self.alb_security_group,
        )


class BuilderStack(Stack):
    """
    HumanityRules Builder Stack - EC2 instance for Docker builds with auto-stop watchdog.

    The instance is placed in a private subnet (uses NAT for outbound) with no inbound rules.
    SSM is used for remote access (no SSH keys needed). Docker cache persists on the root EBS
    volume while the instance is stopped; the volume dies with the instance. A watchdog service auto-stops the instance after
    15 minutes of inactivity.
    """

    # User data script: install Docker, create build directory, set up watchdog
    USER_DATA_SCRIPT = """#!/bin/bash
set -e

# Install Docker
dnf install -y docker
systemctl enable docker
systemctl start docker
usermod -aG docker ec2-user

# Create build directory
mkdir -p /build
chown ec2-user:ec2-user /build

# Watchdog script: stop instance after 15min idle
# Uses ec2-user home directory for activity file (avoids permission issues)
cat > /usr/local/bin/watchdog.sh << 'WATCHDOG'
#!/bin/bash
IDLE_TIMEOUT=900
ACTIVITY_FILE=/home/ec2-user/last_build_activity
touch $ACTIVITY_FILE
chown ec2-user:ec2-user $ACTIVITY_FILE
while true; do
  sleep 60
  idle=$(($(date +%s) - $(stat -c %Y $ACTIVITY_FILE)))
  if [ $idle -gt $IDLE_TIMEOUT ]; then
    shutdown -h now
  fi
done
WATCHDOG
chmod +x /usr/local/bin/watchdog.sh

# Watchdog systemd service
cat > /etc/systemd/system/watchdog.service << 'SERVICE'
[Unit]
Description=Builder idle watchdog
After=network.target

[Service]
ExecStart=/usr/local/bin/watchdog.sh
Restart=always

[Install]
WantedBy=multi-user.target
SERVICE
systemctl enable watchdog
systemctl start watchdog

# Signal successful initialization
touch /tmp/builder_ready
"""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        env_slug: str,
        vpc: ec2.IVpc,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = f"humr-{env_slug}"

        # IAM Role for EC2 instance
        self.instance_role = iam.Role(
            self, "BuilderRole",
            role_name=f"{prefix}-builder-role",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            managed_policies=[
                # SSM agent permissions
                iam.ManagedPolicy.from_aws_managed_policy_name("AmazonSSMManagedInstanceCore"),
            ],
        )

        # ECR push permissions (for all repositories in the account)
        self.instance_role.add_to_policy(iam.PolicyStatement(
            actions=[
                "ecr:GetAuthorizationToken",
            ],
            resources=["*"],
        ))
        self.instance_role.add_to_policy(iam.PolicyStatement(
            actions=[
                "ecr:BatchCheckLayerAvailability",
                "ecr:GetDownloadUrlForLayer",
                "ecr:BatchGetImage",
                "ecr:InitiateLayerUpload",
                "ecr:UploadLayerPart",
                "ecr:CompleteLayerUpload",
                "ecr:PutImage",
            ],
            resources=[f"arn:aws:ecr:{Aws.REGION}:{Aws.ACCOUNT_ID}:repository/humr/*"],
        ))

        # Security Group - no inbound rules (SSM works outbound-only)
        self.security_group = ec2.SecurityGroup(
            self, "BuilderSecurityGroup",
            vpc=vpc,
            security_group_name=f"{prefix}-builder-sg",
            description="Security group for Docker builder - no inbound (SSM only)",
            allow_all_outbound=True,
        )

        # EC2 Instance - Amazon Linux 2023, m8g.large (Graviton ARM64), 50GB root volume
        # ARM64 so Docker builds natively match ECS Fargate ARM64 target
        self.instance = ec2.Instance(
            self, "BuilderInstance",
            instance_name=f"{prefix}-builder",
            instance_type=ec2.InstanceType.of(ec2.InstanceClass.M8G, ec2.InstanceSize.LARGE),
            machine_image=ec2.MachineImage.latest_amazon_linux2023(cpu_type=ec2.AmazonLinuxCpuType.ARM_64),
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            security_group=self.security_group,
            role=self.instance_role,
            block_devices=[
                ec2.BlockDevice(
                    device_name="/dev/xvda",
                    volume=ec2.BlockDeviceVolume.ebs(
                        volume_size=50,
                        volume_type=ec2.EbsDeviceVolumeType.GP3,
                        delete_on_termination=True,
                    ),
                ),
            ],
            user_data=ec2.UserData.custom(self.USER_DATA_SCRIPT),
        )

        # Tag for environment identification (used by ec2_builder_utils to find the instance)
        from aws_cdk import Tags
        Tags.of(self.instance).add("humr:environment", env_slug)

        # Exports
        CfnOutput(self, "BuilderInstanceId", value=self.instance.instance_id, export_name=f"{prefix}-builder-instance-id")
        CfnOutput(self, "BuilderSecurityGroupId", value=self.security_group.security_group_id, export_name=f"{prefix}-builder-sg-id")


class EfsStack(Stack):
    """
    Shared EFS filesystem for persistent app workspaces (e.g., AI agent memory).

    One filesystem per environment, shared by all apps that need persistent storage.
    Each app creates its own EFS access point for path and UID isolation.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        env_slug: str,
        vpc: ec2.IVpc,
        vpc_cidr: str,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = f"humr-{env_slug}"

        self.security_group = ec2.SecurityGroup(
            self, "EfsSecurityGroup",
            vpc=vpc,
            security_group_name=f"{prefix}-efs-sg",
            description="Security group for EFS mount targets - allows NFS from VPC",
            allow_all_outbound=False,
        )
        self.security_group.add_ingress_rule(
            peer=ec2.Peer.ipv4(vpc_cidr),
            connection=ec2.Port.tcp(2049),
            description="Allow NFS from VPC",
        )

        self.file_system = efs.FileSystem(
            self, "SharedEfs",
            file_system_name=f"{prefix}-shared",
            vpc=vpc,
            security_group=self.security_group,
            performance_mode=efs.PerformanceMode.GENERAL_PURPOSE,
            throughput_mode=efs.ThroughputMode.BURSTING,
            removal_policy=RemovalPolicy.RETAIN,
            encrypted=True,
        )

        CfnOutput(self, "EfsFileSystemId", value=self.file_system.file_system_id, export_name=f"{prefix}-efs-id")
        CfnOutput(self, "EfsSecurityGroupId", value=self.security_group.security_group_id, export_name=f"{prefix}-efs-sg-id")


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def get_or_create_vpc_cidr(session: boto3.Session, env_slug: str) -> str:
    """Get existing VPC CIDR or find an available one."""
    cf_client = session.client("cloudformation")

    vpc_stack_name = f"humr-{env_slug}-vpc"
    if cloudformation_utils.stack_exists(cf_client, vpc_stack_name):
        logger.info("VPC stack '%(stack_name)s' already exists, getting existing CIDR", {"stack_name": vpc_stack_name})
        vpc_cidr = cloudformation_utils.get_stack_output(cf_client, vpc_stack_name, "VpcCidr")
        logger.info("Using existing VPC CIDR: %(vpc_cidr)s", {"vpc_cidr": vpc_cidr})
    else:
        logger.info("VPC stack '%(stack_name)s' does not exist, finding available CIDR", {"stack_name": vpc_stack_name})
        ec2_client = session.client("ec2")
        vpc_cidr = vpc_utils.find_available_vpc_cidr(ec2_client)["VpcCidr"]
        logger.info("Found available VPC CIDR: %(vpc_cidr)s", {"vpc_cidr": vpc_cidr})

    if not vpc_cidr:
        raise RuntimeError("Could not get VPC CIDR")

    return vpc_cidr



# =============================================================================
# DEPLOYMENT FUNCTIONS
# =============================================================================


def deploy(
    session: boto3.Session,
    env_slug: str,
    synth_only: bool,
    shared_alb_hosted_zone: str | None,
    eni_trunking_enabled: bool,
    existing_network: ExistingNetwork | None,
) -> bool:
    """
    Deploy shared infrastructure: VPC, ECS cluster, and shared ALB.

    Args:
        session: Boto3 session with assumed role credentials.
        env_slug: Environment slug for resource naming (e.g., "default", "prod").
        synth_only: If True, only synthesize templates, don't deploy.
        shared_alb_hosted_zone: Hosted zone for wildcard cert (e.g., "dev.example.com"). None = HTTP only.
        eni_trunking_enabled: Environment.eni_trunking_enabled; picks the container instance type via node_packing.
        existing_network: VPC + ALB to adopt instead of creating them (the shared sandbox); None = create both.
    Returns:
        True on success, False on failure.
    """
    logger.info("Deploying shared infrastructure for environment '%(env_slug)s'", {"env_slug": env_slug})

    cf_client = session.client("cloudformation")
    vpc_stack_name = f"humr-{env_slug}-vpc"
    cluster_stack_name = f"humr-{env_slug}-cluster"
    builder_stack_name = f"humr-{env_slug}-builder"
    efs_stack_name = f"humr-{env_slug}-efs"

    cloudformation_utils.cleanup_rollback_complete_stacks(cf_client, [vpc_stack_name, cluster_stack_name, builder_stack_name, efs_stack_name])

    if existing_network:
        vpc_cidr = existing_network.vpc_cidr
    else:
        vpc_cidr = get_or_create_vpc_cidr(session=session, env_slug=env_slug)

    # Look up hosted zone ID if hosted zone name is provided
    shared_hosted_zone_id = None
    existing_certificate_arn = None
    if shared_alb_hosted_zone:
        logger.info("Looking up hosted zone for '%(hosted_zone)s'", {"hosted_zone": shared_alb_hosted_zone})
        shared_hosted_zone_id = route53_utils.get_hosted_zone_id(session=session, hosted_zone_name=shared_alb_hosted_zone)
        if shared_hosted_zone_id:
            logger.info("Found hosted zone: %(hosted_zone_id)s", {"hosted_zone_id": shared_hosted_zone_id})
            # Check if wildcard certificate already exists
            existing_certificate_arn = acm_utils.find_wildcard_certificate(session=session, domain_name=shared_alb_hosted_zone)
            if existing_certificate_arn:
                logger.info("Will use existing wildcard certificate")
            else:
                logger.info("No existing wildcard certificate found, will create new one")
        else:
            logger.error("Could not find hosted zone '%(hosted_zone)s', HTTPS will not be configured", {"hosted_zone": shared_alb_hosted_zone})
            shared_alb_hosted_zone = None  # Fall back to HTTP-only

    with cdk_utils.jsii_synth_lock:
        cdk_app = App(outdir=str(cdk_utils.create_synth_dir(name=f"humr-{env_slug}-base")))

        vpc_stack = VpcStack(cdk_app, vpc_stack_name, env_slug=env_slug, vpc_cidr=vpc_cidr, existing_network=existing_network)

        builder_stack = BuilderStack(cdk_app, builder_stack_name, env_slug=env_slug, vpc=vpc_stack.vpc)
        builder_stack.add_dependency(vpc_stack)

        node_profile = node_packing.profile_for(eni_trunking_enabled=eni_trunking_enabled)
        ecs_cluster_stack = EcsClusterStack(
            cdk_app,
            cluster_stack_name,
            env_slug=env_slug,
            vpc=vpc_stack.vpc,
            container_instance_type=ec2.InstanceType(node_profile.instance_type),
            shared_hosted_zone_name=shared_alb_hosted_zone,
            shared_hosted_zone_id=shared_hosted_zone_id,
            existing_certificate_arn=existing_certificate_arn,
            existing_network=existing_network,
        )
        ecs_cluster_stack.add_dependency(vpc_stack)

        efs_stack = EfsStack(cdk_app, efs_stack_name, env_slug=env_slug, vpc=vpc_stack.vpc, vpc_cidr=vpc_cidr)
        efs_stack.add_dependency(vpc_stack)

        assembly_dir = cdk_utils.synth_cdk_app(cdk_app)

    if synth_only:
        return True

    success = cdk_utils.deploy_from_assembly(assembly_dir=assembly_dir, session=session, stack_names=None)

    if success:
        # Account+Region-scoped and idempotent: shared across environments, reasserted each deploy.
        # Non-fatal — the environment is usable even if logging fails to enable.
        bedrock_logging_utils.ensure_invocation_logging(session=session)
        logger.info("Infrastructure deployment complete for environment '%(env_slug)s'", {"env_slug": env_slug})

    return success


def teardown(session: boto3.Session, env_slug: str) -> bool:
    """
    Delete every CloudFormation stack owned by the given environment.

    Stacks are discovered dynamically by name prefix (``humr-{env_slug}-``)
    rather than from a hardcoded list, so any stack added later (auth-service,
    policy-proxy-ecr, ...) is torn down as long as it follows the naming
    convention. Deletion runs in rounds because CloudFormation blocks deletion
    of a stack whose exports are still imported: each round deletes whatever
    is currently leaf, which unblocks the next round.
    """
    cf_client = session.client("cloudformation")
    prefix = f"humr-{env_slug}-"

    logger.info("Tearing down infrastructure for environment '%(env_slug)s'", {"env_slug": env_slug})

    # Note: Bedrock invocation logging (account+Region-scoped) is intentionally left in place — its
    # log group/role are shared across environments and there is no account-offboarding hook.

    max_rounds = 5
    for round_num in range(1, max_rounds + 1):
        remaining = cloudformation_utils.list_stacks_by_prefix(cf_client, prefix=prefix)
        if not remaining:
            logger.info("All stacks for '%(env_slug)s' deleted", {"env_slug": env_slug})
            return True

        logger.info(
            "Teardown round %(round)d — %(count)d stack(s) remaining: %(stacks)s",
            {"round": round_num, "count": len(remaining), "stacks": ", ".join(remaining)},
        )

        progress = False
        for stack_name in remaining:
            if cloudformation_utils.delete_stack_and_wait(cf_client, stack_name=stack_name):
                progress = True

        if not progress:
            logger.error(
                "Teardown stalled after round %(round)d — no stacks deleted this pass. Remaining: %(stacks)s",
                {"round": round_num, "stacks": ", ".join(remaining)},
            )
            return False

    still_present = cloudformation_utils.list_stacks_by_prefix(cf_client, prefix=prefix)
    if still_present:
        logger.error(
            "Teardown exceeded %(max)d rounds. Still present: %(stacks)s",
            {"max": max_rounds, "stacks": ", ".join(still_present)},
        )
        return False

    return True
