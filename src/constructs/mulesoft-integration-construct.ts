import * as cdk from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as actions from "aws-cdk-lib/aws-cloudwatch-actions";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kms from "aws-cdk-lib/aws-kms";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import * as sns from "aws-cdk-lib/aws-sns";
import * as subscriptions from "aws-cdk-lib/aws-sns-subscriptions";
import * as sqs from "aws-cdk-lib/aws-sqs";
import { Construct } from "constructs";

import type { DeploymentConfig } from "../deployment-config";

const RESOURCE_PREFIX = "macsuite-aisuite";
const MULESOFT_USER_DEFAULT = "mule_aws_si_suite_iam_user";
const KMS_ADMIN_ROLE_DEFAULT = "ct-ado-aisuite-application-admin";
const KMS_USER_ROLE_NAMES = [
  "ct-ado-aisuite-developer-admin",
  "ct-ado-aisuite-manager",
  "ct-ado-cmcs-managers",
  "ct-ado-macpro-application-admin",
  "ct-ado-macpro-developer-admin",
] as const;
const KMS_CI_ROLE_NAME = "cms-cloud-devops-ci-access-role";

export interface MuleSoftIntegrationConstructProps {
  deploymentConfig: DeploymentConfig;
}

export class MuleSoftIntegrationConstruct extends Construct {
  public readonly alertTopic: sns.Topic;
  public readonly credentialsSecret: secretsmanager.ISecret;
  public readonly deadLetterQueue: sqs.Queue;
  public readonly generalKey: kms.Key;
  public readonly notificationQueue: sqs.Queue;
  public readonly snsKey: kms.Key;

