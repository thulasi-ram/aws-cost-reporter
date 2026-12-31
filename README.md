# aws-cost-reporter

Daily AWS cost report across an AWS Organization. Pulls from Cost Explorer in
the payer account, remembers what it said on earlier days in DynamoDB, uploads
a single-file HTML report to S3, and posts a Slack summary that links to it.

## Architecture

```
EventBridge (08:30 UTC = 14:00 IST)      Slack link, GET /r/{date}
        │                                        │
        │                                   API Gateway
        ▼                                        ▼
  Lambda (zip, python3.12) ── router.py ── link_handler.py: redirect to a
        │                                  fresh presigned URL
        ▼
  lambda_handler.py
        ├── Cost Explorer       ← 95 days, grouped by account+service
        ├── Organizations       ← human account names
        ├── S3                  ← HTML report
        ├── DynamoDB            ← cost history, past reports, facts, settings
        ├── SSM SecureString    ← Slack webhook, LiteLLM and link keys
        └── Slack webhook       ← Block Kit payload
```

One shared S3 bucket holds everything, organised by prefix:

```
<project-prefix>-aws-cost-reporter-prod/
├── tofu/
│   └── terraform.tfstate
├── lambda/
│   └── function.zip
└── reports/
    └── YYYY-MM-DD/
        └── report.html
```

## Prerequisites

