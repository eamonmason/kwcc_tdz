# KWCC Tour de Zwift - AWS Architecture

## Overview

This document describes the AWS architecture for the KWCC Tour de Zwift results tracking system. The system automatically fetches race results from ZwiftPower, applies handicap adjustments, and publishes results to a static website.

## Architecture Diagram

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                              GitHub Actions                                  │
│                                                                             │
│  ┌──────────────┐     ┌──────────────┐     ┌──────────────────────────┐   │
│  │ Push to main │────▶│ Run Tests    │────▶│ CDK Deploy (all stacks)  │   │
│  └──────────────┘     └──────────────┘     └──────────────────────────┘   │
│                                                                             │
└─────────────────────────────────────────────────────────────────────────────┘
                                    │
                                    ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                             AWS (eu-west-1)                                  │
│                                                                             │
│  ┌──────────────────────────────────────────────────────────────────────┐  │
│  │ EventBridge (Cron: every 3 minutes)                                   │  │
│  └────────────────────────────────┬─────────────────────────────────────┘  │
│                                   │                                         │
│                                   ▼                                         │
│  ┌──────────────────────────────────────────────────────────────────────┐  │
│  │ Lambda: Data Fetcher                                                  │  │
│  │                                                                        │  │
│  │ • Checks S3 for event IDs, or dynamically discovers from ZwiftPower  │  │
│  │ • Fetches results from ZwiftPower API                                │  │
│  │ • Selects best result per rider (fastest raw time)                   │  │
│  │ • Applies race penalties (Stage 1: +60s, Stages 2-6: exclude races)  │  │
│  │ • Applies time penalties (configurable per stage)                    │  │
│  │ • Applies handicap adjustments                                        │  │
│  │ • Saves processed results to S3                                       │  │
│  │ • On success, triggers Processor Lambda                               │  │
│  └────────────────────────────────┬─────────────────────────────────────┘  │
│                                   │                                         │
│               ┌───────────────────┼───────────────────┐                    │
│               │                   │                   │                    │
│               ▼                   ▼                   ▼                    │
│  ┌────────────────┐  ┌────────────────┐  ┌─────────────────────────────┐  │
│  │ Parameter Store│  │ S3: Data       │  │ Lambda: Processor           │  │
│  │                │  │                │  │                             │  │
│  │ ZwiftPower     │  │ • riders.json  │  │ • Generates HTML pages      │  │
│  │ credentials    │  │ • event_ids    │  │ • Uploads to website bucket │  │
│  │                │  │ • stage results│  │ • Invalidates CloudFront    │  │
│  └────────────────┘  └────────────────┘  └──────────────┬──────────────┘  │
│                                                          │                  │
│                                                          ▼                  │
│                              ┌────────────────────────────────────────────┐│
│                              │ S3: Website                                ││
│                              │                                            ││
│                              │ • index.html                               ││
│                              │ • stage_X.html                             ││
│                              │ • gc.html                                  ││
│                              │ • assets/{version}/ (styles and scripts)   ││
│                              └────────────────────────────┬───────────────┘│
│                                                           │                 │
│                                                           ▼                 │
│                              ┌────────────────────────────────────────────┐│
│                              │ CloudFront Distribution                    ││
│                              │                                            ││
│                              │ • HTTPS enforcement                        ││
│                              │ • Global edge caching                      ││
│                              │ • Auto-invalidation on updates            ││
│                              └────────────────────────────────────────────┘│
│                                                           │                 │
└───────────────────────────────────────────────────────────┼─────────────────┘
                                                            │
                                                            ▼
                                                     ┌──────────────┐
                                                     │   Website    │
                                                     │   Visitors   │
                                                     └──────────────┘
```

## AWS Resources

### DataStack

| Resource | Name | Purpose |
|----------|------|---------|
| S3 Bucket | `kwcc-tdz-2026-data-prod` | Stores configuration and processed results |
| S3 Bucket | `kwcc-tdz-2026-website-prod` | Hosts static website files |
| CloudFront Function | `SitePasswordCheck` | Asks visitors for the password |
| CloudFront KeyValueStore | `SitePasswordStore` | Holds a key made from the password |

### ComputeStack

| Resource | Name | Purpose |
|----------|------|---------|
| Lambda | `kwcc-tdz-data-fetcher-prod` | Fetches ZwiftPower results |
| Lambda | `kwcc-tdz-results-processor-prod` | Generates website |
| Lambda Layer | Dependencies | Python packages for Lambdas |
| EventBridge Rule | `kwcc-tdz-hourly-fetch-prod` | Trigger every 3 minutes |
| SNS Topic | `kwcc-tdz-alerts-prod` | Error notifications |
| CloudWatch Alarms | Various | Monitor Lambda errors/throttles |

### CdnStack

| Resource | Name | Purpose |
|----------|------|---------|
| CloudFront | Distribution | CDN for website |
| OAI | Origin Access Identity | Secure S3 access |

## Data Flow

1. **Trigger**: EventBridge triggers Data Fetcher Lambda every 3 minutes. A run stops if the last one is still going
2. **Event Discovery**:
   - Lambda checks S3 for event IDs (`config/{tour_id}/event_ids.json`)
   - If empty/missing, dynamically discovers events from ZwiftPower API
   - Searches for "Tour de Zwift" events matching stage number and date range
   - Scores candidates and keeps every match
3. **Data Fetch**: Lambda fetches results from ZwiftPower using OAuth
4. **Result Selection**: Selects best result per rider based on fastest raw time
5. **Processing**:
   - Apply race penalties (Stage 1: +60s, Stages 2-6: exclude races)
   - Apply time penalties (based on event start time)
   - Apply handicap adjustments (based on rider group)
6. **Storage**: Processed results saved to S3 data bucket
7. **Website Generation**: Processor Lambda generates HTML from results
8. **Upload**: Changed files uploaded to S3 website bucket
9. **Caching**: Pages are cached for 15 seconds. Only manual runs invalidate the cache
10. **Serving**: CloudFront checks the password, then serves content to users. Open pages look for changes every 30 seconds

## Configuration Files in S3

```
s3://kwcc-tdz-2026-data-prod/
├── config/
│   └── tdz-2027/               # One folder per tour
│       ├── riders.json             # Rider registry with ZwiftPower IDs (required)
│       ├── event_ids.json          # Stage event ID mappings (optional, auto-discovered)
│       └── event_timestamps.json   # Event start times (optional)
└── results/
    └── tdz-2027/
        ├── stage_1_group_A.json
        ├── stage_1_group_B.json
        ├── stage_2_group_A.json
        └── ...
