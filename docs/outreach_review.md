# Weekday outreach review

Run python -m grant_watch.outreach_review for a local read-only count. Use --execute
under a single-writer flock on weekdays after the real funding poll. Grant reads
its configured Salesforce reader and Sheets service account. The sole destination
is the native Grant | Outreach review and email history workbook on Grant Exports.
Pin its Drive ID in secrets/outreach_review.id and preserve the existing sheet IDs
0 through 5 for Research, Wave 1, Wave 2, Wave 3, Sent and Responses. These tabs
are replaced on refresh. Keep human feedback on the separate Review notes tab.

Selection covers verified recent USASpending SVPP and NSGP school and faith-sector
name matches. One representative award per name and state or NCES district appears.
The amount is the selected record, not a sum of subawards. Exclude direct matches
to won Verkada or Cloud Team SLED accounts, prior Grant outreach and claimed rows.
Name and linked-ID screening cannot clear aliases, parent accounts or prior contact
elsewhere. Every row is held. The first two eligible organizations receive proposed
copy and subsequent weekdays add up to two more while retaining eligible reviews.
These are role previews. They do not enroll, submit, approve or send. The Sent
and Responses views require the native school mail tables and show disconnected
when these do not exist. No model, paid lookup or Slack post runs on refresh.

Ask Grant for the outreach tracker in Slack to retrieve the pinned link. The
command does not grant Drive access or create a copy. A failed refresh leaves
the previous date visible. Reconcile the workbook before rerunning after a timeout.
