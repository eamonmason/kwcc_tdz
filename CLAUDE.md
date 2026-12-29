# CLAUDE.md - Project Instructions for Claude

## Project Overview

KWCC Tour de Zwift Results System - A Python application that tracks cycling club competition results from ZwiftPower, applies handicap adjustments, and publishes standings to a static website on AWS.

## Tech Stack

- **Language**: Python 3.12
- **Package Manager**: uv (use `uv run` for all Python commands)
- **Linting**: ruff
- **Type checking**: ty
- **Testing**: pytest
- **Infrastructure**: AWS CDK (Python)
- **CI/CD**: GitHub Actions with OIDC authentication

## Key Commands

```bash
# Install dependencies
uv sync --extra dev          # Development dependencies
uv sync --extra cdk          # CDK dependencies
uv sync --extra dev --extra cdk  # Both

# Linting and formatting
uv run ruff check .          # Run linter
uv run ruff check --fix .    # Auto-fix lint issues
uv run ruff format .         # Format code

# Type checking (needs both the dev and cdk extras)
uv run ty check

# Testing
uv run pytest tests/unit/ -v # Run unit tests

# Pre-commit hooks (installed automatically)
uv run pre-commit run --all-files  # Run all hooks manually

# CDK commands (from infrastructure/ directory)
AWS_PROFILE=personal cdk list
AWS_PROFILE=personal cdk synth --all
AWS_PROFILE=personal cdk deploy <StackName> --require-approval never

# AWS Lambda invocation
AWS_PROFILE=personal aws lambda invoke --region eu-west-1 --function-name kwcc-tdz-data-fetcher-prod --payload '{}' /tmp/output.json
```

## Project Structure

```
kwcc_tdz/
├── src/
│   ├── config/          # Tour config, rider loader
│   ├── fetcher/         # ZwiftPower API client
│   ├── generator/       # Jinja2 website generation
│   ├── lambda_handlers/ # AWS Lambda entry points
│   ├── models/          # Pydantic data models
│   └── processor/       # Handicap/penalty calculation
├── infrastructure/      # AWS CDK stacks
│   ├── app.py          # CDK app entry point
│   ├── edge/           # Password check that CloudFront runs
│   └── stacks/         # DataStack, ComputeStack, GitHubActionsStack
├── static/             # Styles, scripts, font and pictures
├── tests/unit/         # Unit tests
└── .github/workflows/  # GitHub Actions
```

## AWS Resources

### eu-west-1 (Primary Region)

- **S3 Buckets**: `kwcc-tdz-2026-data-prod` (data), `kwcc-tdz-2026-website-prod` (static site)
- **Lambda Functions**: `kwcc-tdz-data-fetcher-prod`, `kwcc-tdz-results-processor-prod`
- **CloudFront**: Distribution `E2M7BDO7EQ2UY6` with custom domain `tdz.kingstonwheelers.cc`
- **Parameter Store**: ZwiftPower login, encrypted, in `/kwcc-tdz/zwiftpower-login-prod`. Save it with `scripts/aws_setup.py save-login --username <EMAIL>`, which asks for the password. This is a Zwift account, because ZwiftPower signs in through zwift.com. ZwiftPower shows nothing without a login

### us-east-1 (Certificate Region)

- **ACM Certificate**: `tdz.kingstonwheelers.cc` (CloudFront requires certificates in us-east-1)

## Data Flow

1. **EventBridge** triggers `data-fetcher` Lambda every 3 minutes
2. Lambda checks for event IDs in S3, or dynamically discovers them from ZwiftPower API
3. Lambda fetches results from ZwiftPower API for all discovered events
4. Results processed:
   - Select best result per rider (fastest raw time)
   - Exclude races and Ride Together events (all stages)
   - Apply time penalties (based on event start time)
   - Apply handicap adjustments
5. Stored as JSON in S3 (`results/tdz-2027/stage_X_group_Y.json`)
6. `processor` Lambda generates static HTML from processed results
7. Changed files uploaded to S3. Pages are cached for 15 seconds. Only manual runs invalidate the CloudFront cache, because AWS charges for more than 1,000 a month
8. Website accessible at `https://tdz.kingstonwheelers.cc`, with a password