```

**Note**: The `event_ids.json` file is optional. If empty or missing for a stage, the system will automatically discover events from ZwiftPower API. This makes the system fully autonomous for new stages.

## Monitoring

- **CloudWatch Logs**: All Lambda invocations logged
- **CloudWatch Alarms**:
  - Data Fetcher errors (3 in 15 minutes)
  - Data Fetcher throttles
  - Processor errors
- **SNS Notifications**: Subscribe email to `kwcc-tdz-alerts-prod` topic

## Deployment

### Prerequisites

1. AWS CLI configured with credentials
2. AWS CDK installed (`npm install -g aws-cdk`)
3. Python with uv
4. Docker (for Lambda layer bundling)

### First-Time Setup

```bash
# Bootstrap CDK (one-time per account/region)
cd infrastructure
cdk bootstrap aws://ACCOUNT_ID/eu-west-1

# Deploy all stacks
cdk deploy --all
```

### Save the ZwiftPower Login

ZwiftPower signs in through zwift.com, so use a Zwift account. You are asked for the password. It is encrypted and there is no charge:

```bash
uv run python scripts/aws_setup.py save-login --username your@email.com
```

### Save the Website Password

You are asked for the password. It is encrypted and there is no charge. Run this again to change it:

```bash
uv run python scripts/aws_setup.py save-site-password
```

### Upload Configuration

Upload rider registry and event IDs to S3:

```bash
# Upload riders
aws s3 cp data/riders.json s3://kwcc-tdz-2026-data-prod/config/tdz-2027/riders.json

# Upload event IDs (if known)
aws s3 cp data/event_ids.json s3://kwcc-tdz-2026-data-prod/config/tdz-2027/event_ids.json
```

### GitHub Actions Setup

Set the following secrets in your GitHub repository:

| Secret | Description |
|--------|-------------|
| `AWS_ACCESS_KEY_ID` | AWS access key with CDK deploy permissions |
| `AWS_SECRET_ACCESS_KEY` | AWS secret key |

### Manual Invocation

To manually trigger a data fetch:

```bash
aws lambda invoke \
  --function-name kwcc-tdz-data-fetcher-prod \
  --payload '{}' \
  /dev/stdout
```

To manually trigger website generation:

```bash
aws lambda invoke \
  --function-name kwcc-tdz-results-processor-prod \
  --payload '{}' \
  /dev/stdout
```

## Local Development vs AWS

| Aspect | Local | AWS |
|--------|-------|-----|
| Data Storage | `data/` directory | S3 buckets |
| Configuration | `data/riders.json` | S3 `config/riders.json` |
| Event IDs | `data/event_ids.json` | S3 `config/{tour_id}/event_ids.json` |
| Credentials | Environment variables | Parameter Store |
| Website Output | `output/` directory | S3 website bucket |
| Scheduling | Manual | EventBridge, every 3 minutes |
| CDN | Python HTTP server | CloudFront |

## Migration from Local to AWS

1. **Deploy Infrastructure**
   ```bash
   cd infrastructure && cdk deploy --all
   ```

2. **Configure Credentials**
   ```bash
   uv run python scripts/aws_setup.py save-login --username your@email.com
   ```

3. **Upload Rider Registry**
   ```bash
   python -c "
   from src.config import load_riders_from_csv
   import json
   registry = load_riders_from_csv()
   with open('data/riders.json', 'w') as f:
       json.dump(registry.model_dump(), f, indent=2)
   "
   aws s3 cp data/riders.json s3://kwcc-tdz-2026-data-prod/config/tdz-2027/riders.json
   ```

4. **Upload Event IDs** (once discovered)
   ```bash
   aws s3 cp data/event_ids.json s3://kwcc-tdz-2026-data-prod/config/tdz-2027/event_ids.json
   ```

5. **Verify**
   - Check CloudWatch logs for Lambda execution
   - Access website via CloudFront URL (from CDK output)

## Security

- All S3 buckets are private (no public access)
- CloudFront uses Origin Access Identity (OAI)
- ZwiftPower login and website password encrypted in AWS Systems Manager Parameter Store
- Visitors need the website password. Every request is checked, including those for cached files
- IAM roles follow least privilege principle
- HTTPS enforced via CloudFront

## Cost Estimate

| Service | Estimated Monthly Cost |
|---------|----------------------|
| Lambda | ~$1.00 (invocations every 3 minutes) |
| S3 | ~$0.60 (a few small files written on each run) |
| CloudFront | ~$1.00 (low traffic) |
| Parameter Store | No charge (2 standard parameters) |
| **Total** | **~$2.60/month** |
