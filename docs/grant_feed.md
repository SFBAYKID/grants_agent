# One-way Beep exclusions for Grant

The standalone Grant adapter runs alongside Beep. It reads the active data
directory selected by Beep and never changes its records, service or send rules.
Every five minutes it snapshots opt-outs, bounces, prior contacts, queued or
unresolved deliveries and copied addresses. It also uses the existing Salesforce
won-customer domain snapshot. Only keyed digests and timestamps travel over
a pinned, encrypted server connection. The receiver needs the per-export matching
key, so treat the snapshot as private. Never print addresses or snapshot contents.

Run the publisher as a separate locked job with Beep's core package on PYTHONPATH
and the application directory as the working directory. Pipe the output of
python grant_feed.py export into the restricted SSH destination. Pin the host
key, disable agent forwarding and accept only the designated forced command
python -m grant_watch.grant_feed receive PATH. Give the receiver a private
directory. Set GRANT_SCHOOL_BEEP_FEED to that absolute PATH on Grant.

Grant rejects malformed, missing, old or replayed snapshots. It holds all
delivery if the export is over 15 minutes old or the source customer list is
over 36 hours old. New addresses must pass the checks, including every CC.
Use the offline test suite for synthetic data. The only operational output
is aggregate counts. Disable the publisher job to stop updates and leave
Grant blocked once the snapshot expires.