  public constructor(
    scope: Construct,
    id: string,
    props: MuleSoftIntegrationConstructProps,
  ) {
    super(scope, id);

    const { name, muleSoftAlertSubscriptionEndpoint, muleSoftUserName } =
      props.deploymentConfig;
    const prefix = `${RESOURCE_PREFIX}-${name}-mulesoft`;
    const retentionPolicy = cdk.RemovalPolicy.RETAIN;
    const userName = muleSoftUserName ?? MULESOFT_USER_DEFAULT;
    const muleSoftUser = iam.User.fromUserName(
      this,
      "MuleSoftUser",
      userName,
    );
    const adminRole = iam.Role.fromRoleName(
      this,
      "KeyAdminRole",
      KMS_ADMIN_ROLE_DEFAULT,
    );
    const keyUsers = KMS_USER_ROLE_NAMES.map((roleName) =>
      iam.Role.fromRoleName(this, `${roleName}KeyUser`, roleName),
    );
    const ciRole = iam.Role.fromRoleName(
      this,
      "KmsCiRole",
      KMS_CI_ROLE_NAME,
    );

    this.generalKey = this.createKey(
      "GeneralKey",
      `${prefix}-cmk`,
      "General-purpose encryption for AISuite resources.",
      adminRole,
      muleSoftUser,
      keyUsers,
      ciRole,
    );
    this.snsKey = this.createKey(
      "SnsKey",
      `${prefix}-sns-cmk`,
      "Encryption for AISuite MuleSoft SNS alert topics.",
      adminRole,
      muleSoftUser,
      keyUsers,
      ciRole,
    );

    this.deadLetterQueue = new sqs.Queue(this, "DeadLetterQueue", {
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      queueName: `${RESOURCE_PREFIX}-${name}-mulesoft-sqs-dlq`,
      receiveMessageWaitTime: cdk.Duration.seconds(20),
      removalPolicy: retentionPolicy,
      retentionPeriod: cdk.Duration.days(14),
      visibilityTimeout: cdk.Duration.minutes(5),
    });

    this.notificationQueue = new sqs.Queue(this, "NotificationQueue", {
      deadLetterQueue: {
        maxReceiveCount: 3,
        queue: this.deadLetterQueue,
      },
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      queueName: `${RESOURCE_PREFIX}-${name}-mulesoft-sqs-queue`,
      receiveMessageWaitTime: cdk.Duration.seconds(20),
      removalPolicy: retentionPolicy,
      retentionPeriod: cdk.Duration.days(4),
      visibilityTimeout: cdk.Duration.minutes(5),
    });

    const queuePolicy = new iam.PolicyDocument({
      statements: [
        new iam.PolicyStatement({
          actions: [
            "sqs:ChangeMessageVisibility",
            "sqs:DeleteMessage",
            "sqs:GetQueueAttributes",
            "sqs:GetQueueUrl",
            "sqs:ReceiveMessage",
          ],
          effect: iam.Effect.ALLOW,
          resources: [
            this.notificationQueue.queueArn,
            this.deadLetterQueue.queueArn,
          ],
        }),
      ],
    });
    new iam.CfnUserPolicy(this, "MuleSoftQueuePolicy", {
      policyDocument: queuePolicy,
      policyName: `${prefix}-consume`,
      userName,
    });

    const accessKey = new iam.CfnAccessKey(this, "MuleSoftAccessKey", {
      userName,
    });
    const credentialsSecret = new secretsmanager.CfnSecret(
      this,
      "MuleSoftCredentialsSecret",
      {
        description: "MuleSoft SQS IAM access credentials.",
        name: `/mulesoft/${name}/sqs-iam-user-credentials`,
        secretString: cdk.Stack.of(this).toJsonString({
          AccessKeyId: accessKey.ref,
          SecretAccessKey: accessKey.attrSecretAccessKey,
        }),
      },
    );
    credentialsSecret.applyRemovalPolicy(retentionPolicy);
    this.credentialsSecret =
      secretsmanager.Secret.fromSecretCompleteArn(
        this,
        "MuleSoftCredentialsSecretReference",
        credentialsSecret.attrId,
      );

    this.alertTopic = new sns.Topic(this, "AlertTopic", {
      displayName: `MuleSoft SQS DLQ Alert [${name}]`,
      enforceSSL: true,
      masterKey: this.snsKey,
      topicName: `${RESOURCE_PREFIX}-${name}-mulesoft-sqs-dlq-alerts`,
    });
    this.addAlertPublishPolicy(this.alertTopic);
    this.snsKey.addToResourcePolicy(
      new iam.PolicyStatement({
        actions: ["kms:Decrypt", "kms:GenerateDataKey*"],
        principals: [new iam.ServicePrincipal("cloudwatch.amazonaws.com")],
        resources: ["*"],
      }),
    );

    if (muleSoftAlertSubscriptionEndpoint) {
      this.alertTopic.addSubscription(
        new subscriptions.EmailSubscription(
          muleSoftAlertSubscriptionEndpoint,
        ),
      );
    }

    this.addAlarms(name);
  }

