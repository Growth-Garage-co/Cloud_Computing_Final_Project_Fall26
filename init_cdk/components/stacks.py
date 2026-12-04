"""CloudFormation stacks for the CDN.

  OriginStack     load balancer + 2 origin servers in 2 zones (auto-replaced if one dies),
                  plus the two secrets
  CacheNodeStack  one nginx cache server: an edge (public) or the origin shield
  ClientStack     a small machine that plays "a user in Japan" for speed tests
  AccessStack     IAM groups for the team and an optional GitHub deploy role
"""

from __future__ import annotations

from pathlib import Path

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    Tags,
    aws_autoscaling as autoscaling,
    aws_ec2 as ec2,
    aws_elasticloadbalancingv2 as elbv2,
    aws_iam as iam,
    aws_secretsmanager as secretsmanager,
)
from constructs import Construct

from . import boot, nginx_conf

INSTANCE_TYPE = ec2.InstanceType.of(ec2.InstanceClass.T3, ec2.InstanceSize.MICRO)
BENCHMARK_SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "benchmark.py"


def _public_vpc(scope: Construct, max_azs: int = 2) -> ec2.Vpc:
    # Public subnets only: no NAT gateway (about $32/month each) is needed,
    # because every server has a public IP for package installs.
    return ec2.Vpc(
        scope,
        "Vpc",
        max_azs=max_azs,
        nat_gateways=0,
        subnet_configuration=[
            ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24)
        ],
    )


def _instance_role(scope: Construct, secrets: list[secretsmanager.ISecret]) -> iam.Role:
    # SSM: lets the team run commands (purge, warm, benchmark) without SSH or
    # open port 22. Secret read is limited to exactly the secrets this node needs.
    role = iam.Role(
        scope,
        "InstanceRole",
        assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
        managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name("AmazonSSMManagedInstanceCore")],
    )
    for secret in secrets:
        # grant_read matches the random suffix AWS adds to secret ARNs.
        secret.grant_read(role)
    return role


