# 0027: Save an audit record before a tool call goes on

**Status:** Accepted. Implements, for MCP tool calls, the rule of
[0006](0006-built-for-thousands-of-users.md) that a call which must not happen without its record is
refused.

## Context

The gateway's audit export is sent after a call has run, through queues that drop records when they
are full. It shows what usually happens, but it cannot show that nothing else did. The access service
([0026](0026-tool-access-decided-from-a-synced-directory.md)) already answers for each call before the
gateway passes it on.

## Decision

- **The access service writes the record, then answers.** The gateway gets its answer only once the
  record is flushed to disk. If that takes over 1.5 seconds or fails, the call is refused. Listing
  tools is not recorded and does not need the disk.
- **A record says who asked for what and what was decided:** time, company, subject, server, tool,
  and allowed or refused. Arguments, results and tokens never reach the service.
- **Each replica has a volume of its own** and one writer, so replicas do not wait for each other.
  Calls that arrive together share a flush.
- **Each record holds the hash of the one before it.** The last hash of each day also goes to the log,
  which is stored apart from the volume.
- **Records are deleted by age,** whole days at a time, after 180 days, by the first call of a new day.
  A small file then says where the kept chain begins, so a missing first record still shows.

## Consequences

- A full or failed volume closes the calls of protected servers on that replica. It also stops being
  ready, so the other one takes over.
- Each call waits for a disk flush.
- A record shows that a call was permitted, not that it ran or succeeded: the gateway may still refuse
  it, and a flush that ends late leaves the record of a refused call. The gateway's access log has the
  outcome.
- The chain shows a change inside the records. Someone who can write to the volume could still cut off
  the end or rebuild the whole chain. Comparing the hashes in the log shows that, up to the last day
  that was closed.
- The records are on one volume per replica in the same cluster. Copies elsewhere are the operator's
  step.
