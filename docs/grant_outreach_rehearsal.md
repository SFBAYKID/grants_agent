# Grant outreach rehearsal

Grant rehearses in `#monarch-bot-playground` with fictional awards, people, email addresses and inbox activity. Google Sheets, Google Docs and playground Slack posts are real. The rehearsal works without Salesforce, a Gmail token, ZoomInfo credits or a NeverBounce key.

## Daily behavior

One Pacific weekday tick reads a paginated award feed, assigns each award to the following Monday's campaign, and researches up to 45 organizations in oldest-first order. A backlog carries over. The fixture database includes districts, cities, counties, libraries, faith organizations and nonprofits. The opening batch contains 174 awards, followed by 15–23 per simulated weekday. The simulation calendar counts Monday through Friday, including holidays.

Grant looks up each organization by name and domain, retrieves its people, checks their addresses, and records the evidence behind each contact choice. The fixture includes named applicants, unlisted applicants, missing executives and invalid addresses. Incomplete three-person teams stay on research hold. The sender and all three recipients are frozen before a campaign starts.

| Wave | To | Copied | Timing |
|---|---|---|---|
| 1 | Operational lead or named applicant in that role | — | From the campaign's Monday, subject to capacity |
| 2 | Department lead | Wave 1 contact | One sending weekday after the first receipt |
| 3 | Executive sponsor | Both earlier contacts | Two sending weekdays after the second receipt |

The daily target is **130 messages** over three senders, with **50 maximum per sender**. Each To/CC envelope counts as one message. Due follow-ups take priority; excess work retains its place. Every tick checks the fake inbox first. A human reply stops that organization's sequence and appears in the playground thread. Automatic replies, opt-outs and bounces stop the sequence and appear in the ledger. Operators can see the current status without approving each email.

## Run and inspect

Use a dedicated private directory. The two SQLite files contain the fictional provider records and the separate campaign history. The worker calls the fixture endpoints over HTTP on a temporary Unix socket accessible only to the current OS user. Its mail endpoint records an idempotent receipt and accepts only verified addresses in the fictional directory. There is no live-email switch in this rehearsal.

```sh
python -m grant_watch.rehearsal --db secrets/grant-rehearsal/campaign.sqlite3 --dry-run
python -m grant_watch.rehearsal --db secrets/grant-rehearsal/campaign.sqlite3 --start 2026-11-16 --through 2026-11-30
python -m grant_watch.rehearsal_publish --db secrets/grant-rehearsal/campaign.sqlite3 --dry-run
```

The example advances an initial fictional history to November 30. Subsequent unattended ticks omit both dates and process missing weekdays up to the current Pacific date. An interrupted day resumes before publication. Keep the campaign and provider databases together.

On the single designated publisher, run the tick, then run the publisher with `--publish` only on success. It needs the Monarch Grant Exports drive setting, the Grant Sheets service account, and Grant's bot credential for the playground. Pin the campaign's stored `rehearsal_identity.publication_id` to `GRANT_REHEARSAL_PUBLICATION_ID` and its host and resolved database path to `GRANT_REHEARSAL_PUBLISH_AUTHORITY` (`hostname:/absolute/path/campaign.sqlite3`). Preserve the publication receipts during a host move and retire the old publisher. Uncertain creations hold for reconciliation. Retrying a settled date preserves its receipts.

The Awards tab records the fictional site, proposed work, operating detail, review milestone and comparison site where one was named. Each wave asks about a different decision: day-to-day operation, department planning, or executive approval. Current drafts appear first in the Wave tabs. Earlier simulated sends and their receipts retain their original text. The Doc previews one organization's award-specific sequence.

The original playground post links to the campaign materials. Each weekly cohort gets its own card. Active campaigns use a green indicator, upcoming campaigns are labeled separately, and completed campaigns use a checkered flag on gray when the last eligible wave settles. The card shows held or stopped organizations separately. Its thread contains spaced wave highlights and human responses. Repeated publication updates the same cards.

## Live integration boundary

The fixture contracts cover award discovery, exact-organization contact search, enrichment, email verification, sending and replies. The rehearsal never calls the live provider adapters. Connecting real sources requires matching their response formats, authentication, capacity, consent and suppression rules and testing controlled internal delivery. A rehearsal receipt is evidence of simulated delivery only. Production Slack and live outreach are configured separately.
