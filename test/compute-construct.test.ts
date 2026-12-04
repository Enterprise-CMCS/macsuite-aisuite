import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AisuiteInfrastructureStack } from "../src/aisuite-infrastructure-stack";
import {
  API_CONTAINER_PORT,
  API_HEALTH_CHECK_PATH,
  REVIEW_CONTAINER_NAME,
} from "../src/constructs/compute-construct";
import { STUB_VPC_CONTEXT_KEY } from "../src/constructs/networking-construct";
import {
  DEPLOYMENT_ENVIRONMENT_NAMES,
  FALCON_ENABLED_ENV_KEY,
  type DeploymentEnvironmentName,
  getDeploymentConfig,
} from "../src/deployment-config";

const EXPECTED_OUTPUTS = [
  "AlbDnsName",
  "ApiClusterName",
  "ApiServiceName",
  "ApiEcrRepositoryUri",
] as const;

function synthesize(environmentName: DeploymentEnvironmentName): Template {
  const app = new cdk.App({ context: { [STUB_VPC_CONTEXT_KEY]: true } });
  const config = getDeploymentConfig(environmentName);
  delete config.falcon;
  const stack = new AisuiteInfrastructureStack(app, config.stackName, {
    deploymentConfig: config,
    env: config.awsEnvironment,
    stackName: config.stackName,
  });

  return Template.fromStack(stack);
}

function apiContainerEnvironment(
  template: Template,
  family: string,
): Record<string, string> {
  const bucketNames = Object.fromEntries(
    Object.entries(template.findResources("AWS::S3::Bucket")).map(
      ([logicalId, bucket]) => [
        logicalId,
        bucket.Properties?.BucketName as string,
      ],
    ),
  );

  const containers = Object.values(
    template.findResources("AWS::ECS::TaskDefinition", {
      Properties: { Family: family },
    }),
  ).flatMap(
    (taskDefinition) =>
      (taskDefinition.Properties?.ContainerDefinitions as Array<{
        Environment?: Array<{ Name: string; Value: unknown }>;
      }>) ?? [],
  );

  return Object.fromEntries(
    containers.flatMap(
      (container) =>
        container.Environment?.map(({ Name, Value }) => [
          Name,
          typeof Value === "string"
            ? Value
            : (bucketNames[(Value as { Ref?: string }).Ref ?? ""] ??
              JSON.stringify(Value)),
        ]) ?? [],
    ),
  );
}

