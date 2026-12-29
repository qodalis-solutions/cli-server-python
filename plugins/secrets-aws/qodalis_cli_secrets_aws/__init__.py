"""Qodalis CLI secrets-aws plugin: AWS Secrets Manager as an external backend of the secrets vault (SigV4 by hand, no SDK)."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "☁️"

from .aws import AWS_BACKEND_ID, aws_secrets_backend, aws_setting_definitions, sign_v4

__all__ = ["AWS_BACKEND_ID", "aws_secrets_backend", "aws_setting_definitions", "sign_v4"]
