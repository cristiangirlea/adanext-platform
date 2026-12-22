# 0029: Copy the audit records outside the cluster every 15 minutes, checked and encrypted

**Status:** Accepted. Adds to [0027](0027-audit-record-before-the-call.md), whose records stay on one
volume for each replica.

## Context

Whoever can delete a volume in the cluster can delete the only record of who called what. The hash chain
shows a changed record only while the rest of the trail, or the log with its daily hashes, is there.
Companies that must prove access for years need the records in a place the cluster cannot change.

## Decision

- **The records are copied, not sent on by the access service.** A call waits for its own disk only, never
  for a remote place, and the service keeps no way out of the cluster. Up to 15 minutes of records are
  only in the cluster.
- **A job for each replica, on that replica's node,** since only there its volume can be read. It mounts the
  records read-only and keeps how far it came in one small folder beside them.
- **Checked before it leaves.** The job remembers the last copied record of each day. It checks the whole
  newest day at every run, and the last record of each day before it. A day that no longer holds its copied
  record is copied again whole, so both versions are kept. A chain that is broken fails the job, and the
  alert fires.
- **The same encryption, upload and separation as the backups**
  ([0028](0028-encrypted-backup-copies-outside-the-cluster.md)), with a Secret, key and destination of
  their own. Whoever reads audit records need not be able to restore the users.
- **How far the copies reach counts for one destination and one certificate.** When either changes,
  everything that is still on the volume goes out again. It is remembered only after the upload. A run
  that sees that another one ended meanwhile keeps the other's state. A failure in between, or two runs
  that end at the same moment, upload some records twice, never skip one.
- **No name is ever written twice.** Each ends with a part of the encrypted bytes' own hash, so a copy that
  was cut short blocks nothing, also where the storage forbids deleting it.
- **The service reports the time** of the last complete copy with its other numbers, so no push
  endpoint is needed. `AccessAuditCopyOverdue` fires after two hours, and
  `AccessAuditCopyMissing` when only some replicas report a time.
- **One command joins the copies** into the files the trail's own check reads, and names those that do
  not fit. It says when they do not begin at record 1, or at the one the operator expects: the chain alone
  cannot show that the first copies are missing.

## Consequences

- Someone with the rights to change the cluster can still stop the copies, or change records in the
  15 minutes before they leave. The first raises the alert. Copies that left are safe only where the
  storage itself refuses changes, so the README asks for a retention lock.
- Encrypting for a certificate does not prove who made a copy. The hash chain and the day's hashes in the
  log do.
- While a replica cannot be scheduled, its job waits as well, and its time of the last copy is not
  reported: `AccessReplicasMissing` fires then. When the volume is full before the first run, the alert on
  the volume does.
- A record changed inside an older day, without its later hashes, is not noticed by the job. The trail's own
  check shows it, and the copy at the destination holds the original.
- When no replica's job ever ran, nothing alerts, as nothing says that copies were wanted. The README has the
  operator run the first one by hand.
- Records that expire before they were copied are lost; the job's log says which.