class OriginStack(Stack):
    def __init__(
        self, scope: Construct, construct_id: str, *, project_tag: str, instance_count: int = 2, **kwargs
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        Tags.of(self).add("CdnRole", "origin")

        secret_options = dict(
            generate_secret_string=secretsmanager.SecretStringGenerator(
                exclude_punctuation=True, password_length=40
            ),
            removal_policy=RemovalPolicy.DESTROY,
        )
        # Fixed names: edges in other regions look the secrets up by name.
        # Secret.secret_name renders a broken expression across regions, so
        # these plain strings are passed around instead.
        # `tools/cdn_ops.py destroy` force-deletes the secrets so a redeploy can reuse the names.
        self.origin_verify_secret_name = f"{project_tag}/origin-verify"
        self.bypass_key_secret_name = f"{project_tag}/cache-bypass-key"
        self.origin_verify_secret = secretsmanager.Secret(
            self,
            "OriginVerifySecret",
            secret_name=self.origin_verify_secret_name,
            description="Header value that proves a request came through the CDN",
            **secret_options,
        )
        self.bypass_key_secret = secretsmanager.Secret(
            self,
            "CacheBypassKey",
            secret_name=self.bypass_key_secret_name,
            description="Send as X-Cache-Bypass to force a cache miss (team testing only)",
            **secret_options,
        )

        vpc = _public_vpc(self)

        alb_sg = ec2.SecurityGroup(self, "AlbSg", vpc=vpc, description="Origin load balancer: HTTP from anywhere")
        alb_sg.add_ingress_rule(ec2.Peer.any_ipv4(), ec2.Port.tcp(80), "HTTP")
        # No ingress here: the load balancer target registration below adds the
        # one rule needed (HTTP from the load balancer only).
        origin_sg = ec2.SecurityGroup(
            self, "OriginSg", vpc=vpc, description="Origin servers: HTTP from the load balancer only"
        )

        launch_template = ec2.LaunchTemplate(
            self,
            "OriginLaunchTemplate",
            instance_type=INSTANCE_TYPE,
            machine_image=ec2.MachineImage.latest_amazon_linux2023(),
            role=_instance_role(self, [self.origin_verify_secret]),
            security_group=origin_sg,
            associate_public_ip_address=True,
            require_imdsv2=True,
            user_data=boot.origin_user_data(self.region, self.origin_verify_secret_name),
        )

        asg = autoscaling.AutoScalingGroup(
            self,
            "OriginServers",
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            launch_template=launch_template,
            min_capacity=instance_count,
            max_capacity=instance_count,
            # Replace an instance when the load balancer says it is unhealthy,
            # not only when EC2 says the machine is down.
            health_checks=autoscaling.HealthChecks.with_additional_checks(
                additional_types=[autoscaling.AdditionalHealthCheckType.ELB],
                grace_period=Duration.minutes(5),
            ),
            # A changed boot script or website replaces servers one at a time,
            # keeping one in service, instead of leaving the old version running.
            update_policy=autoscaling.UpdatePolicy.rolling_update(
                max_batch_size=1,
                min_instances_in_service=instance_count - 1,
                pause_time=Duration.minutes(5),
            ),
        )

        alb = elbv2.ApplicationLoadBalancer(self, "OriginAlb", vpc=vpc, internet_facing=True, security_group=alb_sg)
        listener = alb.add_listener("Http", port=80, open=False)
        target_group = listener.add_targets(
            "Origins",
            port=80,
            targets=[asg],
            deregistration_delay=Duration.seconds(10),
            health_check=elbv2.HealthCheck(
                path="/healthz",
                interval=Duration.seconds(10),
                timeout=Duration.seconds(5),
                healthy_threshold_count=2,
                unhealthy_threshold_count=2,
            ),
        )

        self.origin_dns = alb.load_balancer_dns_name
        CfnOutput(self, "OriginUrl", value=f"http://{alb.load_balancer_dns_name}")
        CfnOutput(self, "OriginTargetGroupArn", value=target_group.target_group_arn)
        CfnOutput(self, "OriginVerifySecretName", value=self.origin_verify_secret_name)
        CfnOutput(self, "CacheBypassKeyName", value=self.bypass_key_secret_name)


class CacheNodeStack(Stack):
    """An nginx caching server. role="edge" faces users; role="shield" sits next to the origin."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        role: str,
        label: str,
        upstream_host: str,
        upstream_is_hostname: bool,
        secret_region: str,
        origin_verify_secret: secretsmanager.ISecret,
        origin_verify_secret_name: str,
        bypass_key_secret: secretsmanager.ISecret,
        bypass_key_secret_name: str,
        warm_paths: list[str],
        fallback_ttl: str = "10m",
        rate_limit_per_second: int = 20,
        rate_limit_burst: int = 40,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        Tags.of(self).add("CdnRole", role)

        vpc = _public_vpc(self, max_azs=1)
        sg = ec2.SecurityGroup(self, "Sg", vpc=vpc, description=f"CDN {role} node: HTTP")
        # The shield is protected by the secret header (it rejects anything
        # that is not one of our edges), so port 80 can stay open.
        sg.add_ingress_rule(ec2.Peer.any_ipv4(), ec2.Port.tcp(80), "HTTP")

        settings = nginx_conf.CacheNodeSettings(
            role=role,
            label=label,
            upstream_host=upstream_host,
            upstream_is_hostname=upstream_is_hostname,
            fallback_ttl=fallback_ttl,
            rate_limit_per_second=rate_limit_per_second,
            rate_limit_burst=rate_limit_burst,
        )
        instance = ec2.Instance(
            self,
            "Server",
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            security_group=sg,
            instance_type=INSTANCE_TYPE,
            machine_image=ec2.MachineImage.latest_amazon_linux2023(),
            role=_instance_role(self, [origin_verify_secret, bypass_key_secret]),
            require_imdsv2=True,
            user_data=boot.cache_node_user_data(
                settings,
                secret_region,
                origin_verify_secret_name,
                bypass_key_secret_name,
                warm_paths,
            ),
            # A changed boot script only takes effect on a new instance.
            user_data_causes_replacement=True,
        )

        if role == "shield":
            # Edges have the shield's address written into their config, so it
            # must never change: give it a fixed (Elastic) IP.
            eip = ec2.CfnEIP(self, "Eip", domain="vpc")
            ec2.CfnEIPAssociation(self, "EipAssociation", allocation_id=eip.attr_allocation_id, instance_id=instance.instance_id)
            self.public_ip = eip.attr_public_ip
        else:
            self.public_ip = instance.instance_public_ip

        CfnOutput(self, "Url", value=f"http://{self.public_ip}")
        CfnOutput(self, "InstanceId", value=instance.instance_id)


class ClientStack(Stack):
    """A machine in another country that plays "a user there" for speed tests."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        secret_region: str,
        origin_verify_secret: secretsmanager.ISecret,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        Tags.of(self).add("CdnRole", "client")

        vpc = _public_vpc(self, max_azs=1)
        sg = ec2.SecurityGroup(self, "Sg", vpc=vpc, description="Benchmark client: no inbound traffic")

        user_data = ec2.UserData.for_linux()
        user_data.add_commands(
            "mkdir -p /opt/cdn",
            boot._heredoc("/opt/cdn/benchmark.py", BENCHMARK_SCRIPT.read_text(), marker="BENCH_EOF"),
            "chmod +x /opt/cdn/benchmark.py",
        )
        instance = ec2.Instance(
            self,
            "Client",
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            security_group=sg,
            instance_type=INSTANCE_TYPE,
            machine_image=ec2.MachineImage.latest_amazon_linux2023(),
            # It reads the origin secret so it can measure the origin directly
            # (the "without CDN" side of the demo).
            role=_instance_role(self, [origin_verify_secret]),
            require_imdsv2=True,
            user_data=user_data,
            user_data_causes_replacement=True,
        )
        CfnOutput(self, "InstanceId", value=instance.instance_id)


class AccessStack(Stack):
    """Who may do what. Add each teammate's IAM user to one group.

    CdnDeployers  deploy and change the stack, only through the roles CDK bootstrap creates
    CdnOperators  run the ops tool: purge, warm, benchmark, failover demo; read outputs
    CdnViewers    look, don't touch

    With a GitHub repo (config.GITHUB_REPO), also creates a role GitHub Actions
    can use to deploy from that repo's main branch, without storing AWS keys in GitHub.

    Note: CDK's bootstrap roles can change anything in their region, so use a
    dedicated AWS account for the class, and treat deployers as admins of it.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        project_tag: str,
        regions: list[str],
        github_repo: str | None = None,
        github_oidc_provider_arn: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # Only CDK's roles in the regions this project uses.
        cdk_roles = [f"arn:{self.partition}:iam::{self.account}:role/cdk-hnb659fds-*-{self.account}-{r}" for r in regions]
        read_stacks = iam.PolicyStatement(
            actions=[
                "cloudformation:DescribeStacks",
                "cloudformation:ListStacks",
                "ec2:DescribeInstances",
                "autoscaling:DescribeAutoScalingGroups",
                "elasticloadbalancing:Describe*",
            ],
            resources=["*"],
        )
        tagged = {"StringEquals": {"aws:ResourceTag/CdnProject": project_tag}}

        deployers = iam.Group(self, "Deployers", group_name="CdnDeployers")
        deployers.add_to_policy(iam.PolicyStatement(actions=["sts:AssumeRole"], resources=cdk_roles))
        deployers.add_to_policy(read_stacks)

        # Run Command runs any shell command as root on the tagged servers, so
        # operators are effectively administrators of those servers.
        operators = iam.Group(self, "Operators", group_name="CdnOperators")
        operators.add_to_policy(read_stacks)
        operators.add_to_policy(
            iam.PolicyStatement(
                actions=["ssm:SendCommand"],
                resources=[f"arn:{self.partition}:ec2:*:{self.account}:instance/*"],
                conditions={"StringEquals": {"ssm:resourceTag/CdnProject": project_tag}},
            )
        )
        operators.add_to_policy(
            iam.PolicyStatement(
                actions=["ssm:SendCommand"],
                resources=[f"arn:{self.partition}:ssm:*::document/AWS-RunShellScript"],
            )
        )
        operators.add_to_policy(
            iam.PolicyStatement(actions=["ssm:GetCommandInvocation", "ssm:ListCommandInvocations"], resources=["*"])
        )
        operators.add_to_policy(
            iam.PolicyStatement(
                actions=["secretsmanager:GetSecretValue"],
                resources=[f"arn:{self.partition}:secretsmanager:*:{self.account}:secret:*"],
                conditions=tagged,
            )
        )
        # Failover demo: may terminate origin servers only (the group replaces them).
        operators.add_to_policy(
            iam.PolicyStatement(
                actions=["ec2:TerminateInstances"],
                resources=[f"arn:{self.partition}:ec2:*:{self.account}:instance/*"],
                conditions={"StringEquals": {"aws:ResourceTag/CdnProject": project_tag, "aws:ResourceTag/CdnRole": "origin"}},
            )
        )

        viewers = iam.Group(self, "Viewers", group_name="CdnViewers")
        viewers.add_to_policy(read_stacks)

        if github_repo:
            # An AWS account can hold only one GitHub provider; reuse it if it exists.
            if github_oidc_provider_arn:
                provider = iam.OpenIdConnectProvider.from_open_id_connect_provider_arn(
                    self, "GitHubOidc", github_oidc_provider_arn
                )
            else:
                provider = iam.OpenIdConnectProvider(
                    self,
                    "GitHubOidc",
                    url="https://token.actions.githubusercontent.com",
                    client_ids=["sts.amazonaws.com"],
                )
            owner, _, repo = github_repo.partition("/")
            deploy_role = iam.Role(
                self,
                "GitHubDeployRole",
                assumed_by=iam.WebIdentityPrincipal(
                    provider.open_id_connect_provider_arn,
                    conditions={
                        "StringEquals": {"token.actions.githubusercontent.com:aud": "sts.amazonaws.com"},
                        # Repos created after 15 July 2026 put owner and repo IDs in the
                        # subject ("repo:owner@123/name@456:..."); older ones do not.
                        "StringLike": {
                            "token.actions.githubusercontent.com:sub": [
                                f"repo:{owner}/{repo}:ref:refs/heads/main",
                                f"repo:{owner}@*/{repo}@*:ref:refs/heads/main",
                            ]
                        },
                    },
                ),
                max_session_duration=Duration.hours(1),
            )
            deploy_role.add_to_policy(iam.PolicyStatement(actions=["sts:AssumeRole"], resources=cdk_roles))
            deploy_role.add_to_policy(read_stacks)
            CfnOutput(self, "GitHubDeployRoleArn", value=deploy_role.role_arn)
