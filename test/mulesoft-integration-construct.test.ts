import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { describe, expect, it } from "vitest";

import { MuleSoftIntegrationConstruct } from "../src/constructs/mulesoft-integration-construct";
import { getDeploymentConfig } from "../src/deployment-config";

function synthesize(
  endpoint?: string,
): Template {
  const deploymentConfig = getDeploymentConfig("dev");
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

  it("creates a MuleSoft access key in Secrets Manager and consumer policy", () => {
    const template = synthesize();

    template.hasResourceProperties("AWS::IAM::AccessKey", {
      UserName: "mule_aws_si_suite_iam_user",
    });
    template.hasResourceProperties("AWS::IAM::UserPolicy", {
      PolicyDocument: {
        Statement: [
          Match.objectLike({
            Action: [
              "sqs:ChangeMessageVisibility",
              "sqs:DeleteMessage",
              "sqs:GetQueueAttributes",
              "sqs:GetQueueUrl",
              "sqs:ReceiveMessage",
            ],
            Effect: "Allow",
            Resource: Match.anyValue(),
          }),
        ],
        Version: "2012-10-17",
      },
    });
    template.hasResourceProperties("AWS::SecretsManager::Secret", {
      Name: "/mulesoft/dev/sqs-iam-user-credentials",
      SecretString: Match.anyValue(),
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
