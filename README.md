<p align="center">
  <img src="Snovfall.webp" alt="SnovFall Cover Art" width="100%" />
</p>

# SnovFall

A command-line tool for pulling email addresses for a company's domain from the
[Snov.io](https://snov.io) Domain Search API. Its defining feature is that it
**estimates the credit cost up front and asks for confirmation before spending
anything** - so you always know what a lookup will cost before it charges your
account.

Given a domain, the tool can retrieve either:

1. **Validated prospect emails** - named people at the company (first name, last
   name, position) whose email addresses Snov.io has verified.
2. **All domain emails** - every address Snov.io holds for the domain,
   unverified.

Results are written to a CSV file. Company details from the lookup, such as
industry, size and related domains, are shown on screen and saved as JSON.

Hunter.io and ZoomInfo are available as optional, non-priority extra sources (off by default, see below). Snov.io stays the primary source.

---

## How it works

Every run follows the same shape:

1. Authenticate using your Snov.io client credentials.
2. Look up the domain to read how many prospects and emails Snov.io has.
3. Show the estimated credit cost for each retrieval option.
4. Wait for your confirmation, then retrieve and save to CSV.

---

## Requirements

- Python 3.6 or newer
- The [`requests`](https://pypi.org/project/requests/) library
- A Snov.io account with API access (client ID and client secret)

Install the dependency:

```bash
pip install -r requirements.txt
```

---

## Credentials

The tool needs your Snov.io API client ID and secret, which you can generate in
your Snov.io account under the API settings.

The recommended way to supply them is via environment variables:

```bash
export SNOV_CLIENT_ID=your_client_id
export SNOV_CLIENT_SECRET=your_client_secret
```

Alternatively, pass them on the command line with `--client-id` and
`--client-secret`. If neither is available, the tool exits with an error rather
than making any calls. Passing the secret on the command line can leave it in shell history and process listings, so prefer the environment variables.

---

## Usage

```bash
python SnovFall.py DOMAIN [options]
```

`DOMAIN` is the company domain you want emails for, e.g. `example.com`.

By default the tool runs in **ask** mode: it looks up the domain, prints the
estimated cost of each option, and prompts you to choose. For example:

```bash
python SnovFall.py full-lab.com
```

produces something like:

```
Authenticating with Snov.io...
Looking up 'full-lab.com' (this initial lookup costs 1 credit)...

============================================================
Company:  Full Lab  (full-lab.com)
  Prospect profiles found:        142
  Total domain emails found:      318
  Industry:                       Computer Software
  Employees:                      51-200
  Related domains (same name, other TLDs; ownership not confirmed):
    full-lab.net
============================================================

Estimated credit cost for each option:

  [1] VALIDATED emails only (verified prospect emails)
        up to 150 credits
        (upper bound - you're only charged for prospects with a
         green/yellow email; no charge when none is found)

  [2] ALL domain emails (unverified, everything on the domain)
        7 credits
        (318 emails at 1 credit per 50)

Note: credit values are Snov.io's billing unit; dollar figures
(if shown) depend on your plan's per-credit rate.
============================================================

Choose an option - [1] validated only, [2] all emails, [q] quit:
```

To look only for certain roles, filter by job title:

```bash
python SnovFall.py full-lab.com --mode validated --title "IT Manager" --title "System Administrator"
```

To learn more about the people found, add either or both lookups:

```bash
python SnovFall.py full-lab.com --mode validated --profiles --job-history
```

Each one runs after the emails are in, shows its own cost, and asks before
spending anything.

Choosing an option asks for one final confirmation before any credits are spent,
then writes the results to a CSV.

### Options

| Option | Description |
| --- | --- |
| `--client-id ID` | Snov.io client ID (defaults to `SNOV_CLIENT_ID`). |
| `--client-secret SECRET` | Snov.io client secret (defaults to `SNOV_CLIENT_SECRET`). |
| `--mode {validated,all,ask}` | Skip the menu and run a specific mode. `ask` (default) shows costs and prompts. |
| `--credit-price PRICE` | Dollars per credit, to also show an estimated dollar cost (e.g. `0.039`). |
| `--out PATH` | Output CSV path. Defaults to `DOMAIN_validated_emails.csv` or `DOMAIN_all_emails.csv`, with a number added if that file already exists. A path given here is replaced if it exists. |
| `--yes` | Skip confirmation prompts. Use with care - this spends credits without asking. |
| `--title TITLE` | In validated mode, only look up prospects with this job title. Repeat it for more titles, up to 10. |
| `--profiles` | In validated mode, also look up location, skills and current roles. Up to 1 credit per person. |
| `--job-history` | In validated mode, also look up current and previous jobs with dates. Up to 1 credit per person. |
| `--max-prospects N` | In validated mode, stop after resolving `N` prospects (caps credit spend). |
| `--max-pages N` | In all-emails mode, stop after `N` pages of 50 (caps credit spend). |
| `--free-estimate` | Use the free email-count endpoint to estimate the "all emails" cost, then exit without spending any credits. |


## Output

Both modes write a CSV file. Each row is saved as soon as it arrives, so results
you have already paid for are kept if a run stops partway.

**Validated mode** columns:

| Column | Meaning |
| --- | --- |
| `first_name` | Prospect's first name |
| `last_name` | Prospect's last name |
| `position` | Job title / role |
| `email` | The verified email address |
| `smtp_status` | Snov.io verification status (`valid` = green, `unknown` = yellow) |
| `source_page` | Where Snov.io found the prospect |

**All-emails mode** produces a single `email` column, since these addresses are
unverified and carry no additional metadata.

**`--profiles`** writes `DOMAIN_profiles.csv`, one row per person: name, email,
LinkedIn URL, location, country, industry, skills and current roles. It covers
people whose `source_page` is a LinkedIn profile.

**`--job-history`** writes `DOMAIN_job_history.csv`, one row per job: name, email,
`current` or `previous`, company, position, dates, company details and when
Snov.io last updated the record.

With `--out`, these two files take their names from that path instead. In every
CSV, a value starting with `=`, `+`, `-` or `@` gets a leading `'` so a
spreadsheet does not run it as a formula.

**Company details** are saved to `DOMAIN_company.json` when Snov.io has them, in
the same folder as the CSV. Related domains share the company's name under other
TLDs. They may belong to someone else, so confirm ownership before treating them
as in scope.

---

## Understanding the cost estimates

Snov.io bills in **credits**; the dollar value depends on your plan. In short:

- Initial domain lookup: 1 credit (only when it returns results).
- All domain emails: 1 credit per page of 50 (exact estimate).
- Validated emails: 1 credit per prospect with a verified email, plus 1 per page
  of 20 to walk the list. Shown as an **upper bound** - you only pay for prospects
  that yield a green/yellow email, so real spend is often lower.
- `--profiles` / `--job-history`: 1 credit per person found.

Cap spend with `--max-prospects` / `--max-pages`, or use `--free-estimate` first.

---

## Optional extra sources (off by default)

Snov.io is the primary source. Hunter.io and ZoomInfo are supported as optional
extra nets, both OFF unless you turn them on with their own flag and key. Each
writes its own CSV (`DOMAIN_hunter_emails.csv`, `DOMAIN_zoominfo_emails.csv`), and
a failure in one is reported and skipped, never fatal to the run. They can run with
or without Snov.io credentials, so SnovFall can act as a pure Hunter or ZoomInfo
front-end too. Each asks for a one-line confirmation before spending its own
credits (skipped with `--yes`).

### Hunter.io

`--hunter` pulls the domain's emails from Hunter.io's Domain Search: each address
with its type, confidence, verification status, department and seniority, plus the
org's email **pattern** when Hunter reports one. Hunter's REST API works on the free
plan (a free API key, ~50 credits/month), so it costs nothing to start; heavy use is
paid, and free keys return a small result window.

```bash
export HUNTER_API_KEY=your_key
python SnovFall.py full-lab.com --hunter                    # Hunter alongside the Snov menu
python SnovFall.py full-lab.com --hunter --mode validated   # with a Snov validated run
```

| Option | Description |
| --- | --- |
| `--hunter` | Turn on the Hunter.io source (off by default). |
| `--hunter-key KEY` | Hunter.io API key (defaults to `HUNTER_API_KEY`). |
| `--hunter-max-pages N` | Cap Hunter.io pages fetched. |

### ZoomInfo

`--zoominfo` searches ZoomInfo for the domain's contacts and enriches them to their
work emails (name, title, company). ZoomInfo's API is **enterprise and sales-gated,
with no free tier** - you need a paid package that includes the contact Search and
Enrich endpoints (a 403 means yours does not). Search is free; Enrich costs 1 credit
per record. Auth is OAuth client-credentials.

**This integration is wired to ZoomInfo's documented API shape but is UNTESTED** - no
live calls were made against it. Confirm it against your own account before relying
on it.

```bash
export ZOOMINFO_CLIENT_ID=your_client_id
export ZOOMINFO_CLIENT_SECRET=your_client_secret
python SnovFall.py full-lab.com --zoominfo
```

| Option | Description |
| --- | --- |
| `--zoominfo` | Turn on the ZoomInfo source (off by default). |
| `--zoominfo-client-id ID` | ZoomInfo OAuth client id (defaults to `ZOOMINFO_CLIENT_ID`). |
| `--zoominfo-client-secret SECRET` | ZoomInfo OAuth client secret (defaults to `ZOOMINFO_CLIENT_SECRET`). |
| `--zoominfo-max-records N` | Cap records enriched (limits credit spend). |

---

## Notes and limitations

- The tool only counts emails with an `smtp_status` of `valid` (green) or
  `unknown` (yellow) as "validated"; both are treated as usable.
- The free count endpoint (`--free-estimate`) does not work for webmail domains
  and cannot provide a prospect count for the validated estimate.
- Requests are spaced to stay under Snov.io's limit of 60 per minute. Validated
  mode needs at least two requests per prospect, so large companies take a while.
- If an email lookup fails, the tool prints a warning and carries on, then exits
  with a non-zero code. It stops after three failures in a row.
- Each async task is polled for up to 60 seconds before the tool gives up on it.
- If a domain has no prospects or emails, the tool prints a message and exits without writing a CSV file.
- Network or API errors surface as a clear message and a non-zero exit code;
  interrupting with Ctrl-C exits cleanly.

---

## Author

Fulcanelli Rosetta

## License

GNU Affero General Public License v3.0 (AGPL-3.0). See `LICENSE`.
