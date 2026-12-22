# 0028: Copy the identity backups outside the cluster, encrypted for a key the cluster does not hold

**Status:** Accepted. Adds to [0025](0025-scheduled-identity-backups.md), whose dumps stay in the
cluster and unencrypted.

## Context

The verified dumps are on a volume beside the database they protect. Losing the cluster or its disk
loses the users, the signing keys and every backup together. A dump holds all of the platform's
signing keys and password hashes, so whoever reads a copy can sign tokens as the platform. The place
a copy goes to is run by someone else.

## Decision

- **A second CronJob, not a step of the backup.** The backup job keeps no way out of the cluster. A
  destination that is down fails a copy, never a backup.
- **Encryption for a certificate.** The job encrypts with AES-256-GCM for the operator's RSA
  certificate (CMS, by the openssl in the database's own image). The private key never enters the
  cluster, and the job refuses a file with one. Any openssl opens a copy, with no tool of this platform.
- **Each step in a container of its own.** One reads the dump and the certificate, one the encrypted
  file and the destination's credentials, two the database's password. None can both read a dump and
  talk to the destination with its credentials.
- **Object storage through rclone,** from its pinned image: one tool for the storage services in use,
  configured by the operator's own file. Only TCP 443 outside the private ranges is open
  ([0019](0019-port-443-outside-the-cluster.md)).
- **Copies are only ever added.** Each name ends with a part of the encrypted bytes' own hash, so two runs
  never write one name. The job sends nothing when a whole copy of that dump is there, judged by its
  size, and never deletes. Expiry and locks belong to the storage, out of reach of a cluster
  someone broke into.
- **Optional, and then watched.** Without the Secret nothing runs and nothing alerts. The first run with
  one writes a row in a schema that backups leave out, so a restore of any age keeps it; from then on
  `IdentityBackupCopyOverdue` fires when the newest copied data is over 28 hours old, also when no copy
  ever arrived or the Secret is gone.

## Consequences

- Losing the private key loses every copy. The platform cannot check that the operator still has it.
- The encryption hides a copy and shows damage, but does not prove who made it: anyone can encrypt for a
  certificate. The checksum in the job's log, or on the volume, does while the cluster is there. After that
  nothing in the bucket does, whatever its locks: the operator must have kept the sums elsewhere.
- The containers of the pod share its network rules, so the step that reads the dump could reach port
  443 too. It has no credentials of the destination, but it is the database's image, which the
  backup job runs without any way out.
- The job confirms the size at the destination, not the content. Only opening a copy proves it.
- The dumps in the cluster stay readable to whoever can start a pod in the namespace, who can read
  the database as well.
- The volumes of metrics, logs, traces, dashboards and alert silences hold history only and are not backed
  up: a new cluster starts without it.
