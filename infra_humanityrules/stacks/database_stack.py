"""Database Stack for Humanity Rules - single-instance RDS PostgreSQL.

One small instance is plenty for the control plane's load (tens of connections, idle most of
the time). Its security group starts with no ingress: AppStack opens 5432 to the control
plane's task security group only, because agents run arbitrary code inside this same VPC.
"""

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_rds as rds
from constructs import Construct


class DatabaseStack(Stack):
    """RDS PostgreSQL database for Humanity Rules."""

    def __init__(self, scope: Construct, construct_id: str, vpc: ec2.IVpc, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.security_group = ec2.SecurityGroup(
            self,
            "PostgresSecurityGroup",
            vpc=vpc,
            security_group_name="humr-prod-postgres-sg",
            description="PostgreSQL - ingress granted to the control plane tasks only",
            allow_all_outbound=False,
        )

        # The generated secret contains: host, port, dbname, username, password
        self.instance = rds.DatabaseInstance(
            self,
            "PostgresInstance",
            engine=rds.DatabaseInstanceEngine.postgres(version=rds.PostgresEngineVersion.of("16.15", "16")),
            instance_identifier="humr-prod-postgres",
            instance_type=ec2.InstanceType.of(ec2.InstanceClass.BURSTABLE4_GRAVITON, ec2.InstanceSize.MICRO),
            database_name="humr",
            credentials=rds.Credentials.from_generated_secret("dbadmin", secret_name="humr/prod/postgres/credentials"),
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            security_groups=[self.security_group],
            allocated_storage=20,
            storage_type=rds.StorageType.GP3,
            storage_encrypted=True,
            multi_az=False,
            publicly_accessible=False,
            backup_retention=Duration.days(7),
            removal_policy=RemovalPolicy.SNAPSHOT,
        )

        self.database_secret = self.instance.secret

        CfnOutput(self, "Endpoint", value=self.instance.db_instance_endpoint_address)
        CfnOutput(self, "SecretArn", value=self.instance.secret.secret_arn)
