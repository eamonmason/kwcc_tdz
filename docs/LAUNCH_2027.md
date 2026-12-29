# Launch checklist: Tour de Zwift 2027

The first stage opens on Monday 4 January 2027 at 16:00 UTC. Complete steps 1 to 4 before then.

## 1. Deploy

Save the website password first. You are asked for it twice. Until it is saved, visitors see only a message that it has not been set up:

```bash
uv run python scripts/aws_setup.py save-site-password
```

Then merge to `main`. GitHub Actions deploys to production.

The website should ask for the password within 20 minutes. Enter it, and check that the page shows "Starts 4 January 2027". If it says that the password has not been set up, wait 3 minutes for the next run. If it still does, or shows an error, check that the bucket exists and see why the processor failed:

```bash
export AWS_PROFILE=personal AWS_REGION=eu-west-1
aws s3 ls s3://kwcc-tdz-2026-website-prod
aws logs tail /aws/lambda/kwcc-tdz-results-processor-prod --since 1h
```

To change the password, run `save-site-password` again. Within a few minutes, everyone is asked for the new one. No deployment is needed.

The bucket names still say 2026. Renaming them would mean creating new ones.

## 2. Test the ZwiftPower sign-in

```bash
aws lambda invoke --function-name kwcc-tdz-data-fetcher-prod \
  --cli-binary-format raw-in-base64-out --payload '{"check_only": true}' /tmp/check.json
cat /tmp/check.json
```

The result must show `"signed_in": true` and more than 0 `events_with_results`. ZwiftPower signs in through zwift.com, so use the email and password of a Zwift account. If the check fails, save the login again. You are asked for the password:

```bash
uv run python scripts/aws_setup.py save-login --username YOUR_ZWIFT_EMAIL
```

ZwiftPower shows no results without a login. If the sign-in fails during the tour, the last standings stay on the website. The alarm is raised after 3 failed runs in 15 minutes.

## 3. Set up alerts

No one receives the alarms until an address is subscribed and confirmed:

```bash
aws sns subscribe --protocol email --notification-endpoint YOUR_EMAIL \
  --topic-arn "$(aws cloudformation describe-stacks --stack-name KwccTdzProdComputeStack \
    --query "Stacks[0].Outputs[?OutputKey=='AlertsTopicArn'].OutputValue" --output text)"
```

## 4. Confirm the rules

Confirmed by the club's 2027 announcement or by the site owner:

- rides starting at 17:00 or 18:00 UTC on a Monday get a 1 minute penalty, on every stage
- races do not count for any stage, only group rides
- "Ride Together" events do not count, because Zwift keeps everyone in one bunch
- a rider who misses a stage takes the slowest time in their group and stays in the general classification
- the handicap is added once to the overall total, not for each stage
- make-up week rides do not count
- the site is labelled unofficial, and links to tdz.kwcc.uk for the official results

Still to confirm:

- the handicap minutes for each group in 2027. The site uses the defaults in step 5
- whether a change of handicap applies to every stage or only from the stage it is made. The site can do either, as described in step 5
- that a rider who signs up late takes the slowest time for each stage they missed. This is how the site works now

In 2026, stage 3 had no Monday penalty and stage 5 also had one on Tuesday. The 2027 announcement mentions neither, so they are not carried over.

## 5. Add the riders

This can be done after the tour starts. Events are captured without it, and riders are scored when they are added.

Save a CSV file as `data/riders.csv` with these columns: `Name`, `ZwiftPower ID`, `Handicap Group` (A1 to A3 or B1 to B4), `Guest` (Y or N), `Gender` (M or F). A row without a handicap group is left out. Do not commit the file, because this repository is public.

```bash
uv run python scripts/aws_setup.py upload-riders
```

If there is a different rider list in the project's main folder, nothing is uploaded. Delete the old one, or add `--file data/riders.csv`.

To score stages that closed before a rider was added:

```bash
aws lambda invoke --function-name kwcc-tdz-data-fetcher-prod --invocation-type Event \
  --cli-binary-format raw-in-base64-out --payload '{"stage_override": "all"}' /tmp/all.json
```

### If the minutes for a group change

The default minutes are: A1 10, A2 5, A3 0, B1 15, B2 10, B3 4, B4 0. If these are right for the season, do nothing.

To use others, save them as `data/handicaps.json`. Include all 7 groups, in minutes. Part minutes such as 4.5 are allowed:

```json
{"A1": 10, "A2": 5, "A3": 0, "B1": 15, "B2": 10, "B3": 4, "B4": 0}
```

Then upload the file. It is checked first, and is not uploaded if there is a mistake:

```bash
uv run python scripts/aws_setup.py upload-handicaps
```

The website updates at the next run, usually within 5 minutes. The new minutes apply to every stage of this season. Each season has its own file, and a season without one uses the defaults.

### If a rider's handicap changes

Choose one of these, then upload the riders again:

- to apply the change to every stage, replace the group in the `Handicap Group` column
- to apply it from stage 2, keep the `Handicap Group` column as it is and add a `Handicap Group From Stage 2` column. Put the new group there, or leave it blank for riders whose handicap has not changed

You can switch between the two at any time. The website updates at the next run, usually within 5 minutes. The final standings are the same either way, because the handicap is added once. Only the standings after earlier stages, and the group shown on their pages, are different.

## 6. Check the first results

The first group rides finish from about 17:00 UTC on 4 January. Check stages 1a and 1b against ZwiftPower that evening. New times should reach the website within about 5 minutes of appearing on ZwiftPower.