describe("AISuite tasks with CrowdStrike Falcon", () => {
  it.each([
    { workload: "rag-api", cpu: "512", memory: "1024", command: [
      "uvicorn", "search.routes.endpoint:app", "--host", "0.0.0.0", "--port", String(API_CONTAINER_PORT),
    ] },
    { workload: REVIEW_CONTAINER_NAME, cpu: "1024", memory: "2048", command: [
      "python", "-m", "search.manifest_review",
    ] },
  ])("injects the Falcon sensor into $workload without changing its command", ({ workload, cpu, memory, command }) => {
    const app = new cdk.App({ context: { [STUB_VPC_CONTEXT_KEY]: true } });
    const deploymentConfig = getDeploymentConfig("dev");
    deploymentConfig.falcon = {
      image: "example.invalid/falcon:test",
      registryCredentialsSecretName: "artifactory/pull",
      secretName: "crowdstrike/falcon",
    };
    const stack = new AisuiteInfrastructureStack(
      app,
      deploymentConfig.stackName,
      {
        deploymentConfig,
        env: deploymentConfig.awsEnvironment,
        stackName: deploymentConfig.stackName,
      },
    );
    const template = Template.fromStack(stack);
    const falconLoader = [
      "/tmp/CrowdStrike/rootfs/lib64/ld-linux-x86-64.so.2",
      "--library-path",
      "/tmp/CrowdStrike/rootfs/lib64",
      "/tmp/CrowdStrike/rootfs/bin/bash",
    ];

    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      Family: `aisuite-dev-${workload}`,
      Cpu: cpu,
      Memory: memory,
      Volumes: [{ Name: "crowdstrike-falcon-volume" }],
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          Essential: false,
          Image: "example.invalid/falcon:test",
          LogConfiguration: Match.objectLike({
            Options: Match.objectLike({
              "awslogs-stream-prefix": "falcon-init",
            }),
          }),
          MountPoints: [
            {
              ContainerPath: "/tmp/CrowdStrike",
              ReadOnly: false,
              SourceVolume: "crowdstrike-falcon-volume",
            },
          ],
          Name: "crowdstrike-falcon-init-container",
          ReadonlyRootFilesystem: true,
          RepositoryCredentials: {
            CredentialsParameter: Match.anyValue(),
          },
          User: "0:0",
        }),
        Match.objectLike({
          Command: command,
          DependsOn: [
            {
              Condition: "SUCCESS",
              ContainerName: "crowdstrike-falcon-init-container",
            },
          ],
          EntryPoint: [
            ...falconLoader,
            "-c",
            Match.stringLikeRegexp(
              `--tags=${workload},dev,${workload}-dev .*exec ${falconLoader.join(" ")} /tmp/CrowdStrike/rootfs/entrypoint-ecs.sh "\\$@"$`,
            ),
            "--",
          ],
          LinuxParameters: {
            Capabilities: { Add: ["SYS_PTRACE"] },
            Tmpfs: [
              {
                ContainerPath: "/tmp/CrowdStrike-private",
                Size: 64,
                MountOptions: ["rw", "noexec", "nosuid"],
              },
            ],
          },
          MountPoints: [
            {
              ContainerPath: "/tmp/CrowdStrike",
              ReadOnly: false,
              SourceVolume: "crowdstrike-falcon-volume",
            },
          ],
          Name: workload,
          Secrets: Match.arrayWith([
            Match.objectLike({ Name: "FALCON_CID" }),
            Match.objectLike({ Name: "FALCON_PROVISIONING_TOKEN" }),
          ]),
        }),
      ]),
    });
    expect(JSON.stringify(template.toJSON())).not.toContain(
      '"Name":"FALCONCTL_OPTS"',
    );
  });
});

