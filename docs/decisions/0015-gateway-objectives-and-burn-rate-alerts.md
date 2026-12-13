# 0015: The gateway has two objectives over 14 days, alerted on by how fast their budgets burn

**Status:** Accepted.

## Context

The telemetry module alerts on the gateway's symptoms: no metrics, a pod that does not answer, more
than 5% server errors over 10 minutes. None of these says how reliable or fast the gateway should
be, how much unreliability a period may hold, or whether today's errors will use it up. A fixed
error threshold fires on a short burst that costs little and stays silent on a steady 1% that,
over two weeks, costs more.

## Decision

- **Two objectives, for all companies' requests together:**
  - **availability:** the share of requests not answered with a server error (5xx). A client's
    error (4xx) is the client's.
  - **latency:** the share of requests answered within a threshold. Requests with the GET method
    are left out: on the gateway they are mostly event streams a client keeps open, whose duration
    is how long it listens.
- **The targets are settings**, the required `[slo]` table: `availability`, `latency` (each a share
  between 0.9 and 0.9999) and `latency_seconds`, which must be one of the gateway's histogram
  bounds, because the store counts requests per bound and has no count for any other number. They
  reach the rules as platform values that Flux substitutes; `latency_seconds` is written the way
  the store writes a bound in its `le` label (`1`, `2.5`), so the rule names that bucket.
- **The window is 14 days**, one day less than the metrics store's time limit (15 days), so the
  whole window is there to read once the store has run that long, unless its size limit (8 GB)
  dropped older data first.
- **Recording rules** compute each objective's error ratio over 5 minutes, 30 minutes, 1 hour,
  6 hours, 3 days and 14 days. The alerts and the dashboard read the same series. The 14-day
  ratios run every 15 minutes, in a group of their own, since only the dashboard reads them.
- **Three burn-rate alerts per objective**, each needing a long and a short window above the same
  rate, so an alert starts when the burn is real and stops soon after it ends:

  | Burn | Rate | Windows | Spends at least | Severity |
  |---|---|---|---|---|
  | fast | 6.72 | 1 hour and 5 minutes | 2% of the budget in an hour | critical |
  | medium | 2.8 | 6 hours and 30 minutes | 5% in six hours | critical |
  | slow | 1 | 3 days and 6 hours | all of it by the window's end | warning |

  A rate of 1 spends the budget in exactly the window. Each alert also needs at least 10 requests
  in its long window, so a handful of failures on a quiet gateway does not page anyone. The lowest
  target allowed, 0.9, keeps the fastest threshold (6.72 × 0.1) below a ratio of 1, so a gateway
  that fails every request always fires it.

## Consequences

- The objectives are the platform's, not a company's: one company's outage counts against everyone's
  budget, diluted by the others' traffic. Objectives per company would need per-company targets
  and as many series again; they are left for a later decision.
- The 14-day ratio and the budget left cover what the store holds: less than 14 days on a new
  installation, or on a busy one whose size limit dropped older data first
  (`MetricsStoreNearSizeLimit` reports usage that stays near that limit for an hour). Its budget then looks fuller or emptier than
  over a whole window. The burn-rate alerts read at most 3 days and are not affected unless the
  store keeps less.
- The latency objective holds only for the bounds the pinned gateway exports; a gateway upgrade
  that changes them must change `GATEWAY_BOUNDS` in the settings schema, where a test checks the
  stored form of each one.
- `make rules` checks the rules with the committed example settings' values in place, and the
  promtool tests assume those values (0.995, 2.5 seconds, 0.95).
