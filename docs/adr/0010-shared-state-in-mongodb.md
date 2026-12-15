# ADR 0010: Rate limits and model cooldowns are shared through MongoDB

Status: accepted

## Context
Rate limits and the circuit breaker lived in process memory. With 2 processes × 5 instances a limit of 30 requests
per minute really allowed 300, and each process had to run into a rate-limited model before avoiding it.

## Decision
A `SharedState` interface with two implementations: in memory for one process, MongoDB for production. Rate limiting
uses a sliding-window counter: one atomic `$inc` on the current minute plus one read of the previous minute, weighted
by how much of it still counts. Unlike a fixed window it does not allow a double burst around the minute boundary.

Local LRU caches remain for data where a miss only costs time (query vectors, local indexes).

## Alternatives
- **Redis (Memorystore)**: faster (under 1 ms instead of 2–5 ms) and the usual choice. It costs about $35 a month
  when idle and adds a system to operate. The limited routes run for seconds, so the difference is not noticeable.
  The interface has three methods, so switching is a small change if request rates grow.
- **Cloud Armor only**: limits addresses, not people, and cannot know a model's cooldown. It is used in addition.