A stage opens and closes at 16:00 UTC on a Monday. A ride that starts exactly when it closes is
too late. A stage is fetched, and shown as provisional, until 24 hours after it closes.
New events come from two ZwiftPower lists: a live one of the last 3 days, read on every run, and one of
the last 7 days, read once an hour. If the fetcher is off for more than 7 days, older events are not found.
Each event's results are kept in `raw/results/{tour_id}/` for every rider. Riders added late are scored
from these. Scheduled runs fetch an event's results:

- on every run, until 3 hours after it starts
- every 30 minutes, until 12 hours after it starts
- not at all after that

Manual runs fetch every event that started less than 12 hours ago.

A scheduled run stops if another run is still going. The lock is `state/{tour_id}/run_lock.txt`, and is
ignored after 15 minutes in case a run was cut off. Manual runs always go ahead.

### Data Fetcher Payload Options

- `{"stage_override": "2"}`: process one stage
- `{"stage_override": "all"}`: process every stage that has started. Use after changing riders or rules
- `{"check_only": true}`: test the ZwiftPower sign-in without changing results

## Rides

- "Rides to join" comes from Zwift's public events feed (`src/fetcher/schedule.py`), which needs no login. Scheduled runs read it once an hour, and manual runs read it every time. It is kept in `schedule/{tour_id}/rides.json`
- `Stage.zwift_event_tag` finds a stage's group rides. The make-up week uses the same tags, so rides outside the stage's dates are left out
- `Course.zwift_route_id` checks that the category letter is still on our route. If it is not, those rides are left out and the fetcher fails, because the results would be wrong too
- If the feed fails, results are still updated and the last list is kept. The fetcher fails, which raises the alarm, once the list is a day old
- Link to `zwift.com/events/view/{id}`, with no country. Phones open that in the Zwift Companion app. Signing up from our site would need riders' Zwift passwords, so do not add it
- The feed always gives 0 for how many have signed up, so do not show it
- "Who's going" comes from ZwiftPower's sign-ups for each ride (`src/fetcher/sign_ups.py`). It is kept in `schedule/{tour_id}/sign_ups.json`, with only the riders in `riders.json`. Rides in the next 12 hours are read every 10 minutes, and the rest once an hour
- ZwiftPower has no sign-ups for a ride until some days before it, and gives a 403 error until then. Reading stops after 3 rides in a row with none. A failure is only logged, because results matter more
- `label` in the sign-ups is the category: 1 is A, and 5 is E. A rider in a category that does not count is told to change it
- The pages are the same for everyone. `static/js/live.js` marks the rides that the rider chosen in "Find me" has signed up for
- "Rides so far" counts everyone on Zwift who finished on the route, from the event results we already fetch. It is kept in `results/{tour_id}/stage_X_rides.json`, and holds no names

## Live Pages

- `live.json` holds the time of the last check with no failure, and a version for each page. `static/js/live.js` reads it every 30 seconds and swaps the page's `<main>` if its version has changed
- A page's version is made from its content. Do not put the current time in a page, or every open page will update on every run
- Styles and scripts go in `assets/{version}/`, where the version is made from every template and static file. If it has changed, an open page reloads instead of swapping `<main>`. Old folders are left in the bucket, for pages that are still open
- Page scripts go in `window.setUpPage`, which runs again after each update
- `state/{tour_id}/site.json` holds what the website showed last time. "What's changed" comes from comparing it with now. If the file is missing, the next run lists no changes and starts again
- "Find me" cards are in the home page for every rider, and hidden. The browser remembers the choice, so nothing is sent
- Times are marked provisional until the event is 12 hours old

## Look of the Website

