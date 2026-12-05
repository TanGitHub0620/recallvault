from pathlib import Path
import json

import pytest
from pydantic import ValidationError

from recallvault.config import AppConfig, apply_config_patch, load_config, masked_config_dict, save_config
from recallvault.models import PageType
from recallvault.security import SecretDetectedError, assert_no_secrets, resolve_safe_wiki_path, scan_secrets, validate_page_id


@pytest.mark.parametrize("credential", [
    "-----BEGIN " + "RSA PRIVATE KEY-----\nnot-a-real-private-key\n-----END " + "RSA PRIVATE KEY-----",
    "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nnot-a-real-key\n-----END " + "OPENSSH PRIVATE KEY-----",
    "sk-" + "aB3cD4eF5gH6iJ7kL8mN9pQ0",
    "sk-proj-" + "aB3cD4eF5gH6iJ7kL8mN9pQ0",
    "sk-ant-api03-" + "aB3cD4eF5gH6iJ7kL8mN9pQ0",
    "AIza" + "aB3cD4eF5gH6iJ7kL8mN9pQ0abcdefghijklm",
    *(prefix + "aB3cD4eF5gH6iJ7kL8mN9pQ0" for prefix in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_")),
    "AKIA" + "A1B2C3D4E5F6G7H8",
    "LTAI" + "aB3cD4eF5gH6iJ7kL8mN9pQ0",
    "AKID" + "aB3cD4eF5gH6iJ7kL8mN9pQ0",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlbm90cmVhbA",
    "eyJhbGciOiJIUzI1NiJ9.e30.c2lnbmF0dXJlbm90cmVhbA",
    "Authorization: Bearer not-a-real-bearer-value",
    *(scheme + "://alice:example-password@localhost/db" for scheme in ("postgres", "postgresql", "mysql", "mongodb", "mongodb+srv", "redis", "rediss", "amqp", "amqps")),
    "redis://:example-password@localhost/0",
])
def test_hard_credentials_never_bypassed(credential):
    findings = scan_secrets("intro\n" + credential)
    assert findings and all(item.severity == "hard" for item in findings)
    assert all(item.line == 2 and credential not in item.preview for item in findings)
    assert credential not in repr(findings)
    for confirm in (False, True):
        with pytest.raises(SecretDetectedError) as error:
            assert_no_secrets(credential, confirm_no_secret=confirm)
        assert credential not in str(error.value)
        assert "example-password" not in str(error.value)


@pytest.mark.parametrize("text", [
    'password = "possibly-sensitive"', "secret: a-local-value", "api_key='abc1234567'",
    '"token": "abc123456789"', "PASSWORD=local-value", "access_token = local-value",
])
def test_soft_credentials_require_confirmation(text):
    findings = scan_secrets(text)
    assert len(findings) == 1 and findings[0].severity == "soft"
    with pytest.raises(SecretDetectedError):
        assert_no_secrets(text)
    assert_no_secrets(text, confirm_no_secret=True)


@pytest.mark.parametrize("placeholder", ["<REDACTED>", "YOUR_API_KEY", "example", "changeme", "***", "**********", "${API_KEY}", "<your-key>", "", "null"])
def test_soft_placeholder_is_safe(placeholder):
    assert scan_secrets(f'api_key = "{placeholder}"') == []


def test_prose_and_passwordless_connections_are_safe():
    assert_no_secrets("Discuss the password policy and the token budget. postgres://alice@localhost/db")


@pytest.mark.parametrize("identifier", ["myservice.v2.controller", "packages.v1.recallvault", "org.example.component", "python3.13"])
def test_dotted_technical_identifiers_are_not_jwt(identifier):
    assert scan_secrets(identifier) == []


@pytest.mark.parametrize("page_id", [
    "../escape", "projects/../escape", "projects/a..b", "/projects/x", r"projects\x", "projects/a/b",
    "project/x", "unknown/x", "projects/", "projects/a.", "projects/a ", "projects/.hidden/evil",
    "projects/a:b", "projects/a*b", "projects/a?b", 'projects/a"b', "projects/a<b", "projects/a>b", "projects/a|b",
    "projects/CON", "projects/con.txt", "projects/PRN", "projects/AUX", "projects/NUL",
    *(f"projects/{prefix}{i}" for prefix in ("COM", "LPT") for i in range(1, 10)),
    "C:/evil", "projects/a\x00b", "projects/a\nb", "projects/ ",
])
def test_reject_unsafe_page_ids(page_id, tmp_path):
    with pytest.raises(ValueError):
        validate_page_id(page_id)
    with pytest.raises(ValueError):
        resolve_safe_wiki_path(tmp_path, page_id)


@pytest.mark.parametrize("page_type", list(PageType))
def test_safe_page_id_and_expected_type(page_type, tmp_path):
    page_id = f"{page_type}s/中文-slug_2"
    assert validate_page_id(page_id, page_type) == page_id
    result = resolve_safe_wiki_path(tmp_path, page_id)
    assert result.is_relative_to((tmp_path / "wiki").resolve())
    with pytest.raises(ValueError):
        validate_page_id(page_id, "incidents" if page_type != PageType.incident else "projects")


def test_resolved_wiki_symlink_cannot_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    wiki = tmp_path / "vault/wiki"
    wiki.mkdir(parents=True)
    try:
        (wiki / "projects").symlink_to(outside, target_is_directory=True)
    except OSError:
        import os
        if os.name != "nt":
            raise
        import _winapi
        _winapi.CreateJunction(str(outside), str(wiki / "projects"))
    with pytest.raises(ValueError, match="escapes"):
        resolve_safe_wiki_path(tmp_path / "vault", "projects/escape")


def test_config_defaults_and_isolated_path_precedence(tmp_path, monkeypatch):
    environment = tmp_path / "environment.yaml"
    explicit = tmp_path / "explicit.yaml"
    monkeypatch.setenv("RECALLVAULT_CONFIG", str(environment))
    config = load_config()
    assert not environment.exists()
    assert config.vault.path == str(Path.home() / "RecallVault")
    assert config.vault.language == "zh"
    assert config.server.port == 18890 and config.server.host == "127.0.0.1"
    assert config.git.enabled and config.git.auto_commit and not config.git.auto_sync
    assert config.models.embedding.dimensions == 0 and config.models.reranker.provider == "cohere"
    assert config.retrieval.model_dump() == dict(top_k=8, fts_weight=1.0, vec_weight=1.0, min_score=0.05, relative_cutoff=0.35, max_activities_ratio=0.35)
    assert config.consolidation.remind_after_days == 14 and config.consolidation.remind_inbox_count == 5
    config.server.port = 19999
    save_config(config)
    save_config(AppConfig(), explicit)
    assert load_config().server.port == 19999
    assert load_config(explicit).server.port == 18890
    assert b"\r" not in environment.read_bytes() and not environment.read_bytes().startswith(b"\xef\xbb\xbf")


def test_config_secrets_masked_in_representations_and_preserved_in_patches(tmp_path):
    raw = "local-config-secret-123456"
    config = AppConfig(models={"embedding": {"api_key": raw}, "reranker": {"api_key": raw}})
    assert raw not in repr(config)
    assert raw not in config.model_dump_json()
    masked = masked_config_dict(config)
    assert masked["models"]["embedding"]["api_key"] == "***"
    assert raw not in json.dumps(masked)
    for value in ("", " ", None, "***", "**********", "loc***3456", "<REDACTED>"):
        updated = apply_config_patch(config, {"models": {"embedding": {"api_key": value}}, "server": {"port": 19999}})
        assert updated.models.embedding.api_key.get_secret_value() == raw
        assert updated.server.port == 19999
    assert config.server.port == 18890
    changed = apply_config_patch(config, {"models": {"embedding": {"api_key": "replacement-value"}}})
    assert changed.models.embedding.api_key.get_secret_value() == "replacement-value"
    path = save_config(config, tmp_path / "config.yaml")
    assert load_config(path).models.embedding.api_key.get_secret_value() == raw
    with pytest.raises(ValidationError):
        apply_config_patch(config, {"server": {"port": 70000}})
    with pytest.raises(ValidationError):
        apply_config_patch(config, {"typo": 1})


def test_empty_config_and_invalid_yaml_shape(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("", encoding="utf-8")
    assert load_config(path) == AppConfig()
    path.write_text("- not-a-mapping\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_config(path)


@pytest.mark.parametrize("credential", [
    "-----BEGIN " + "PRIVATE KEY-----\nsynthetic material\n-----END " + "PRIVATE KEY-----",
    "-----BEGIN " + "RSA PRIVATE KEY-----\ntruncated synthetic material",
    "sk-proj-" + "aB3cD4" * 8, "AIza" + "aB3cD4" * 8,
    "ghp_" + "aB3cD4" * 8, "github_pat_" + "aB3cD4" * 8,
    "AKIA" + "A1B2C3D4E5F6G7H8", "LTAI" + "aB3cD4" * 8,
    "eyJhbGciOiJIUzI1NiJ9.e30.c2lnbmF0dXJlbm90cmVhbA",
    "Authorization: Bearer synthetic-bearer-value",
    "postgresql://alice:synthetic-password@localhost/db",
    'password = "synthetic-value"', "api_key='synthetic-value'",
    '"token": "synthetic-value"', "access_token=synthetic-value",
])
def test_redaction_is_deterministic_verified_and_idempotent(credential):
    from recallvault.security import redact_secrets
    text = "说明\n" + credential + "\n其余内容"
    redacted, count = redact_secrets(text)
    assert count >= 1 and scan_secrets(redacted) == []
    assert "synthetic-" not in redacted and "aB3cD4" not in redacted
    assert redact_secrets(text) == (redacted, count)
    assert redact_secrets(redacted) == (redacted, 0)
    assert redacted.startswith("说明\n")
    if "truncated synthetic material" not in credential:
        assert redacted.endswith("\n其余内容")
    with pytest.raises(SecretDetectedError):
        assert_no_secrets(credential)


def test_redaction_preserves_assignment_keys_quotes_placeholders_and_bearer_prefix():
    from recallvault.security import redact_secrets
    text = 'api_key = "private-value"; password=\'private-value\'\nTOKEN: private-value\nAuthorization: Bearer private-value\nsecret: <REDACTED>'
    redacted, count = redact_secrets(text)
    assert count == 4
    assert 'api_key = "<REDACTED>"; password=\'<REDACTED>\'' in redacted
    assert "TOKEN: <REDACTED>" in redacted and "Authorization: Bearer <REDACTED>" in redacted
    assert scan_secrets(redacted) == []


def test_redaction_rechecks_overlapping_rules_without_leaking_values():
    from recallvault.security import redact_secrets
    text = 'password="Authorization: Bearer private-value"\nsecret = "api_key=private-value"'
    cleaned, count = redact_secrets(text)
    assert count > 0 and "private-value" not in cleaned and not scan_secrets(cleaned)