- [uv](https://github.com/astral-sh/uv)
- [OpenTofu](https://opentofu.org) 1.6+
- `aws` CLI, authenticated as an identity with admin-ish rights in the payer
  (management) account — Cost Explorer, Organizations, Lambda, S3, DynamoDB,
  SSM, IAM, EventBridge, CloudWatch.
- `zip` on `PATH` (standard on macOS and most Linux).
- A Slack incoming webhook URL.

## Local run (no AWS deploy needed)

```bash
uv sync
AWS_PROFILE=root uv run cost_reporter.py
```

Writes `./report/report.html` (open it in a browser). Override the date:

```bash
uv run cost_reporter.py --date 2026-04-01 --output-dir ./out
```

## Deploy

One command does everything — bucket bootstrap, build, tofu init, tofu apply:

```bash
PROJECT_PREFIX=<your-prefix> AWS_REGION=ap-south-1 ./scripts/deploy.sh
```

- `PROJECT_PREFIX` (**required**) — prepended to every resource name. AWS
  reserves the `aws` namespace (SSM parameter paths, IAM names, etc.), so
  an unprefixed SSM path would be `/aws-cost-reporter-prod/...` and AWS
  would reject it with `No access to reserved parameter name`. `deploy.sh`
  and tofu both fail fast if it's missing.
- `AWS_REGION` (optional) — defaults to `us-east-1`. Flows through to both
  the tofu S3 backend and the AWS provider, so the bucket and all resources
  land in the same region.

The script is idempotent — safe to re-run on every code or infra change.

### First-time post-deploy

Set the real Slack webhook (tofu leaves a placeholder so secrets stay out of
git):

```bash
aws ssm put-parameter \
  --name "$(cd tofu && tofu output -raw slack_webhook_ssm_parameter)" \
  --value "https://hooks.slack.com/services/T.../B.../..." \
  --type SecureString \
  --overwrite
```

### What deploy.sh does, step by step

1. Computes the bucket name: `{prefix}-aws-cost-reporter-prod` or
   `aws-cost-reporter-prod` if no prefix.
2. Creates the bucket if missing; applies encryption, versioning,
   public-access-block, and a 400-day lifecycle rule on every run (all
   idempotent `put-*` calls).
3. Runs `./scripts/build.sh` (invoked via tofu `null_resource`):
    - `uv export` → pinned `requirements.txt` from `uv.lock`
    - `uv pip install --python-platform x86_64-manylinux_2_28 --python-version 3.12 --no-build`
      downloads Linux wheels directly into `build/package/` — no venv
      involved, no host-platform sdist fallback.
    - Copies the project's `*.py` modules and `web/` into the package.
    - Strips `tests/`, `__pycache__/`, `.pyi` to keep the zip lean.
    - `zip`s to `build/function.zip`.
4. `tofu init -reconfigure -backend-config=bucket=... -backend-config=region=...`
   — backend bucket is passed at init because the state lives in the same
   bucket (no chicken-and-egg).
5. `tofu apply -var=region=... [-var=project_prefix=...]` creates everything
   else.

### Subsequent deploys

```bash
PROJECT_PREFIX=<your-prefix> AWS_REGION=ap-south-1 ./scripts/deploy.sh
```

The `source_hash` on `aws_s3_object.lambda_zip` is keyed off the source
files (`*.py`, `web/`, `uv.lock`, `build.sh`) — if
none changed, tofu skips the upload.

## Resources

All provisioned by tofu except the S3 bucket:

| Resource | Notes |
|---|---|
| S3 bucket | **Bootstrapped by `deploy.sh`** (not managed by tofu). Holds tofu state, the lambda zip, and HTML reports under distinct prefixes. |
| `aws_s3_object.lambda_zip` | Uploads the zip. Keyed on source-file hashes to avoid plan/apply drift. |
| DynamoDB | `(pk, sk)` table — cost history (`pk=account_id`, `sk=date#service`), run markers (`pk="run"`), past reports (`pk="memory#report"`, `sk=date`) facts (`pk="memory#fact"`, `sk=account_id#service`), stored costs (`pk="costs#…"`) and settings (`pk="config"`). PAY_PER_REQUEST, PITR, 400-day TTL. |
| SSM SecureString | Slack webhook. Tofu sets a placeholder, `ignore_changes = [value]` so your real value survives. |
| Lambda (zip, python3.12) | Reads from S3. |
| API Gateway (HTTP API) | One route, `GET /r/{date}`, for the report links in Slack. Same Lambda. |
| IAM role + inline policy | CE, Organizations, S3, DynamoDB, SSM. |
| EventBridge rule | `cron(30 8 * * ? *)` — daily 08:30 UTC / 14:00 IST. |
| CloudWatch log group | 30-day retention. |
| CloudWatch alarm | Fires on ≥1 Lambda error in a 24 h window. |

## Operate

### Manual invoke (real AWS, real Slack)

```bash
aws lambda invoke \
  --function-name "$(cd tofu && tofu output -raw lambda_function_name)" \
  --payload '{}' \
  --cli-binary-format raw-in-base64-out \
  /tmp/out.json && cat /tmp/out.json
```

Override the report date (useful for backfills):

```bash
aws lambda invoke \
  --function-name "$(cd tofu && tofu output -raw lambda_function_name)" \
  --payload '{"date":"2026-04-01"}' \
  --cli-binary-format raw-in-base64-out \
  /tmp/out.json
```

Re-invocations always re-run the full pipeline and re-post to Slack.
DynamoDB and S3 writes are idempotent (PutItem / PutObject overwrite),
so the stored data stays clean across re-runs — only the Slack message
gets repeated, which is the point of a manual invoke.

### Tail logs

```bash
aws logs tail "$(cd tofu && tofu output -raw cloudwatch_log_group)" --follow
```

## Which day is reported

Cost Explorer lags ~24 h, so at run time T-1 is still being billed and
always reads low. The **report day is T-2**, the latest fully billed day, and
every comparison is made on it. T-1 is still shown, greyed out and labelled
*partial*, and is used for exactly one thing: **early signs**. Partial numbers
only go up, so if T-1 already clears the alert bar, the final figure will too.
Drops on the partial day are never flagged.

`--date` / `{"date": ...}` overrides the report day; the day after it is
treated as the partial day.

## Alerts

A change is news once (`alerts.py`):

| Kind | Meaning |
|---|---|
| New | Started on the report day, or grew by another 1.5x |
| Early sign | The partial day already clears the bar |
| Ongoing | Announced earlier; one quiet line for 7 days, then it is the usual level |
| Resolved | Came back to its usual level |
| Expected | Matches a fact somebody recorded (below); left out of Slack |

A change is a move of ≥30 % and ≥$5 against both the day before and the same
weekday last week, spend of ≥2x the 30-day average, a new service, or one that
stopped. Start dates come from replaying these rules over the 95 days already
fetched, so re-runs and backfills give the same answer.

## Memory

Two things the cost data cannot tell are kept in DynamoDB (`memory.py`):

- **Past reports**: alerts, headline figures and the AI analysis of each day.
  The next runs give the AI the last analysis in full and the opening
  paragraph of up to 6 more, so it follows up on advice instead of repeating
  it. A report only ever reads days before its own.
- **Facts**: what people know. A fact mutes matching alerts and is given to
  the AI.

```bash
aws lambda invoke \
  --function-name "$(cd tofu && tofu output -raw lambda_function_name)" \
  --cli-binary-format raw-in-base64-out \
  --payload '{"remember": {"service": "AWS Glue", "note": "Backfill until March",
              "until": "2027-03-31", "max_usd_per_day": 40}}' /tmp/out.json
```

`service` is the Cost Explorer name (hover a service in the report to see it).
Optional: `account_id` (default: every account), `until`, and
`max_usd_per_day`, above which it alerts again. Saving the same service and
account replaces the fact; an `until` in the past forgets it. This posts
nothing to Slack.

## Stored costs

Cost Explorer charges $0.01 per request, and most of what a report needs has
not changed since yesterday. What has settled is kept in DynamoDB
(`cost_store.py`) and not requested again:

| What | Stored | Fetched |
|---|---|---|
| Daily costs, 95 days | once a day is 5 days old | the last few days, every run |
| Monthly totals, 13 months | once a month is 5 days over | older months, first run only |
| Commitments, 90 days | a snapshot per week | weekly (1-2 requests per account) |

Savings Plan expiry dates are looked up on every run; that API is free. Gaps
after missed runs fill themselves, and if the table cannot be read the report
fetches everything. To ignore what is stored and replace it:

```bash
--payload '{"date": "2026-04-20", "refresh": true}'
```

Local runs have no memory unless given `--memory-table`, and never write to it. The
same option lets them read stored costs.

## Month figures, INR and tax

Month to date and the month estimate (spend so far, plus the remaining days at
the 7-day average) include AWS Support, and are shown pre-tax and with GST in
USD and INR.

## Settings: companies, exchange rate, tax

Which company owns each account, the monthly average USD/INR, GST and the
Support rate live in DynamoDB. Change any of them without a deploy:

```bash
aws lambda invoke \
  --function-name "$(cd tofu && tofu output -raw lambda_function_name)" \
  --cli-binary-format raw-in-base64-out \
  --payload '{"configure": {"companies": {"<account id>": "Company A"},
                            "usd_inr": {"2026-12": 96.1}}}' /dev/stdout
```

Only what you send changes, and the reply lists every setting. `gst_rate` and
`support_rate` are fractions (`0.18`). An empty company name ungroups an
account. Accounts with no company show under "Other accounts", and with no
companies at all the accounts are not grouped. A month with no rate uses the
latest earlier one, and the report says which. Defaults are in
`cost_context.py`. This posts nothing to Slack; the next report uses it.

## AI analysis (optional)

Goes through the LiteLLM gateway (OpenAI-compatible
`/v1/chat/completions`), not a provider key. Add to the SSM bundle:

```json
{
  "litellm_api_key":  "sk-...",
  "litellm_base_url": "https://litellm.example.com",
  "litellm_model":    "cheap"
}
```

The key and the address are required; without both, the report has no AI
analysis. The model defaults to `cheap`. `litellm_model` is a gateway alias, not a vendor model ID: to use another
model, point the alias at it in LiteLLM. Nothing here needs a deploy. For local
runs, set `LITELLM_API_KEY` and `LITELLM_BASE_URL` (and optionally
`LITELLM_MODEL`) in the environment.

Every dollar amount and percentage in the reply is checked against the data
sent to the model (`figure_check.py`): under a company's name only that
company's figures count, and only hourly figures may be called hourly. If some
do not match, the model gets one more try, and lines that are still wrong are
left out and logged. A wrong figure that equals another one gets through.

## What the Slack message contains

- **Totals**: the report day against last week, the 7/30/90-day averages, and
  month to date and estimate in USD and INR, with and without GST.
- **What changed**: new and early alerts first, then ongoing and resolved.
- **Per-account tables**: top 5 services by day, same day last week, 7-day and
  30-day average. Preformatted text, because Block Kit has no table.
- **Full report button**: a link that keeps working as long as the report
  exists (400 days).

## What the HTML report contains

One self-contained file at `reports/{date}/report.html`. Pages live in the URL
hash, so Back works and a page can be linked to:

- **Brief** (default): the day in a sentence, what changed, then burn
  and forecast. What changed has tabs: the changes, and the AI's analysis, burn
  drivers and actions (savings and recommendations). Burn and forecast is divided by company (from the context
  file) and shows the last two months, this month so far and estimated, and a 13-month
  trend line that starts at the same month last year (`burn.py`).
- **Costs** (`#costs`, or `#costs/<company>` to land on one): totals, month figures and a card per account, grouped
  by company. A card opens that account's page (`#account/<id>`) with a 30-day
  chart and a table of its top 15 services over 8 days and three averages.
- **Commitments** (`#commitments`): Savings Plans and Reserved Instances.

Percentages sit inside the cell they compare with: always the report day
against that figure, shown only when it is off by at least 10 % and $1.

## Tests

```bash
uv run --with pytest --with 'moto[s3,dynamodb,ssm]' pytest
```

AWS is mocked throughout; no credentials needed.

## Configuration

Tunables live at the top of `cost_reporter.py`:

- `LOOKBACK_DAYS = 95` — covers the 90-day avg plus buffer.
- `TOP_N_TABLE = 15` — services per account in the HTML table.
- `TOP_N_SLACK = 5` — services per account in the Slack block.
- `EXCLUDED_RECORD_TYPES = ["Tax", "Refund", "Credit"]`
- `MONTHLY_LUMP_SERVICES` — AWS Support tiers excluded from the daily view
  because AmortizedCost doesn't smooth them and they create false
  Appeared/Disappeared alerts.
- Alert thresholds are at the top of `alerts.py`.

Schedule lives in `tofu/main.tf` as `var.schedule_expression`:

```hcl
variable "schedule_expression" {
  default = "cron(30 8 * * ? *)"  # 08:30 UTC = 14:00 IST
}
```

## Design notes

**Why zip, not a container image.** Container images have a 10 GB cap but
add ECR, image tagging, and cold-start weight. A trimmed zip with
cross-platform wheels is smaller, simpler, and quicker to deploy.

**Why Block Kit for Slack, ApexCharts for the HTML.** Slack still gets a
pure Block Kit payload — no image blocks, no uploaded files — because
rendering charts in Lambda (matplotlib + seaborn + pandas + numpy +
pillow) pushed the unzipped package over the 250 MB limit and dominated
cold-start time. Charts live in the HTML report instead: the Lambda
emits one HTML file with the raw series inlined as JSON and pulls
ApexCharts from `cdn.jsdelivr.net` at view time, so Lambda stays tiny
and the report draws its charts in the browser. The Costs pages use small
hand-written SVG charts (`web/report.js`); only Commitments needs ApexCharts.

**Why no Vue / React.** The report is a static artefact with pre-computed
data. A framework would add a build step for no user-visible benefit; one
stylesheet and one script, inlined into the file, keep it self-contained.

**Why one Lambda, behind API Gateway.** Slack links must be re-signed on every
click, because presigned URLs die with the credentials that signed them. A
Function URL would need `lambda:InvokeFunction` granted to everyone, which
would let outsiders trigger reports. API Gateway is the only web caller
allowed in, and `router.py` sends web requests to the link handler only,
before any of the heavy report code is imported.

**Why one bucket.** State, the lambda zip, and reports all live together
under different prefixes. Avoids managing a separate state bucket, and
sidesteps the chicken-and-egg of storing tofu state in a tofu-managed
bucket: the bucket is bootstrapped by `deploy.sh` and intentionally not a
tofu resource.

**Why `PROJECT_PREFIX` is required.** AWS reserves the `aws` namespace —
parameter paths starting with `aws` hit `AccessDeniedException: No access
to reserved parameter name`, and IAM entities with `aws`-prefixed names
behave unpredictably. Rather than special-casing some resources and
leaving others to collide, the prefix prepends to every resource name
(`local.full_name`). Both `deploy.sh` and a tofu `validation` block on
`var.project_prefix` fail fast when it's missing.

**Why `x86_64-manylinux_2_28`.** Lambda Python 3.12 runs on Amazon Linux
2023 (glibc 2.34). Newer packages (numpy, contourpy) stopped shipping
`manylinux2014` wheels, so we target a modern glibc baseline that Lambda
satisfies.

**Why `uv pip install --no-build`.** Without it, uv falls back to building
sdists from source for the host platform (macOS arm64) when it can't find
a matching wheel — which then fails with "wheel not compatible with
target". `--no-build` surfaces the real problem (missing wheel) instead of
hiding it behind a broken build.