- The look comes from the club jersey: white, with red cuffs. Colours are at the top of `static/css/styles.css`. Yellow is only for the leader, red is mainly for "you" and for late results, and blue is for rides that our riders have signed up for
- Each stage has the scene of its Zwift world. To add a world, add `static/images/{name}.svg`, a `.world-{name}` rule in `styles.css` and a line in `SCENES` in `src/generator/render.py`. A world with no scene has a plain sky
- White text goes over the sky. Keep it above `--horizon`, where the sky is dark enough
- Put parts used on more than one page in `templates/_parts.html`
- Headings and times use Saira, under the licence in `static/fonts/`. The file has only the characters we use, so other text must use the body font
- Do not load anything from another site

## Website Password

- Kept only in Parameter Store, encrypted, in `/kwcc-tdz/site-password-prod`. Save or change it with `scripts/aws_setup.py save-site-password`, which asks for it. No deployment is needed
- `infrastructure/edge/site_password.js` runs in CloudFront before every request. The browser makes a key from the password (PBKDF2) and sends that, never the password. If it is right, it gets a cookie for 180 days. The page and `make_key` in `src/site_password.py` must make the same key
- On each run the processor compares the parameter with `state/site_password.json`. If it has changed, a key made from it goes to a CloudFront key-value store (`src/site_password.py`). Cookies for the old password stop working
- Until a password is saved, the website shows only "The password has not been set up yet", and the processor updates the pages and then fails, which raises the alarm
- The CI environment uses the same password
- To put the key in the store again, delete `state/site_password.json` and run the processor

## Handicap System

These are the default minutes, set in `src/models/handicaps.py`. To use others for a season, upload `config/{tour_id}/handicaps.json` with the minutes for all 7 groups, such as `{"A1": 10, "A2": 5, "A3": 0, "B1": 15, "B2": 10, "B3": 4, "B4": 0}`. No deployment is needed:

```bash
uv run python scripts/aws_setup.py upload-handicaps --file data/handicaps.json
```

The minutes apply to the whole season, including earlier stages, and to the table on the home page. If the file is not valid, the fetcher and processor fail and raise the alarm, and the last standings stay on the website.

| Group | Handicap Added |
|-------|----------------|
| A1    | +10 minutes    |
| A2    | +5 minutes     |
| A3    | +0 minutes     |
| B1    | +15 minutes    |
| B2    | +10 minutes    |
| B3    | +4 minutes     |
| B4    | +0 minutes     |

The handicap is added once to a rider's GC total, not for each stage.

### Rider Changes

`config/{tour_id}/riders.json` is applied to every stored result each time the website is generated. A change of `handicap_group` therefore applies to every stage, including earlier ones. A rider taken off the list is removed from every stage.

To start a change from a later stage instead, keep `handicap_group` and add `handicap_from`, such as `"handicap_from": {"2": "B3"}`. In the CSV file, use a `Handicap Group From Stage 2` column. Then:

- pages and GC standings for earlier stages keep the earlier group
- GC after stage 2 or later uses the new handicap for the whole total, because it is added once
- a rider who moves between Group A and Group B has all their results counted in the new group from that stage's GC

The final GC is the same either way.

### GC Standings

- **Total**: sum of stage times (raw + penalty) plus the handicap
- **Missed stage**: once the stage closes, the rider takes the slowest stage time in their group. Club members set it, or guests if no club member rode
- **Open stage**: riders who have not ridden it are listed as pending and not ranked
- **Women's GC**: the women from the Group A and B standings, ranked again. Only stages that both groups have ridden count, so that every total is for the same stages. The page says which stages are left out. If all the women are in one group, every stage it has ridden counts
- **Ties**: equal times share a position. All ranking uses `rank_by_time` in `src/processor/ranking.py`, and `_ranking.js` does the same in the browser when guests are hidden

The site is labelled unofficial on every page. The official results are at `tdz.kwcc.uk`.

## Penalty and Result Selection Rules

### Best Result Selection

When riders have multiple results for a stage:

- **Selection Criteria**: Fastest **raw time** from ZwiftPower
- **Penalty Application**: Penalties applied to fastest raw time
- **Final Time**: Used even if penalties make it slower than other attempts

Example: Raw 45:10 (+1 min penalty = 46:10) beats raw 45:30 (no penalty = 45:30)

### Race vs Ride Events