  private createKey(
    id: string,
    aliasName: string,
    description: string,
    adminRole: iam.IRole,
    muleSoftUser: iam.IUser,
    keyUsers: iam.IRole[],
    ciRole: iam.IRole,
  ): kms.Key {
    const keyPolicy = new iam.PolicyDocument({
      statements: [
        new iam.PolicyStatement({
          actions: ["kms:*"],
          principals: [new iam.AccountRootPrincipal()],
          resources: ["*"],
        }),
        new iam.PolicyStatement({
          actions: [
            "kms:CancelKeyDeletion",
            "kms:Create*",
            "kms:Delete*",
            "kms:Describe*",
            "kms:Disable*",
            "kms:Enable*",
            "kms:Get*",
            "kms:List*",
            "kms:Put*",
            "kms:Revoke*",
            "kms:ScheduleKeyDeletion",
            "kms:TagResource",
            "kms:UntagResource",
            "kms:Update*",
          ],
          principals: [adminRole],
          resources: ["*"],
        }),
        new iam.PolicyStatement({
          actions: [
            "kms:Decrypt",
            "kms:DescribeKey",
            "kms:Encrypt",
            "kms:GenerateDataKey*",
            "kms:ReEncrypt*",
          ],
          principals: [muleSoftUser, ...keyUsers],
          resources: ["*"],
        }),
        new iam.PolicyStatement({
          actions: [
            "kms:CreateGrant",
            "kms:ListGrants",
            "kms:RevokeGrant",
          ],
          conditions: {
            Bool: {
              "kms:GrantIsForAWSResource": "true",
            },
          },
          principals: [ciRole],
          resources: ["*"],
        }),
        new iam.PolicyStatement({
          actions: ["kms:Decrypt", "kms:GenerateDataKey"],
          principals: [
            new iam.ServicePrincipal("sns.amazonaws.com"),
            new iam.ServicePrincipal("s3.amazonaws.com"),
          ],
          resources: ["*"],
        }),
      ],
    });
    const key = new kms.Key(this, id, {
      alias: `alias/${aliasName}`,
      description,
      enableKeyRotation: true,
      pendingWindow: cdk.Duration.days(30),
      policy: keyPolicy,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    return key;
  }

  private addAlertPublishPolicy(topic: sns.Topic): void {
    const stack = cdk.Stack.of(this);
    topic.addToResourcePolicy(
      new iam.PolicyStatement({
        actions: ["sns:Publish"],
        conditions: {
          StringEquals: {
            "aws:SourceAccount": stack.account,
          },
        },
        principals: [
          new iam.ServicePrincipal("cloudwatch.amazonaws.com"),
          new iam.ServicePrincipal("events.amazonaws.com"),
          new iam.ServicePrincipal("s3.amazonaws.com"),
        ],
        resources: [topic.topicArn],
      }),
    );
  }

  private addAlarms(environmentName: string): void {
    const snsAction = new actions.SnsAction(this.alertTopic);
    const alarms = [
      {
        alarmName: `${RESOURCE_PREFIX}-${environmentName}-DLQ-MessagesVisible`,
        description:
          "A manifest notification reached the MuleSoft dead-letter queue.",
        metric: this.deadLetterQueue.metricApproximateNumberOfMessagesVisible({
          period: cdk.Duration.minutes(1),
          statistic: cloudwatch.Stats.MAXIMUM,
        }),
        evaluationPeriods: 1,
        threshold: 1,
      },
      {
        alarmName: `${RESOURCE_PREFIX}-${environmentName}-Mulesoft-DLQ-MessageAge`,
        description:
          "The oldest MuleSoft dead-letter queue message needs attention.",
        metric: this.deadLetterQueue.metricApproximateAgeOfOldestMessage({
          period: cdk.Duration.minutes(1),
          statistic: cloudwatch.Stats.MAXIMUM,
        }),
        evaluationPeriods: 1,
        threshold: 300,
      },
      {
        alarmName: `${RESOURCE_PREFIX}-${environmentName}-MainQueue-Backlog`,
        description:
          "The MuleSoft notification queue backlog is growing.",
        metric:
          this.notificationQueue.metricApproximateNumberOfMessagesVisible({
            period: cdk.Duration.minutes(5),
            statistic: cloudwatch.Stats.MAXIMUM,
          }),
        evaluationPeriods: 3,
        threshold: 1000,
      },
      {
        alarmName: `${RESOURCE_PREFIX}-${environmentName}-MainQueue-MessageAge`,
        description:
          "The MuleSoft notification queue is not being consumed promptly.",
        metric: this.notificationQueue.metricApproximateAgeOfOldestMessage({
          period: cdk.Duration.minutes(1),
          statistic: cloudwatch.Stats.MAXIMUM,
        }),
        evaluationPeriods: 2,
        threshold: 300,
      },
    ];

    for (const alarmDefinition of alarms) {
      const alarm = new cloudwatch.Alarm(
        this,
        alarmDefinition.alarmName,
        {
          alarmDescription: alarmDefinition.description,
          alarmName: alarmDefinition.alarmName,
          comparisonOperator:
            cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
          evaluationPeriods: alarmDefinition.evaluationPeriods,
          metric: alarmDefinition.metric,
          threshold: alarmDefinition.threshold,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        },
      );
      alarm.addAlarmAction(snsAction);
      alarm.addOkAction(snsAction);
    }
  }
}
