"""The CloudFormation stacks.

  OriginStack     the two secrets, and 2 origin servers in 2 zones behind a load
                  balancer (a server that fails its health check is replaced)
  CacheNodeStack  one nginx cache server: an edge (faces visitors) or the shield
  ClientStack     a small machine that plays "a user in Japan" for the speed test
"""

from pathlib import Path

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_autoscaling as autoscaling,
    aws_ec2 as ec2,
    aws_elasticloadbalancingv2 as elbv2,
    aws_iam as iam,
    aws_secretsmanager as secretsmanager,
)
from constructs import Construct

import config

from . import boot

INSTANCE_TYPE = ec2.InstanceType.of(ec2.InstanceClass.T3, ec2.InstanceSize.MICRO)
LINUX = ec2.MachineImage.latest_amazon_linux2023()
BENCHMARK_SCRIPT = Path(__file__).parent.parent / "tools" / "benchmark.py"


def public_vpc(scope: Construct, zones: int) -> ec2.Vpc:
    # Public subnets only. No NAT gateway (about $32/month) is needed because
    # every server has its own public IP.
    return ec2.Vpc(
        scope,
        "Vpc",
        max_azs=zones,
        nat_gateways=0,
        subnet_configuration=[ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC)],
    )


def server_role(scope: Stack, secret_names: list[str]) -> iam.Role:
    """Each server may be managed through Systems Manager (no SSH needed) and
    read exactly the secrets it needs, nothing else."""
    role = iam.Role(
        scope,
        "ServerRole",
        assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
        managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name("AmazonSSMManagedInstanceCore")],
    )
    role.add_to_policy(
        iam.PolicyStatement(
            actions=["secretsmanager:GetSecretValue"],
            # AWS adds a random 6-character suffix to every secret's ARN.
            resources=[
                f"arn:{scope.partition}:secretsmanager:{config.ORIGIN_REGION}:{scope.account}:secret:{name}-??????"
                for name in secret_names
            ],
        )
    )
    return role


class OriginStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        for logical_id, name in [("OriginVerify", config.ORIGIN_VERIFY_SECRET), ("BypassKey", config.BYPASS_KEY_SECRET)]:
            secretsmanager.Secret(
                self,
                logical_id,
                secret_name=name,
                generate_secret_string=secretsmanager.SecretStringGenerator(exclude_punctuation=True, password_length=40),
                removal_policy=RemovalPolicy.DESTROY,
            )

        vpc = public_vpc(self, zones=2)
        alb_sg = ec2.SecurityGroup(self, "AlbSg", vpc=vpc, description="Origin load balancer: HTTP from anywhere")
        alb_sg.add_ingress_rule(ec2.Peer.any_ipv4(), ec2.Port.tcp(80))
        # No rules here: connecting the load balancer below allows HTTP from it, and only from it.
        server_sg = ec2.SecurityGroup(self, "OriginSg", vpc=vpc, description="Origin servers: HTTP from the load balancer")

        servers = autoscaling.AutoScalingGroup(
            self,
            "OriginServers",
            vpc=vpc,
            launch_template=ec2.LaunchTemplate(
                self,
                "OriginLaunchTemplate",
                instance_type=INSTANCE_TYPE,
                machine_image=LINUX,
                role=server_role(self, [config.ORIGIN_VERIFY_SECRET]),
                security_group=server_sg,
                associate_public_ip_address=True,
                require_imdsv2=True,
                user_data=boot.origin_user_data(),
            ),
            min_capacity=config.ORIGIN_INSTANCE_COUNT,
            max_capacity=config.ORIGIN_INSTANCE_COUNT,
            # Replace a server when the load balancer finds it unhealthy, not
            # only when the machine itself is down.
            health_checks=autoscaling.HealthChecks.with_additional_checks(
                additional_types=[autoscaling.AdditionalHealthCheckType.ELB], grace_period=Duration.minutes(5)
            ),
            # After a change, replace servers one at a time, so one keeps serving.
            update_policy=autoscaling.UpdatePolicy.rolling_update(
                max_batch_size=1,
                min_instances_in_service=config.ORIGIN_INSTANCE_COUNT - 1,
                pause_time=Duration.minutes(5),  # time for a new server to boot
            ),
        )

        alb = elbv2.ApplicationLoadBalancer(self, "OriginAlb", vpc=vpc, internet_facing=True, security_group=alb_sg)
        targets = alb.add_listener("Http", port=80, open=False).add_targets(
            "Origins",
            port=80,
            targets=[servers],
            deregistration_delay=Duration.seconds(10),
            health_check=elbv2.HealthCheck(path="/healthz", interval=Duration.seconds(10), healthy_threshold_count=2),
        )

        self.dns_name = alb.load_balancer_dns_name
        CfnOutput(self, "OriginUrl", value=f"http://{self.dns_name}")
        CfnOutput(self, "OriginTargetGroupArn", value=targets.target_group_arn)


class CacheNodeStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, role: str, label: str, upstream_host: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        vpc = public_vpc(self, zones=1)
        # Open to everyone: edges serve visitors, and the shield rejects anything
        # without the secret header.
        sg = ec2.SecurityGroup(self, "Sg", vpc=vpc, description=f"CDN {role}: HTTP")
        sg.add_ingress_rule(ec2.Peer.any_ipv4(), ec2.Port.tcp(80))

        server = ec2.Instance(
            self,
            "Server",
            vpc=vpc,
            security_group=sg,
            instance_type=INSTANCE_TYPE,
            machine_image=LINUX,
            role=server_role(self, [config.ORIGIN_VERIFY_SECRET, config.BYPASS_KEY_SECRET]),
            require_imdsv2=True,
            user_data=boot.cache_node_user_data(role, label, upstream_host),
            user_data_causes_replacement=True,  # a changed boot script needs a new server
        )

        if role == "shield":
            # Edges have the shield's address in their config, so it must never
            # change: give it a fixed (Elastic) IP.
            eip = ec2.CfnEIP(self, "Eip", instance_id=server.instance_id)
            self.public_ip = eip.attr_public_ip
        else:
            self.public_ip = server.instance_public_ip

        CfnOutput(self, "Url", value=f"http://{self.public_ip}")
        CfnOutput(self, "InstanceId", value=server.instance_id)


class ClientStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        vpc = public_vpc(self, zones=1)
        client = ec2.Instance(
            self,
            "Client",
            vpc=vpc,
            security_group=ec2.SecurityGroup(self, "Sg", vpc=vpc, description="Benchmark client: no inbound"),
            instance_type=INSTANCE_TYPE,
            machine_image=LINUX,
            # Reads the origin secret to measure the origin directly ("without the CDN").
            role=server_role(self, [config.ORIGIN_VERIFY_SECRET]),
            require_imdsv2=True,
            user_data=boot.client_user_data(BENCHMARK_SCRIPT.read_text()),
            user_data_causes_replacement=True,
        )
        CfnOutput(self, "InstanceId", value=client.instance_id)
