"""The forms of the secret backends: the rarely needed fields sit in the group ``advanced``, a field that depends on another shows only when it applies; keys and
their order do not change.  Port of the Node secrets-backend-field-groups tests."""

from __future__ import annotations

from qodalis_server_secrets_aws import aws_setting_definitions
from qodalis_server_secrets_azure import azure_setting_definitions
from qodalis_server_secrets_hashicorp import hashicorp_setting_definitions
from qodalis_server_abstractions.config import qd_config_condition_holds


def advanced_of(settings):
    return sorted(s.key for s in settings if s.group == "advanced")


def shows(settings, key, values):
    when = next(s for s in settings if s.key == key).visible_when
    return qd_config_condition_holds(when, lambda k: values.get(k)) if when else True


class TestTheFieldGroupsOfTheSecretBackends:
    def test_hashicorp_namespace_approle_mount_ca_cert_skip_tls_verify_and_path_prefix_are_advanced_the_rest_is_not(self):
        s = hashicorp_setting_definitions()
        assert [f.key for f in s] == ["address", "namespace", "mountPath", "kvVersion", "pathPrefix", "auth", "token", "roleId", "secretId", "approleMount", "caCert", "skipTlsVerify"]
        assert advanced_of(s) == ["approleMount", "caCert", "namespace", "pathPrefix", "skipTlsVerify"]
        assert all(f.group is None for f in s if f.validation and f.validation.required)
        assert shows(s, "token", {"auth": "token"}) is True
        assert shows(s, "token", {"auth": "approle"}) is False
        assert shows(s, "roleId", {"auth": "approle"}) is True

    def test_aws_session_token_endpoint_and_name_prefix_are_advanced_the_keys_hide_when_the_servers_credentials_are_used(self):
        s = aws_setting_definitions()
        assert [f.key for f in s] == ["region", "accessKeyId", "useServerCredentials", "secretAccessKey", "sessionToken", "namePrefix", "endpoint"]
        assert advanced_of(s) == ["endpoint", "namePrefix", "sessionToken"]
        for key in ("accessKeyId", "secretAccessKey"):
            assert shows(s, key, {"useServerCredentials": True}) is False, key
            assert shows(s, key, {"useServerCredentials": False}) is True, key
            assert shows(s, key, {}) is True, f"{key} with the switch unset"
        assert shows(s, "region", {"useServerCredentials": True}) is True
        assert shows(s, "useServerCredentials", {}) is True

    def test_azure_authority_host_scope_and_separator_are_advanced(self):
        s = azure_setting_definitions()
        assert [f.key for f in s] == ["vaultUrl", "tenantId", "clientId", "clientSecret", "separator", "authorityHost", "scope"]
        assert advanced_of(s) == ["authorityHost", "scope", "separator"]
