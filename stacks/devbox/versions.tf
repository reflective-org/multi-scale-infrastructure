terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.53.0, < 7.0.0"
    }
    # Packages the Lambda code (lambda.tf) at plan time; no build step.
    archive = {
      source  = "hashicorp/archive"
      version = ">= 2.7.0, < 3.0.0"
    }
  }

  # Remote state in S3, with S3-native locking (use_lockfile; no DynamoDB table).
  # The bucket and its region aren't committed: copy backend.hcl.example to
  # backend.hcl (git-ignored), fill them in, and run
  # `tofu init -backend-config=backend.hcl`. Never commit state.
  #
  # State holds no secrets and no scientist data: the Slack secret's value is
  # set outside OpenTofu, and session instances and home volumes are created by
  # the worker Lambda, never by this stack.
  backend "s3" {
    key          = "multi-scale/devbox/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }
}
