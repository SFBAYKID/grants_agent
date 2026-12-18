# Provision Grant's school outreach mailboxes

## Current instruction for the browser agent

Chase assigned the three existing `monarchconnectedhq.com` mailboxes to Grant on November 25, 2026. Beep's senders use `monarchconnectedus.com`. The [Email Automation handoff](https://monarch-pon5011.slack.com/archives/C0B02721MNK/p1795645200071379) records the assignment.

| Grant mailbox | Roster owner | Smartlead account |
|---|---|---|
| kerry@monarchconnectedhq.com | Kerry | [26890875](https://app.smartlead.ai/app/email-account/26890875/overview) |
| anthony@monarchconnectedhq.com | Anthony | [26890834](https://app.smartlead.ai/app/email-account/26890834/overview) |
| brett@monarchconnectedhq.com | Brett | [26890860](https://app.smartlead.ai/app/email-account/26890860/overview) |

On November 25 Smartlead showed November 19 as the enable date, 56 recent warm-up sends per mailbox and zero assigned campaigns. Keep the existing warm-up running. OAuth enrollment can proceed during warm-up. Live outreach requires fresh evidence of 30 continuous days for each inbox, an internal seed with aligned authentication, and mailbox consent.

## Setup checklist

1. **Use the owned domain.** GoDaddy registered `monarchconnectedhq.com` on November 18, 2026. Registration and mailbox purchase are complete.
2. **Use Monarch Google Workspace.** Monarch Admin lists `monarchconnectedhq.com` as a secondary domain of `monarchconnected.com` and the three HQ users as active. Signed in as `chase@monarchconnected.com`, Cloud Resource Manager lists Grant’s existing [grant-exports project](https://console.cloud.google.com/home/dashboard?project=grand-highway-502523-v6) under Monarch. Use this project for the dedicated Grant Gmail desktop client and its Internal audience. Gmail enrollment is paused.
3. **Verify authenticated mail.** Check the active Gmail MX records for the HQ domain. Publish a single SPF policy authorizing the actual sending infrastructure (Google-only example `v=spf1 include:_spf.google.com ~all`). In Apps → Google Workspace → Gmail → Authenticate email, select the new domain, generate a 2048-bit DKIM key, publish the selector and public TXT, then start authentication. Google advises allowing 24–72 hours after Gmail activation for key generation. Publish a DMARC TXT at `_dmarc` with a monitored report address, beginning with the approved monitoring policy. Verify authoritative and public DNS, then deliver one internal seed from each account and inspect the original headers for SPF, DKIM and aligned DMARC passes. Record dates and sanitized results. [Google DKIM instructions](https://knowledge.workspace.google.com/admin/security/set-up-dkim)
4. **Document existing warm-up.** Use each linked Smartlead account above. Capture the actual start time in UTC and the latest observation time. Keep unknown timestamps null until confirmed. Use only the warm-up facility. Leave prospect campaigns disabled. Verify continuing activity per mailbox and log interruptions. Require **30 full days of documented warm-up per mailbox** plus current DNS and mailbox health before prospect outreach. Domain purchase, OAuth consent and registration age do not start this clock. A mailbox with missing evidence stays warming. Keep ongoing low-volume warm-up per Monarch's playbook. No Smartlead API key is needed for console setup. If a future worker reads health through the API, create a dedicated Grant integration if supported and scope its access before storing the key.
5. **Authorize Google in the sending application.** Bind each OAuth identity to exactly one approved mailbox and rep Slack ID. Use a Grant-specific internal Google Cloud project/OAuth client for a dedicated sender, enable the Gmail API, configure consent, and register the callback required by the selected client type. Use a loopback redirect for a native desktop bootstrap or the approved HTTPS callback for a web client. Request offline access, verify `users.getProfile("me").emailAddress` matches the intended address, and test refresh for all three. Grant requests `gmail.send` and `gmail.readonly`. Set `GRANT_GMAIL_OAUTH_CLIENT_PATH` to the private desktop client JSON and `GRANT_GMAIL_TOKEN_DIR` to the private token directory. Use `python -m grant_watch.school_outreach --authorize-mailbox ADDRESS` for each configured mailbox. Grant’s Salesforce roster emails remain the reps’ primary addresses. A sending-mailbox mapping is a separate identity. OAuth is per user. Use the existing Monarch Grant Exports drive and its configured Sheets service account for tracking. [Gmail scopes](https://developers.google.com/workspace/gmail/api/auth/scopes)
6. **Authorize ZoomInfo.** In the licensed Monarch account confirm written entitlement for this Grant application, contact search, contact enrichment and the business-email field. Check included credits, shared consumption, overages and reset date. Request an OAuth client for Grant if the current Grant client already in use cannot serve this deployment. Store its values as `ZOOMINFO_CLIENT_ID` and `ZOOMINFO_CLIENT_SECRET`. The grants operator binds the actual account to the existing account-wide `ZOOMINFO_CREDIT_LEDGER_PATH` and sets `ZOOMINFO_MONTHLY_CREDITS`. Creating a second application sharing one vendor pool does not create a second budget. Confirm a free search first. Grant’s existing approved ZoomInfo pull owns paid enrichment. Preserve the vendor provenance and opt-out status.
7. **Authorize NeverBounce.** In the account dashboard create a Grant-specific API application key for single-address verification and record its account, restrictions and authorized balance. Store as `GRANT_NEVERBOUNCE_API_KEY`. Quote credits and any minimum purchase before billing. Set the approved `GRANT_NEVERBOUNCE_MONTHLY_CREDITS`; the default permits zero new checks. The grants operator adds the `neverbounce` account binding to the private paid-provider capability, retaining the existing authority ID and all existing Firecrawl/ZoomInfo bindings and ledgers. Set `GRANT_NEVERBOUNCE_LEDGER_PATH` to one absolute private file in the grant tenant outside the checkout. For a new ledger only, run `python -m grant_watch.school_outreach --init-verification-ledger`. Never reset a live ledger for testing. Only the operator handles host changes. Ask for the balance in the console before and after the approved single-address test. A catch-all result does not confirm an individual inbox. [NeverBounce verification and billing](https://developers.neverbounce.com/v4/reference/single)
8. **Connect the customer-domain file and Slack.** Set `GRANT_SCHOOL_CUSTOMER_DOMAINS_PATH` to an absolute private file in Grant’s tenant. The existing Email Automation job is documented as daily at 05:15 Pacific. It collects Account website domains and Contact email domains for Accounts with won Opportunities of record type `Verkada` or `Cloud_Team_SLED`. Grant can consume an authorized, atomically published copy in the same format. Alternatively the grants operator schedules `python -m grant_watch.school_customer_domains --execute` daily in Grant’s tenant using its existing Salesforce reader (`SALESFORCE_MY_DOMAIN_URL`, `SALESFORCE_CLIENT_ID`, `SALESFORCE_CLIENT_SECRET`). Configure one publisher per file. Check the refresh timestamp and test a known blocked customer and an unrelated prospect. Research and delivery read this file locally. ZoomInfo supplies contacts. Reuse Grant's Slack app in workspace `T01DFJLFKE3` with its existing `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_SIGNING_SECRET`, `SLACK_WORKSPACE_ID`. For an isolated rehearsal configure `SLACK_CHANNEL_ID=C0B02721MNK` (#monarch-bot-playground). Production uses `SLACK_CHANNEL_ID=C0BSDPM2KPB` (#grant_bot). Do not launch a second listener using the production Socket Mode app token for staging. For a separately running staging bot use its own app, tokens and state. The setup agent does not need Salesforce write credentials.
9. **Prove the workflow in the playground.** Use only fictional award data or explicitly approved internal seed addresses. Exercise duplicate events, zero or stale customer data, existing customer, ambiguous identity, paid lookup timeout, invalid/catch-all address, day 29 and day 30, human reply, opt-out, bounce, mailbox revocation and delayed send acknowledgment. Verify every approval, recipient, sender, Gmail receipt and thread on a controlled internal send after the mailboxes are provisioned. An accepted handoff is not a send receipt. Confirm Grant and Email Automation share Monarch’s current opt-outs, bounces and contact history immediately before every external send, including every CC. An unreadable suppression source or incomplete inbox scan holds the whole district sequence.
10. **Return a provisioning receipt.** List the verified Monarch Workspace primary domain, Cloud project and parent organization, app administrator, recovery owner, service-account identity, shared drive and test Sheet link. Then report the chosen domain, registrar receipt and renewal, mailbox owners, actual monthly charges, approved provider credit ceilings and overages, private secret reference names, connected Google account identities, DNS results, warm-up evidence and earliest eligible launch per mailbox. Mark pending work explicitly. The grants-ops-guardian controls the grant tenant deploy. The product owner authorizes enabling live prospect mail when the integration and 30-day evidence are in place.

**Worker handoff.** Supply the three mailbox addresses, roster owner Slack IDs and Smartlead mailbox IDs. The operator sets `GRANT_SCHOOL_FLEET_PATH` to their private JSON record, with each mailbox’s `continuous_warmup_started_at`, `checked_at`, `warmup_active` and `aligned_seed_passed`. Supply the approved `GRANT_SCHOOL_POSTAL_ADDRESS`, daily limit and live suppression feed path. Use `GRANT_SCHOOL_EMAIL_MODE=playground` for rehearsals and `GRANT_SCHOOL_SEND_ENABLED=0` through setup. Google Sheets is the tracker; the code has no Airtable dependency. Store the verified ZoomInfo and NeverBounce credentials in the tenant’s secret store. A domain registration or existing Smartlead subscription does not grant API access.

## Handoff status from the local setup check

- **Google Sheets verified in Monarch.** Grant’s existing service account can create files in the Monarch Grant Exports drive. The rehearsal Sheet contains five fictional districts and eleven simulated touches.
- **Existing credentials.** The local Grant configuration has a Salesforce reader and ZoomInfo client credentials. Confirm licensed ZoomInfo access and the shared credit budget before paid enrichment.
- **Gmail setup paused.** The local Gmail client path is unset. A Monarch-owned Internal client and separate authorizations from the three HQ mailboxes are pending. The private fleet configuration maps the verified inboxes to their roster owners.
- **Other providers.** Smartlead and GoDaddy opened signed in. NeverBounce needs authenticated setup. Chase directed Grant to use existing inboxes. No new domain order was submitted. Production sending is paused.

## Cost worksheet in US dollars

| Item | Cost basis |
|---|---|
| GoDaddy standard .com | Budget $22.99/year at ordinary renewal, about $1.92/month. First-year retail promotions have term/customer conditions. The selected name may be unavailable or premium. Use the actual cart. [GoDaddy prices](https://www.godaddy.com/resources/skills/how-much-domain-name-cost) |
| Three Workspace Business Starter users | $21/month with annual commitment ($252/year), or $25.20/month flexible. Existing seats, a different Workspace edition or reseller terms change the incremental cost. [Google billing](https://knowledge.workspace.google.com/admin/billing/compare-flexible-and-annual-fixed-term-payment-plans) |
| Smartlead warm-up | Additional mailbox fee can be $0 on an existing eligible plan. A new Base plan starts at $39/month. Confirm existing plan capacity. [Smartlead plans](https://helpcenter.smartlead.ai/en/articles/439-smartlead-pricing-plans) · [Warm-up and mailbox policy](https://www.smartlead.ai/faq) |
| NeverBounce | One credit per new single-address call, including duplicates. The local ledger reuses fresh results. For 100 districts and two people per district, budget up to 200 first-pass checks, plus replacements. Obtain the current pack price/minimum in the dashboard; a credit is not a dollar price. [NeverBounce billing](https://developers.neverbounce.com/v4/reference/single) |
| ZoomInfo | Contract quote required. Grant’s GTM implementation budgets one credit per returned enrichment record. Verify current entitlements and shared allocation; 200 purchased contacts would require up to 200 credits under that contract. [ZoomInfo pricing](https://www.zoominfo.com/pricing) |

**Planning total** at ordinary domain renewal, existing Smartlead and three new Starter seats: $22.92/month annualized, or $27.12/month flexible. A new $39 Smartlead plan brings those to $61.92 or $66.12/month. Annual equivalents with annual-commitment Google seats are $274.99 or $742.99. These are fixed-cost estimates before usage, taxes, model calls, hosting changes and any new ZoomInfo contract. The warm-up month incurs the mailbox and warm-up charges even with zero prospect mail.

## Local worker and launch checks

Use `python -m grant_watch.school_worker --dry-run --db PATH` against a migrated Grant database. Preview counts candidates without opening a provider connection. Each execution processes at most `--limit` new candidates and `--limit` existing sequences. Playground mode uses fictional mailboxes.

The worker reads `GRANT_SCHOOL_SUPPRESSION_PATH` before sending. The feed requires a timezone-aware `checked_at` within the past hour, `complete: true`, and arrays named `unsubscribes`, `bounces`, and `contacted`. Plain addresses block outreach. To identify a follow-up within the same campaign, a contacted entry must include `address`, `sender`, `sequence_id`, and the confirmed Gmail `message_id`. All four must match Grant's receipt.

Before launch, verify that both agents exchange suppression and contact records. Reconcile uncertain paid calls, Slack posts, and Gmail sends against provider receipts before retrying. The playground status card and Excel workbook were demonstrations. The native worker currently posts district approval cards. Campaign-wide reporting and spreadsheet updates still require integration.

## Inbox access and interested replies

On the first executed production worker pass with candidates or active campaigns, Grant
DMs each verified roster owner a Gmail link and their assigned HQ address. Google handles
sign-in. The link grants no access by itself. Verify each rep can open that account using
their own Google access before launch. Never include passwords or tokens in Slack.
Playground and dry-run passes skip introductions.

A reply pauses the district immediately. Only explicit interest, such as a request for
pricing, a conversation, or more information, triggers a mention in the campaign thread
in #grant_bot. The link targets the actual receiving Gmail mailbox and thread. The note
uses fixed wording and does not quote the original message. Automatic replies, ambiguous
messages, opt-outs, declines, and delivery notices stay quiet. Opt-outs, declines and
permanent bounces also suppress the address in Grant. This local table does not update
other products. Later interest from a different person can still surface.

Classification is conservative and English-language. Some positive replies may stay
silent. The Gmail inbox remains authoritative. No model calls, new email sends or new
permission grants are part of notification handling.

Migration 52 records introductions and alerts in school_notifications. A posting row
without a confirmed Slack timestamp needs reconciliation against Slack before retry.
A pre-migration reply with no classification stays stopped. A pending alert waits for
a successful inbox scan so a newer opt-out can cancel it. Use the offline
tests/test_school_interest.py checks before any controlled test with live accounts.

## December 2026 shared drip schedule

Grant's production school worker reserves at most 20 messages per Pacific weekday
starting December 21, 30 starting December 28, 40 starting January 4, and a
maximum of 50 from January 11, 2027 onward. The window runs from 8 a.m.
until 5 p.m. Pacific. All three mailboxes and all waves share the limit. The
minimum time between reservations is 27 minutes, 18 minutes, 13 minutes 30 seconds,
then 10 minutes 48 seconds in the respective stages. A missed slot does not permit a burst. An uncertain send consumes
capacity until reconciled. The per-mailbox limit remains an additional ceiling.

GRANT_SCHOOL_AUTOMATIC=1 opts eligible unposted drafts into automatic delivery
after authorized contact research. Leave it unset for individual approvals.
GRANT_SCHOOL_SEND_ENABLED remains a separate switch. Paid research still
requires owner approval. Only verified, distinct contacts qualify for automatic
waves. Start with the operations lead, then the department head and executive sponsor.
Skip absent roles. Never copy earlier recipients or deliver twice to an address. Check
replies, customer history, prior outreach, suppression and mailbox readiness
before sending. Hold the four December 17 pilot domains outside this workflow.

The production pilot monitor has its own ledger and checks only the four
original Brett threads. It cannot initiate email or schedule follow-ups.

## Gmail activity verification

Run `python -m grant_watch.school_activity --execute` every six hours under flock, including weekends.
Without the flag this is a preview. It stores paired Gmail timestamps in the private fleet file.
The Dec 17 console check confirmed the local-write tag on all three mailboxes. Gmail indexes it
on incoming messages. Independently require automated Sent metadata matching the observed mailbox,
OOF header and message ID signature. A Grant send cannot count. This measures ongoing traffic,
not provider switch status or inbox placement. Keep the console enable flag and aligned seed checks.
A missing completed Pacific day, stale signal in either direction, scan error, or span under 720
hours holds sending. Historical pairs are cached per address. No Smartlead API or model calls.

## Reviewed nonprofit directories

The research tracker includes recent nonprofit subawards, often for churches and private schools.
NCES public district IDs are unsuitable for those records. Only reviewed source-item and official
directory pairs in `school_directory.SITES` qualify for this path. Each needs an exact state,
campus, role, parent award and subaward locator. The first binding is Loretto Academy, TX, IT
Manager only. No higher IT role is confirmed. Other organizations stay research-only.

Run `python -m grant_watch.school_directory --execute` after research each weekday. It rechecks
current evidence, customer names/accounts/domains, prior mail and Beep history, then spends at
most one cached NeverBounce verification per address. No ZoomInfo. The directory receipt is
distinct from a Slack approval. Run `python -m grant_watch.school_worker --prepared-only --execute`
under a lock for these sequences. Omitting --execute previews either job. The worker monitors
replies independently of send readiness. Delivery requires the automatic mode, verified fleet,
current directory, exclusions, unchanged contacts, weekday window and shared pacing. The
tracker shows queued text on the appropriate wave tab. Never infer other recipients.

When delivery preflight is held or outside the window, use
`python -m grant_watch.school_worker --monitor-only --execute` under the same lock with sending
disabled. It reads only attempted directory sequences and exits before staging or dispatch.

## Free site research

Run `python -m grant_watch.free_sites --execute` on weekdays under a lock, before tracker refresh.
Set GRANT_SITE_CACHE to the same private absolute JSON file in both jobs. The default batch
checks up to 40 uncached organizations, with seven-day reuse. Direct candidate pages and the
public Wikidata official website field feed a read-only Beautiful Soup pass. No paid search,
model calls, automated domain promotion or recipient enrollment. The tracker displays candidates
and review holds in Contact status. A website or same-domain address alone cannot authorize mail.

## Autonomous qualification

After each free site pass, run `python -m grant_watch.auto_qualify --execute` under a single
non-overlapping lock in the school environment. Use --preview for public evidence, Salesforce,
suppression and mailbox history reads without enrollment or paid checks. Without a flag it
performs no operations. Leave email sending disabled for this job. The separate prepared-only
worker still controls dispatch and the Slack sync owns publication.

The default batch takes 20 distinct candidate domains, newest eligible award first. It reads
the local seven-day discovery cache and rechecks candidate origin. NSGP uses exact USAspending
parent and subaward, name, award date, positive amount and full recipient street, city, state
and ZIP on the official page. SVPP requires a fresh official NCES website match. Published
same-domain staff mailboxes require corroborating staff names, titles and a single role per
block. Prefer a facilities manager over a coordinator, then a matching department director
and an executive. With no published manager or coordinator, a single verified operational director can start. Ambiguous directors stay on hold. No invented addresses or paid search.
NeverBounce remains capped at 500 checks monthly and reuses its ledger. Holds retry after
24 hours. Grant records the directory, role, contact and award and repeats the evidence check
before each wave. Changes stop delivery. The original Loretto pilot remains separately bound.

## Filling weekday capacity from earlier awards

Directory outreach reviews untried organizations newest first, then retries expired holds
in order of retry date. The tracker displays up to 900 research rows. Qualification scans
beyond that display limit. The new-award Slack alert cutoff remains unchanged.
For older USAspending obligations, NSGP research goes back 365 days and SVPP up to three years
when the documented spending window remains open. Older obligations must have a positive
amount. Only the paired historical import flags on dated obligations are accepted alongside
normal records. Suppression alone, stale confirmation, expired funding and contact blocks
still stop outreach. First contact asks whether planning is ongoing.

Discovery and qualification may run on weekends. The review publisher continues refreshing
actual activity while adding role-only examples on weekdays. Sending remains weekday only.
A district department path is only a starting point on the exact NCES host. Confirm
the organization name, published named role and email and repeat these checks before mail.

The shared worker releases slots from 8 a.m. Pacific at the day's average interval.
A five-minute polling delay does not move all subsequent slots. An independent minimum
spacing of the interval minus five minutes prevents catch-up bursts. Uncertain sends
consume capacity. All existing delivery and mailbox gates still apply.

The public school site lookup requests only organization name, state and website from
[USAC’s basic information directory](https://opendata.usac.org/resource/jp7a-89nd.json).
It requests no contact fields. A match supplies only a website hint for an existing,
independently verified USAspending award. Each job shares one lookup across the batch.
Ambiguous URLs stay excluded. The free Wikidata fallback and live campus, staff, customer,
prior outreach and verification checks remain in effect.
