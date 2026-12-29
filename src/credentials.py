"""Read the ZwiftPower login from AWS Systems Manager Parameter Store."""

import json
import os

from src.aws_clients import get_ssm_client


def get_zwiftpower_credentials() -> tuple[str, str]:
    """
    Get the ZwiftPower username and password.

    They are stored together, as JSON in one encrypted parameter.

    Raises:
        ValueError: If the parameter is not configured, or has no login in it
    """
    name = os.environ.get("ZWIFTPOWER_LOGIN_PARAMETER", "")
    if not name:
        raise ValueError("ZWIFTPOWER_LOGIN_PARAMETER not configured")

    response = get_ssm_client().get_parameter(Name=name, WithDecryption=True)
    try:
        login = json.loads(response["Parameter"].get("Value", ""))
        username, password = str(login["username"]), str(login["password"])
    except (KeyError, TypeError, ValueError):
        # Do not chain the error, because it could show the password in the logs
        raise ValueError(f"No username and password in {name}") from None
    return username, password
