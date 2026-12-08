import * as cdk from "aws-cdk-lib";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";

import { APPLICATION_NAME, type DeploymentConfig } from "../deployment-config";

export const BUCKET_RETENTION_DAYS = {
  data: 730,
  code: 3650,
  temp: 90,
} as const;
const NONCURRENT_VERSION_RETENTION_DAYS = 90;
const INCOMPLETE_MULTIPART_UPLOAD_DAYS = 7;

export interface StorageConstructProps {
  deploymentConfig: DeploymentConfig;
}

export class StorageConstruct extends Construct {
  public readonly buckets: s3.Bucket[];
  public readonly documentsBucket: s3.Bucket;
  public readonly postProcessingBucket: s3.Bucket;
  public readonly pipelineCodeBucket: s3.Bucket;
  public readonly pipelineTempBucket: s3.Bucket;
  private readonly deploymentConfig: DeploymentConfig;
  private readonly accessLogsBucket: s3.IBucket;

  public constructor(
    scope: Construct,
    id: string,
    props: StorageConstructProps,
  ) {
    super(scope, id);

    this.deploymentConfig = props.deploymentConfig;
    const { name, protectedEnvironment } = props.deploymentConfig;

    // Import the central access-logs bucket once and reuse it for all buckets
    this.accessLogsBucket = s3.Bucket.fromBucketName(
      this,
      `CentralAccessLogsBucket`,
      this.deploymentConfig.accessLogsBucketName,
    );
    // Note: access-logs bucket is managed externally; do not modify its policy here.

    this.documentsBucket = this.createBucket(
      "DocumentsBucket",
      `${APPLICATION_NAME}-${name}-contract-rag`,
      protectedEnvironment,
      BUCKET_RETENTION_DAYS.data,
    );
    this.postProcessingBucket = this.createBucket(
      "PostProcessingBucket",
      `${APPLICATION_NAME}-${name}-contract-rag-post-processing`,
      protectedEnvironment,
      BUCKET_RETENTION_DAYS.data,
    );
    this.pipelineCodeBucket = this.createBucket(
      "PipelineCodeBucket",
      `${APPLICATION_NAME}-${name}-llm-pipeline-code`,
      protectedEnvironment,
      BUCKET_RETENTION_DAYS.code,
    );
    this.pipelineTempBucket = this.createBucket(
      "PipelineTempBucket",
      `${APPLICATION_NAME}-${name}-llm-pipeline-temp`,
      protectedEnvironment,
      BUCKET_RETENTION_DAYS.temp,
    );

    this.buckets = [
      this.documentsBucket,
      this.postProcessingBucket,
      this.pipelineCodeBucket,
      this.pipelineTempBucket,
    ];
  }

  private createBucket(
    id: string,
    bucketName: string,
    protectedEnvironment: boolean,
    retentionDays: number,
  ): s3.Bucket {
    // Reference the central access-logs bucket (assumed to already exist).
    const accessLogsBucket = this.accessLogsBucket;

    return new s3.Bucket(this, id, {
      autoDeleteObjects: !protectedEnvironment,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      bucketName,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      lifecycleRules: [
        {
          id: "retention",
          enabled: true,
          expiration: cdk.Duration.days(retentionDays),
          noncurrentVersionExpiration: cdk.Duration.days(
            NONCURRENT_VERSION_RETENTION_DAYS,
          ),
          abortIncompleteMultipartUploadAfter: cdk.Duration.days(
            INCOMPLETE_MULTIPART_UPLOAD_DAYS,
          ),
        },
        // S3 rejects ExpiredObjectDeleteMarker combined with expiration days in one rule.
        { id: "expired-delete-markers", enabled: true, expiredObjectDeleteMarker: true },
      ],
      removalPolicy: protectedEnvironment
        ? cdk.RemovalPolicy.RETAIN
        : cdk.RemovalPolicy.DESTROY,
      versioned: true,
      serverAccessLogsBucket: accessLogsBucket,
      serverAccessLogsPrefix: `${bucketName}/`,
    });
  }
}
