"""Slack-driven on-demand GPU dev boxes (stacks/devbox).

Two Lambda entry points share this package:

- ``devbox.ingress.handler``: the public Function URL. Verifies Slack's
  signature, answers within Slack's 3-second limit, and hands the work to the
  worker asynchronously.
- ``devbox.worker.handler``: slash commands and button clicks forwarded by
  ingress, EC2 instance state-change events, and the scheduled tick.

Standard library plus the Lambda runtime's boto3 only: no build step.
"""
