import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { describe, expect, it } from "vitest";

import { MuleSoftIntegrationConstruct } from "../src/constructs/mulesoft-integration-construct";
import { getDeploymentConfig, type DeploymentEnvironmentName } from "../src/deployment-config";

function synthesize(
  endpoint?: string,
  environment: DeploymentEnvironmentName = "dev",
): Template {
  const deploymentConfig = getDeploymentConfig(environment);
  const app = new cdk.App();
  const stack = new cdk.Stack(app, "MuleSoftIntegrationTestStack", {
    env: deploymentConfig.awsEnvironment,
  });
  new MuleSoftIntegrationConstruct(stack, "MuleSoftIntegration", {
    deploymentConfig: {
      ...deploymentConfig,
      muleSoftAlertSubscriptionEndpoint: endpoint,
      muleSoftUserName: "mule_aws_si_suite_iam_user",
    },
  });
  return Template.fromStack(stack);
}

describe("MuleSoftIntegrationConstruct", () => {
  it("creates retained KMS-encrypted SNS and SQS resources with MuleSoft names", () => {
    const template = synthesize();

    template.resourceCountIs("AWS::KMS::Key", 2);
    template.resourceCountIs("AWS::SQS::Queue", 2);
    template.hasResourceProperties("AWS::SQS::Queue", {
      QueueName: "macsuite-aisuite-dev-mulesoft-sqs-queue",
      ReceiveMessageWaitTimeSeconds: 20,
      RedrivePolicy: Match.objectLike({ maxReceiveCount: 3 }),
      SqsManagedSseEnabled: true,
      VisibilityTimeout: 300,
    });
    template.hasResourceProperties("AWS::SNS::Topic", {
      KmsMasterKeyId: Match.anyValue(),
      TopicName: "macsuite-aisuite-dev-mulesoft-sqs-dlq-alerts",
    });
  });

  it("creates four CloudWatch alarms wired to the alert topic", () => {
    const template = synthesize();

    template.resourceCountIs("AWS::CloudWatch::Alarm", 4);
    template.allResourcesProperties("AWS::CloudWatch::Alarm", {
      AlarmActions: [Match.anyValue()],
      OKActions: [Match.anyValue()],
      TreatMissingData: "notBreaching",
    });
  });

  it.each(["dev", "prod"] as const)("provisions %s credentials without attaching an inline IAM user policy", (environment) => {
    const template = synthesize(undefined, environment);

    template.hasResourceProperties("AWS::IAM::AccessKey", {
      UserName: "mule_aws_si_suite_iam_user",
    });
    template.resourceCountIs("AWS::IAM::UserPolicy", 0);
    for (const policy of Object.values(template.findResources("AWS::IAM::Policy"))) {
      expect(policy.Properties).not.toHaveProperty("Users");
    }
    template.hasResourceProperties("AWS::SecretsManager::Secret", {
      Name: `/mulesoft/${environment}/sqs-iam-user-credentials`,
      SecretString: Match.anyValue(),
    });
  });

  it.each(["qa", "uat"] as const)("copies the dev credentials into the %s secret without creating a key", (environment) => {
    const template = synthesize(undefined, environment);

    template.resourceCountIs("AWS::IAM::AccessKey", 0);
    template.hasResource("AWS::SecretsManager::Secret", {
      DeletionPolicy: "Retain",
      Properties: {
        Name: `/mulesoft/${environment}/sqs-iam-user-credentials`,
        SecretString: "{{resolve:secretsmanager:/mulesoft/dev/sqs-iam-user-credentials:SecretString}}",
      },
    });
  });

  it("adds an email subscription only when an endpoint is configured", () => {
    expect(
      Object.keys(
        synthesize().findResources("AWS::SNS::Subscription"),
      ),
    ).toHaveLength(0);
    synthesize("alerts@example.com").hasResourceProperties(
      "AWS::SNS::Subscription",
      {
        Endpoint: "alerts@example.com",
        Protocol: "email",
      },
    );
  });
});