- **Detection**: "race", "races" or "racing" as a whole word in the event name (case-insensitive)
- **Group rides**: the category letter is the route (2027: A long, B standard, C short), so only the stage's `option_letter` counts
- **Races**: the category letter is the rider's ability, so it says nothing about the route
- **2027**: Races are excluded from every stage (only group rides count)
- **Ride Together**: events with "Ride Together" in the name never count, because Zwift keeps everyone in one bunch. They are left out of "Rides to join" and "Rides so far" too
- If races are allowed for a stage, one counts only if its name contains `Course.race_name_filter`
- Configured per stage in `src/models/tour.py` via `Course.allow_race_events`, `Course.race_event_penalty_seconds` and `Course.race_name_filter`

### Time Penalties

- Configurable per stage via `Course.penalty_events`
- Applied based on event start timestamp
- Added to raw time before handicap calculation
- Example: Monday 17:00 UTC: +1 minute, Monday 18:00 UTC: +1 minute

## S3 Config Files

- `config/{tour_id}/riders.json` - Rider registry with handicap groups
- `config/{tour_id}/handicaps.json` - Handicap minutes for each group (optional - see Handicap System)
- `config/{tour_id}/event_ids.json` - ZwiftPower event IDs per stage (optional - system will auto-discover if missing)
- `config/{tour_id}/event_timestamps.json` - Event start times for penalty calculation (populated by discovery)

## Manual Result Entry

For riders who haven't opted into ZwiftPower data sharing (at my.zwift.com/profile/connections), results can be added manually.

### S3 Structure

```
s3://kwcc-tdz-2026-data-prod/results/
├── tdz-2027/           # Automatic results from ZwiftPower
│   └── stage_X_group_Y.json
└── manual/             # Manual result overrides
    └── tdz-2027/       # One folder per tour
        └── stage_X_group_Y.json
```

### Manual Entry Format

Create a JSON list. Only `rider_id` and `raw_time_seconds` are needed for a rider in `riders.json`:

```json
[
  {
    "rider_id": "12345",
    "raw_time_seconds": 2850,
    "penalty_seconds": 60,
    "penalty_reason": "Monday 17:00 UTC event",
    "event_id": "manual:strava:123456",
    "timestamp": "2027-01-18T17:00:00Z"
  }
]
```

- The rider's name, group, handicap, guest status and gender come from `riders.json`. For a rider not in it, also give `rider_name` and `handicap_group`, and `gender` and `guest` if they apply
- Enter any penalty yourself. It is not worked out from `timestamp`
- An entry that cannot be used is left out. The website is still updated, then the processor fails with the file and entry number, which raises the alarm

### Adding a Manual Result

```bash
# 1. Create JSON file with result data
# 2. Upload to S3
AWS_PROFILE=personal aws s3 cp /tmp/manual_result.json \
  s3://kwcc-tdz-2026-data-prod/results/manual/tdz-2027/stage_3_group_B.json

# 3. Trigger processor to regenerate website
AWS_PROFILE=personal aws lambda invoke --region eu-west-1 \
  --function-name kwcc-tdz-results-processor-prod --payload '{}' /tmp/output.json
```

Manual results take precedence over automatic results for the same rider_id, whichever group file they are in.

## Dynamic Event Discovery

When `event_ids.json` is empty or missing for a stage:

1. System searches ZwiftPower API for "Tour de Zwift" events
2. Filters by stage number and date range from tour configuration
3. Scores candidates based on:
   - Matching route name (+5 points)
   - Contains "Tour de Zwift" (+2 points)
   - Within stage date range (+3 points)
   - Excludes "run" events and "advanced" variants
4. Returns every matching event, highest score first
5. Fetches event names for race detection

Discovery is fully automated - no manual configuration required for new stages.

## Type Hints

- Every function needs type hints, including tests and scripts. ruff (`ANN`) checks that they are there and ty checks that they are right
- Stage numbers are always text (`"1a"`, `"2"`), never integers
- Use `JsonObject` from `src/json_types.py` for JSON from a feed or a file. Convert it to a model as early as possible
- Get AWS clients from `src/aws_clients.py`
- Fix a type error rather than ignoring it. The only `ty: ignore` comments are in `infrastructure/`, for a known fault in CDK's own types

