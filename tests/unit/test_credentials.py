"""Tests for saving and reading the ZwiftPower login."""

from collections.abc import Iterator

import boto3
import pytest
from botocore.exceptions import ClientError, NoCredentialsError
from moto import mock_aws

import scripts.aws_setup as aws_setup
from src.aws_clients import get_ssm_client
from src.credentials import get_zwiftpower_credentials

NAME = aws_setup.LOGIN_PARAMETER
USERNAME, PASSWORD = "rider@example.com", 'pass "word" \\ £1'


@pytest.fixture(autouse=True)
def _aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in {
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_DEFAULT_REGION": aws_setup.REGION,
        "ZWIFTPOWER_LOGIN_PARAMETER": NAME,
    }.items():
        monkeypatch.setenv(name, value)
    get_ssm_client.cache_clear()
    with mock_aws():
        yield
    get_ssm_client.cache_clear()


def _save(monkeypatch: pytest.MonkeyPatch, password: str) -> bool:
    monkeypatch.setattr(aws_setup.getpass, "getpass", lambda _: password)
    return aws_setup.save_login(USERNAME)


def test_saved_login_can_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _save(monkeypatch, "first")
    assert _save(monkeypatch, PASSWORD)
    assert get_zwiftpower_credentials() == (USERNAME, PASSWORD)


def test_login_is_encrypted_with_no_charge(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert _save(monkeypatch, PASSWORD)
    ssm = boto3.client("ssm", region_name=aws_setup.REGION)
    (details,) = ssm.describe_parameters()["Parameters"]
    assert (details.get("Type"), details.get("Tier")) == ("SecureString", "Standard")
    assert PASSWORD not in ssm.get_parameter(Name=NAME)["Parameter"].get("Value", "")
    assert PASSWORD not in caplog.text


def test_blank_password_is_not_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _save(monkeypatch, PASSWORD)
    assert not _save(monkeypatch, "")
    assert get_zwiftpower_credentials() == (USERNAME, PASSWORD)


def test_aws_sign_in_is_checked_before_asking_for_the_password(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(*_: object, **__: object) -> None:
        raise NoCredentialsError

    monkeypatch.setattr(aws_setup.boto3, "client", fail)
    monkeypatch.setattr(aws_setup.getpass, "getpass", lambda _: pytest.fail("asked"))
    assert not aws_setup.save_login(USERNAME)
    assert "AWS sign-in failed: Unable to locate credentials" in caplog.text


def test_missing_login_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ClientError, match="ParameterNotFound"):
        get_zwiftpower_credentials()
    monkeypatch.delenv("ZWIFTPOWER_LOGIN_PARAMETER")
    with pytest.raises(ValueError, match="not configured"):
        get_zwiftpower_credentials()


@pytest.mark.parametrize("value", ["hunter2", '"hunter2"', '{"password": "hunter2"}'])
def test_unusable_login_does_not_show_the_password(value: str) -> None:
    get_ssm_client().put_parameter(Name=NAME, Value=value, Type="SecureString")
    with pytest.raises(ValueError, match="No username and password") as error:
        get_zwiftpower_credentials()
    assert "hunter2" not in str(error.value)
    assert error.value.__suppress_context__