describe.each(DEPLOYMENT_ENVIRONMENT_NAMES)(
  "AISuite %s RAG API",
  (environmentName) => {
    const serviceName = `aisuite-${environmentName}-rag-api`;

    afterEach(() => vi.unstubAllEnvs());

    it("runs the API on a Fargate service in its own cluster", () => {
      vi.stubEnv(FALCON_ENABLED_ENV_KEY, "true");
      const template = synthesize(environmentName);

      template.hasResourceProperties("AWS::ECS::Cluster", {
        ClusterName: serviceName,
      });
      template.hasResourceProperties("AWS::ECR::Repository", {
        RepositoryName: serviceName,
      });
      template.hasResourceProperties("AWS::ECS::TaskDefinition", {
        Family: serviceName,
        NetworkMode: "awsvpc",
        RequiresCompatibilities: ["FARGATE"],
        Volumes: Match.absent(),
        ContainerDefinitions: [
          Match.objectLike({
            EntryPoint: Match.absent(),
            PortMappings: [
              { ContainerPort: API_CONTAINER_PORT, Protocol: "tcp" },
            ],
          }),
        ],
      });
      template.hasResourceProperties("AWS::ECS::Service", {
        LaunchType: "FARGATE",
        ServiceName: serviceName,
        NetworkConfiguration: {
          AwsvpcConfiguration: Match.objectLike({ AssignPublicIp: "DISABLED" }),
        },
      });
    });

    it("fronts the service with an internal ALB targeting the health endpoint", () => {
      const template = synthesize(environmentName);
      template.hasResourceProperties(
        "AWS::ElasticLoadBalancingV2::LoadBalancer",
        {
          Name: serviceName,
          Scheme: "internal",
          Type: "application",
          LoadBalancerAttributes: Match.arrayWith([
            {
              Key: "deletion_protection.enabled",
              Value: "true",
            },
          ]),
        },
      );
      template.hasResourceProperties(
        "AWS::ElasticLoadBalancingV2::Listener",
        {
          Port: 443,
          Protocol: "HTTPS",
          Certificates: Match.arrayWith([
            Match.objectLike({
              CertificateArn: getDeploymentConfig(environmentName)
                .albCertificateArn,
            }),
          ]),
        },
      );
      template.hasResourceProperties(
        "AWS::ElasticLoadBalancingV2::TargetGroup",
        {
          HealthCheckPath: API_HEALTH_CHECK_PATH,
          Port: API_CONTAINER_PORT,
          Protocol: "HTTP",
          TargetType: "ip",
        },
      );
    });

    it("keeps every ingress rule off the public internet", () => {
      const template = synthesize(environmentName);

      const inlineRules = Object.values(
        template.findResources("AWS::EC2::SecurityGroup"),
      ).flatMap(
        (group) =>
          (group.Properties?.SecurityGroupIngress as Array<
            Record<string, unknown>
          >) ?? [],
      );
      const standaloneRules = Object.values(
        template.findResources("AWS::EC2::SecurityGroupIngress"),
      ).map((rule) => rule.Properties as Record<string, unknown>);

      expect(inlineRules.length).toBeGreaterThan(0);
      for (const rule of [...inlineRules, ...standaloneRules]) {
        expect(rule).not.toHaveProperty("CidrIp", "0.0.0.0/0");
        expect(rule).not.toHaveProperty("CidrIpv6", "::/0");
      }
    });

    it("allows ALB traffic to the application tier on the container port only", () => {
      const template = synthesize(environmentName);

      template.hasResourceProperties("AWS::EC2::SecurityGroupIngress", {
        FromPort: API_CONTAINER_PORT,
        IpProtocol: "tcp",
        ToPort: API_CONTAINER_PORT,
      });
      template.hasResourceProperties("AWS::EC2::SecurityGroupEgress", {
        FromPort: API_CONTAINER_PORT,
        IpProtocol: "tcp",
        ToPort: API_CONTAINER_PORT,
      });
    });

    it("passes the database, Bedrock and manifest contract to the API container", () => {
      const template = synthesize(environmentName);
      const environment = apiContainerEnvironment(template, serviceName);

      expect(environment.DOCUMENTS_BUCKET).toBe(
        `aisuite-${environmentName}-contract-rag`,
      );
      expect(environment.PIPELINE_TEMP_BUCKET).toBe(
        `aisuite-${environmentName}-llm-pipeline-temp`,
      );
      expect(environment.POST_PROCESSING_BUCKET).toBeUndefined();
      expect(environment.PIPELINE_CODE_BUCKET).toBeUndefined();
      expect(environment.DB_SECRET_ARN).toBeDefined();
      expect(environment.INGEST_STATE_MACHINE_ARN).toBeDefined();
      expect(environment.BEDROCK_MODEL_ID).toBe("us.amazon.nova-2-lite-v1:0");
      expect(environment.BEDROCK_EMBED_MODEL_ID).toBe("us.cohere.embed-v4:0");
      expect(environment.AWS_REGION).toBe("us-east-1");
      expect(environment.AWS_DEFAULT_REGION).toBe("us-east-1");
    });

    it("defines a Fargate requirement review task the workflow configures per run", () => {
      const template = synthesize(environmentName);
      const family = `aisuite-${environmentName}-requirement-review`;

      template.hasResourceProperties("AWS::ECS::TaskDefinition", {
        Family: family,
        RequiresCompatibilities: ["FARGATE"],
        Volumes: Match.absent(),
        ContainerDefinitions: [
          Match.objectLike({
            Command: ["python", "-m", "search.manifest_review"],
            EntryPoint: Match.absent(),
            LinuxParameters: Match.absent(),
            Name: REVIEW_CONTAINER_NAME,
          }),
        ],
      });

      const environment = apiContainerEnvironment(template, family);
      expect(environment.PIPELINE_TEMP_BUCKET).toBe(
        `aisuite-${environmentName}-llm-pipeline-temp`,
      );
      expect(environment.DB_SECRET_ARN).toBeDefined();
      expect(environment.REVIEW_CONCURRENCY).toBeDefined();
      expect(environment.REQUEST_KEY).toBeUndefined();
      expect(environment.EMBEDDINGS_TABLE_NAME).toBeUndefined();
      expect(environment.DOCUMENTS_BUCKET).toBeUndefined();
    });

    it("exposes the compute output contract", () => {
      const template = synthesize(environmentName);

      for (const outputName of EXPECTED_OUTPUTS) {
        template.hasOutput(outputName, {});
      }
    });
  },
);
