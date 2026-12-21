# 0025: The identity database is backed up daily by a job that restores each dump before it counts

**Status:** Accepted for the local profile.

## Context

The identity database holds every user, company link and signing key. Its two instances protect
against a lost instance, not against a mistake or damage, which reaches both. The only backup was a
dump taken by hand. A dump nobody restored may be unusable, and a schedule that silently stopped
looks the same as one that works.

The database operator can archive to object storage, which the `local` profile does not have.

## Decision

- **A CronJob in the identity module** runs [backup.sh](../../modules/identity/base/backup.sh) every
  day with the database's own pinned image, without a service account token. It writes a logical
  dump to a volume of its own, which is never pruned.
- **A dump counts only after a restore.** The job restores the file it wrote into a throwaway
  PostgreSQL in the same pod, reachable by a socket only, and checks that the realm `mcp` has its
  clients, and the users and active signing keys the source had around the dump. A surviving
  passive key or an administrator of another realm is not enough. Then the dump gets its checksum and its final name. Expiry of older dumps
  comes after that, so a failed run removes nothing. Seven verified dumps are kept.
- **Each dump proves its own age.** Before the dump, the job writes a row with the run's random id
  on the primary; the restored copy must hold that row. The dump can therefore be read from any ready
  instance, and one that lags or stopped following the primary cannot pass off old data.
- **One run at a time, by a lock on the volume.** The CronJob's own rule does not see a job made by
  hand. A restore holds the same lock.
- **The same row carries the freshness.** It holds the time of the newest verified data, in the
  schema `platform_backup` of Keycloak's database, which Keycloak does not use. The database
  operator already serves monitoring queries that the collector already scrapes, so one more query
  is enough: no push endpoint, no exporter with access to the dumps, and no Kubernetes permission.
- **One alert covers late, never and unknown.** `IdentityBackupOverdue` fires on a time older than
  26 hours (a day and the longest run), on one more than 5 minutes in the future (a clock went back,
  so its age says nothing) or on no time at all, for an hour, and nothing silences it.
- **This one claim may be pending and still count as ready** in the Flux objects the platform
  renders; every other claim must be bound.
  Storage that binds on first use leaves the claim pending until the first run; Flux's own check
  would hold back this module, and every module that needs it, until then.

Schedule, retention and limits are constants in the module: no installation needs others yet.

## Consequences

- The volume is in the same cluster as the database. Copies elsewhere are the operator's step until
  a cloud profile exists.
- Dumps are not encrypted and hold password hashes, client secrets and private signing keys. So
  does the throwaway database, on the node's disk, for the length of the check.
- A restore can lose up to a day of changes.
- On a new install the alert fires after an hour unless a backup is run by hand first. That is
  accurate, and simpler than a second rule that waits for a day.
- A backup needs the primary for its two small writes, so none completes while there is no primary;
  that has a critical alert of its own.
- The check knows a few of Keycloak's tables. A Keycloak release that renames them fails the backup
  and raises the alert; it cannot pass unnoticed. `modules/identity/tests/backup.py` runs the script
  against the pinned Keycloak's own tables, so an upgrade shows it first.
- An installation made before this decision needs `make flux` rendered and applied again, or one
  backup run by hand, before the identity module reports ready.
