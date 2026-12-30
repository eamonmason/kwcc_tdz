#!/usr/bin/env python3
"""Script to set up AWS resources with initial configuration."""

import argparse
import csv
import getpass
import json
import logging
import subprocess
import sys
from pathlib import Path

import boto3

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)

# Default values
DATA_BUCKET = "kwcc-tdz-2026-data-prod"
LOGIN_PARAMETER = "/kwcc-tdz/zwiftpower-login-prod"
SITE_PASSWORD_PARAMETER = "/kwcc-tdz/site-password-prod"
REGION = "eu-west-1"

# Where the rider list can be. The first is the one in the launch checklist
RIDERS_FILES = (Path("data/riders.csv"), Path("KW TDZ sign on 2027 - Sheet1.csv"))

RIDER_HEADINGS = ("Name", "ZwiftPower ID", "Handicap Group")


def run_command(cmd: list[str], capture: bool = False) -> str | None:
    """Run a shell command."""
    logger.debug(f"Running: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=capture, text=True)
    if result.returncode != 0:
        if capture:
            logger.error(f"Command failed: {result.stderr}")
        return None
    return result.stdout.strip() if capture else None


def find_riders_csv() -> Path | None:
    """Find the rider list, or return None if there is not exactly one."""
    found = [path for path in RIDERS_FILES if path.exists()]
    if not found:
        logger.error(f"Cannot find the rider list: {RIDERS_FILES[0]}")
        return None
    if len({path.read_bytes() for path in found}) > 1:
        logger.error(
            "Not uploaded, because there are two different rider lists: "
            f"{' and '.join(map(str, found))}. Delete the old one, or choose one "
            "with: upload-riders --file"
        )
        return None
    return found[0]


def check_riders(csv_path: Path, rider_ids: set[str]) -> bool:
    """
    Check that a rider list was read properly, and say which lines were left out.

    Args:
        csv_path: The rider list
        rider_ids: ZwiftPower IDs of the riders that were read from it

    Returns:
        Whether the list can be uploaded. An empty one would take every rider off
        the website
    """
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [h for h in RIDER_HEADINGS if h not in (reader.fieldnames or [])]
        if missing:
            logger.error(
                f"Not uploaded, because the first line of {csv_path} must have these "
                f"headings: {', '.join(RIDER_HEADINGS)}. Missing: {', '.join(missing)}"
            )
            return False
        for row in reader:
            if (row["ZwiftPower ID"] or "").strip() not in rider_ids:
                logger.warning(
                    f"Line {reader.line_num} left out. It needs a name, a ZwiftPower "
                    f"ID and a handicap group from A1 to A3 or B1 to B4: "
                    f"{row['Name']!r}"
                )
    if not rider_ids:
        logger.error(f"Not uploaded, because there are no riders in {csv_path}")
        return False
    return True


def upload_riders(bucket: str, riders_file: Path | None = None) -> bool:
    """Convert CSV riders to JSON and upload to S3."""
    from src.config import get_tour_config, load_riders_from_csv

    csv_path = riders_file or find_riders_csv()
    if csv_path is None:
        return False
    if not csv_path.exists():
        logger.error(f"Riders file not found: {csv_path}")
        return False

    logger.info(f"Loading riders from {csv_path}...")
    registry = load_riders_from_csv(csv_path)
    if not check_riders(csv_path, {r.zwiftpower_id for r in registry.riders}):
        return False

    # Save to local JSON
    local_path = Path("data/riders.json")
    local_path.parent.mkdir(exist_ok=True)

    with local_path.open("w") as f:
        json.dump(registry.model_dump(), f, indent=2, default=str)
    logger.info(f"Saved {len(registry.riders)} riders to {local_path}")

    # Upload to S3
    s3_path = f"s3://{bucket}/{get_tour_config().config_prefix}/riders.json"
    result = run_command(
        ["aws", "s3", "cp", str(local_path), s3_path, "--region", REGION],
        capture=True,
    )
    if result is not None:
        logger.info(f"Uploaded riders to {s3_path}")
    else:
        logger.error("Failed to upload riders to S3")
        return False
    return True


def upload_handicaps(bucket: str, handicaps_file: Path) -> bool:
    """Check the season's handicap minutes and upload them to S3."""
    from src.config import get_tour_config, load_handicaps_from_json

    if not handicaps_file.exists():
        logger.error(f"Handicaps file not found: {handicaps_file}")
        return False
    try:
        handicaps = load_handicaps_from_json(handicaps_file)
    except ValueError as e:
        logger.error(f"Not uploaded, because the file is not valid: {e}")
        return False

    s3_path = f"s3://{bucket}/{get_tour_config().config_prefix}/handicaps.json"
    result = run_command(
        ["aws", "s3", "cp", str(handicaps_file), s3_path, "--region", REGION],
        capture=True,
    )
    if result is None:
        logger.error("Failed to upload handicaps to S3")
        return False
    logger.info(f"Uploaded {handicaps.root} to {s3_path}")
    return True


def upload_event_ids(bucket: str, event_ids_file: Path) -> bool:
    """Upload event IDs to S3."""
    from src.config import get_tour_config

    if not event_ids_file.exists():
        logger.warning(f"Event IDs file not found: {event_ids_file}")
        return False

    s3_path = f"s3://{bucket}/{get_tour_config().config_prefix}/event_ids.json"
    result = run_command(
        ["aws", "s3", "cp", str(event_ids_file), s3_path, "--region", REGION],
        capture=True,
    )
    if result is not None:
        logger.info(f"Uploaded event IDs to {s3_path}")
        return True
    else:
        logger.error("Failed to upload event IDs to S3")
        return False


def save_login(username: str, parameter: str = LOGIN_PARAMETER) -> bool:
    """Ask for the Zwift password, and save the login in Parameter Store."""
    # Check the AWS sign-in first, while there is no password to keep out of errors
    try:
        boto3.client("sts", region_name=REGION).get_caller_identity()
    except Exception as e:
        logger.error(f"Not saved, because the AWS sign-in failed: {e}")
        return False

    # The password is typed in and sent with boto3, because an argument would be
    # kept in the shell history and shown in the process list
    password = getpass.getpass(f"Zwift password for {username}: ")
    if not password:
        logger.error("Not saved, because no password was given")
        return False
    try:
        client = boto3.client("ssm", region_name=REGION)
        client.put_parameter(
            Name=parameter,
            Description="ZwiftPower login for the KWCC TdZ results fetcher",
            Value=json.dumps({"username": username, "password": password}),
            Type="SecureString",
            Tier="Standard",  # No charge
            Overwrite=True,
        )
    except Exception as e:
        # The message could contain the password
        logger.error(f"Failed to save the login: {type(e).__name__}")
        return False

    logger.info(f"Saved the ZwiftPower login in {parameter}")
    return True


def save_site_password(parameter: str = SITE_PASSWORD_PARAMETER) -> bool:
    """Ask for the website password, and save it in Parameter Store."""
    # As in save_login, the password must not be in an argument or an error
    try:
        boto3.client("sts", region_name=REGION).get_caller_identity()
    except Exception as e:
        logger.error(f"Not saved, because the AWS sign-in failed: {e}")
        return False

    password = getpass.getpass("Website password: ").strip()
    if not password:
        logger.error("Not saved, because no password was given")
        return False
    if getpass.getpass("Type it again: ").strip() != password:
        logger.error("Not saved, because the two passwords are different")
        return False
    try:
        boto3.client("ssm", region_name=REGION).put_parameter(
            Name=parameter,
            Description="Password for the KWCC TdZ results website",
            Value=password,
            Type="SecureString",
            Tier="Standard",  # No charge
            Overwrite=True,
        )
    except Exception as e:
        # The message could contain the password
        logger.error(f"Failed to save the password: {type(e).__name__}")
        return False

    logger.info("Saved the website password")
    logger.info("The website uses it within a few minutes, and asks everyone for it")
    return True


def trigger_lambda(function_name: str) -> bool:
    """Manually trigger a Lambda function."""
    logger.info(f"Triggering Lambda: {function_name}")
    result = run_command(
        [
            "aws",
            "lambda",
            "invoke",
            "--function-name",
            function_name,
            "--payload",
            "{}",
            "--region",
            REGION,
            "/dev/stdout",
        ],
        capture=True,
    )
    if result:
        logger.info(f"Lambda response: {result}")
        return True
    return False


def get_website_url() -> str | None:
    """Get the CloudFront website URL."""
    result = run_command(
        [
            "aws",
            "cloudformation",
            "describe-stacks",
            "--stack-name",
            "KwccTdzProdCdnStack",
            "--query",
            "Stacks[0].Outputs[?OutputKey=='WebsiteUrl'].OutputValue",
            "--output",
            "text",
            "--region",
            REGION,
        ],
        capture=True,
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Set up AWS resources for KWCC TdZ")
    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    # upload-riders command
    upload_riders_parser = subparsers.add_parser(
        "upload-riders", help="Upload rider registry to S3"
    )
    upload_riders_parser.add_argument("--bucket", default=DATA_BUCKET, help="S3 bucket")
    upload_riders_parser.add_argument(
        "--file", type=Path, help=f"Rider list (default: {RIDERS_FILES[0]})"
    )

    # upload-handicaps command
    upload_handicaps_parser = subparsers.add_parser(
        "upload-handicaps", help="Upload the season's handicap minutes to S3"
    )
    upload_handicaps_parser.add_argument(
        "--bucket", default=DATA_BUCKET, help="S3 bucket"
    )
    upload_handicaps_parser.add_argument(
        "--file", default="data/handicaps.json", help="Handicaps file"
    )

    # upload-events command
    upload_events_parser = subparsers.add_parser(
        "upload-events", help="Upload event IDs to S3"
    )
    upload_events_parser.add_argument("--bucket", default=DATA_BUCKET, help="S3 bucket")
    upload_events_parser.add_argument(
        "--file",
        default="data/event_ids.json",
        help="Event IDs file",
    )

    # save-login command
    login_parser = subparsers.add_parser(
        "save-login", help="Save the Zwift account login (asks for the password)"
    )
    login_parser.add_argument("--username", required=True, help="Zwift account email")
    login_parser.add_argument(
        "--parameter", default=LOGIN_PARAMETER, help="Parameter Store name"
    )

    # save-site-password command
    password_parser = subparsers.add_parser(
        "save-site-password", help="Save the website password (asks for it)"
    )
    password_parser.add_argument(
        "--parameter", default=SITE_PASSWORD_PARAMETER, help="Parameter Store name"
    )

    # trigger command
    trigger_parser = subparsers.add_parser(
        "trigger", help="Trigger Lambda function manually"
    )
    trigger_parser.add_argument(
        "function",
        choices=["fetcher", "processor"],
        help="Which Lambda to trigger",
    )

    # status command
    subparsers.add_parser("status", help="Show deployment status")

    # full-setup command
    full_parser = subparsers.add_parser("full-setup", help="Run full initial setup")
    full_parser.add_argument("--bucket", default=DATA_BUCKET, help="S3 bucket")
    full_parser.add_argument("--username", help="ZwiftPower username")

    args = parser.parse_args()

    if args.command == "upload-riders":
        success = upload_riders(args.bucket, args.file)
        sys.exit(0 if success else 1)

    elif args.command == "upload-handicaps":
        success = upload_handicaps(args.bucket, Path(args.file))
        sys.exit(0 if success else 1)

    elif args.command == "upload-events":
        success = upload_event_ids(args.bucket, Path(args.file))
        sys.exit(0 if success else 1)

    elif args.command == "save-login":
        success = save_login(args.username, args.parameter)
        sys.exit(0 if success else 1)

    elif args.command == "save-site-password":
        sys.exit(0 if save_site_password(args.parameter) else 1)

    elif args.command == "trigger":
        function_name = (
            "kwcc-tdz-data-fetcher-prod"
            if args.function == "fetcher"
            else "kwcc-tdz-results-processor-prod"
        )
        success = trigger_lambda(function_name)
        sys.exit(0 if success else 1)

    elif args.command == "status":
        url = get_website_url()
        if url:
            logger.info(f"Website URL: {url}")
        else:
            logger.info("CDN stack not deployed yet")

    elif args.command == "full-setup":
        logger.info("=" * 50)
        logger.info("KWCC TdZ AWS Full Setup")
        logger.info("=" * 50)

        # Step 1: Upload riders
        logger.info("\n[1/3] Uploading rider registry...")
        if not upload_riders(args.bucket):
            logger.error("Failed to upload riders")
            sys.exit(1)

        # Step 2: Upload event IDs if available
        logger.info("\n[2/3] Uploading event IDs...")
        event_ids_file = Path("data/event_ids.json")
        if event_ids_file.exists():
            upload_event_ids(args.bucket, event_ids_file)
        else:
            logger.info("No event IDs file found, skipping")

        # Step 3: Configure credentials if provided
        if args.username:
            logger.info("\n[3/3] Configuring ZwiftPower credentials...")
            if not save_login(args.username):
                sys.exit(1)
        else:
            logger.info("\n[3/3] Skipping credential configuration (not provided)")
            logger.info("Run: scripts/aws_setup.py save-login --username ...")

        logger.info("\n" + "=" * 50)
        logger.info("Setup complete!")
        url = get_website_url()
        if url:
            logger.info(f"Website URL: {url}")
        logger.info("=" * 50)

    else:
        parser.print_help()


if __name__ == "__main__":
    main()
