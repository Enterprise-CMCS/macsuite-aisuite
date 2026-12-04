import * as cdk from "aws-cdk-lib";
import { InventoryStack } from "../src/inventory-stack";

const app = new cdk.App();
new InventoryStack(app, "aisuite-account-inventory");