## Pre-commit Hooks

Hooks run automatically on commit (lint, format and types) and push (pytest):

- ruff linting with auto-fix
- ruff formatting
- ty type checking
- pytest unit tests (on push only)
- Large file check, YAML validation, trailing whitespace

## Local Development

Local scripts exist for development and testing without AWS:

```bash
# 1. Create .env with ZwiftPower credentials
cp .env.example .env
# Edit .env with your ZWIFTPOWER_USERNAME and ZWIFTPOWER_PASSWORD

# 2. Configure event IDs (one-time setup). Use 1 for both 1a and 1b, which share events
uv run python scripts/fetch_zwiftpower.py --show-config
uv run python scripts/fetch_zwiftpower.py --add-event 1 <EVENT_ID>

# 3. Fetch results from ZwiftPower (caches locally)
uv run python scripts/fetch_zwiftpower.py --stages 1 2 3

# 4. Generate and serve website locally
uv run python scripts/run_local.py
# Opens browser at http://localhost:8000
```

To try the website with made-up riders, and a new result every 15 seconds:

```bash
uv run python scripts/run_local.py --demo
```

Data is cached in `data/cache/` directory. Use `--force` to refresh cached data.

## Environments

The project supports multiple environments via CDK context:

| Environment | Branch | Domain | Schedule | Login and password |
|-------------|--------|--------|----------|---------|
| `prod` | `main` | `tdz.kingstonwheelers.cc` | Every 3 minutes | Own parameters |
| `ci` | `develop` | `ci-tdz.kingstonwheelers.cc` | Manual only | Shares prod |

### CDK Commands for Different Environments

```bash
# Production (default)
AWS_PROFILE=personal cdk synth --all
AWS_PROFILE=personal cdk diff
AWS_PROFILE=personal cdk deploy <StackName>

# CI environment
AWS_PROFILE=personal cdk synth --all --context environment=ci
AWS_PROFILE=personal cdk diff --context environment=ci
AWS_PROFILE=personal cdk deploy <StackName> --context environment=ci
```

### CI Environment Resources

- **S3 Buckets**: `kwcc-tdz-2026-data-ci`, `kwcc-tdz-2026-website-ci`
- **Lambda Functions**: `kwcc-tdz-data-fetcher-ci`, `kwcc-tdz-results-processor-ci`
- **CloudFront**: Distribution `EZQGVFCIAHH7X` with custom domain `ci-tdz.kingstonwheelers.cc`
- **No EventBridge schedule**: Invoke Lambda manually for testing

### Initial CI Setup

After deploying CI for the first time, sync config files from prod:

```bash
AWS_PROFILE=personal aws s3 sync \
  s3://kwcc-tdz-2026-data-prod/config/ \
  s3://kwcc-tdz-2026-data-ci/config/
```

### Manual CI Lambda Invocation

```bash
# Invoke CI data fetcher
AWS_PROFILE=personal aws lambda invoke --region eu-west-1 \
  --function-name kwcc-tdz-data-fetcher-ci --payload '{}' /tmp/ci-output.json

# Invoke CI processor
AWS_PROFILE=personal aws lambda invoke --region eu-west-1 \
  --function-name kwcc-tdz-results-processor-ci --payload '{}' /tmp/ci-output.json
```

## GitHub Actions

Workflow runs on push to `main` or `develop`:

1. **Lint job**: ruff check and format, and ty (all branches)
2. **Test job**: pytest with coverage (all branches)
3. **Deploy-prod job**: CDK deploy to production (main branch only)
4. **Deploy-ci job**: CDK deploy to CI environment (develop branch only)

## Important Notes

- Always use `uv run` prefix for Python commands
- AWS profile `personal` for local AWS operations
- CDK uses `uv run python app.py` (configured in `infrastructure/cdk.json`)
- Lambda architecture: x86_64 (not ARM64)
- Region: eu-west-1 (Ireland)
