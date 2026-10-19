# Redis Connection Ownership, and Two Durability Hazards

Written 2026-09-15, on the `feature/narrative_signal` branch.

Two independent pieces of work, kept in one document because both were found while auditing how this repository connects to Redis.
Section 1 is a refactor with no behaviour change.
Section 2 is two correctness defects that predate it.
They can ship separately, and section 2 does not depend on section 1.

Neither section renames a key, changes the database index, or flushes anything.
The DSN stays `redis://redis:6379/0` throughout.

## Background: what this repository connects to

There is no MySQL and no MongoDB in this codebase.
A search for `mysql`, `mongo`, `motor`, `pymongo` and `aiomysql` across every Python, YAML and TOML file returns one line, `"motorcycle"` in `services/vision/anveshak/vision/detectors/yolo_detector.py:32`, which is a YOLO class name.

The two stores are PostgreSQL and Redis.

PostgreSQL has an established connection pattern.
Redis does not, and that is what section 1 fixes.

### What lives in Redis today

| Keys | Defined at | TTL | Consequence of loss |
|---|---|---|---|
| `arq:{scraper,analyst,reporter,vision,social}` | `services/*/anveshak/*/jobs.py` | per job | in-flight jobs dropped |
| `anveshak:x:monthly_reads:YYYY-MM` | `services/social/anveshak/social/adapters/x_adapter.py:42` | to month end | counter resets, X overspend, breaks rule 11 |
| `anveshak:youtube:daily_quota:YYYY-MM-DD` | `services/social/anveshak/social/adapters/youtube_adapter.py:127` | daily | quota overspend |
| `anveshak:instagram:hourly_calls:YYYY-MM-DD-HH` | `services/social/anveshak/social/adapters/instagram.py:46` | hourly | rate limit hit |
| `anveshak:bluesky:daily_calls:YYYY-MM-DD` | `services/social/anveshak/social/adapters/bluesky.py:38` | daily | rate limit hit |
| `anveshak:whatsapp:buffer` (list) | `services/social/anveshak/social/adapters/whatsapp.py:30` | none | unprocessed inbound messages lost |
| `anveshak:social:failures:{adapter_id}` | `services/social/anveshak/social/circuit_breaker.py:40` | none | breaker reopens closed, retries a dead adapter |
| `anveshak:social:opened_at:{adapter_id}` | `services/social/anveshak/social/circuit_breaker.py:41` | none | as above |
| `anveshak:social:last_poll_at` | `services/social/anveshak/social/backfill.py:21` | none | re-polls one window |
| `anveshak:geocode:{type}:{text}` | `services/analyst/anveshak/analyst/geocoding_cache.py:19` | none, by design | re-geocodes, slower only |
| `scraper:seen:{sha256}` | `services/scraper/anveshak/scraper/jobs.py:135` | `scraper_url_seen_ttl_s` | re-fetch, harmless, `content_hash` dedups at the database |
| `anveshak:scheduler:<name>:health-check` | `sdk/anveshak/heartbeat.py:56` | 120s | healthcheck flaps |

Four of those are budget and quota counters that rule 11 depends on.
One is a message buffer with no backing store anywhere else.

---

# Section 1: Redis connection ownership

## 1.1 Problem

Redis pooling is not missing.
`arq.create_pool` returns an `ArqRedis`, which subclasses `redis.asyncio.Redis`, and redis-py constructs a `ConnectionPool` inside every client instance.
Confirmed at `.venv/lib/python3.12/site-packages/arq/connections.py:252-269`, where `pool_factory` is a `functools.partial(ArqRedis, ..., max_connections=settings.max_connections)`.

The problem is the opposite of missing pooling.
Each call to `arq.create_pool` builds a whole new client with its own pool, and eight call sites do that outside of any startup path.
Two of them never close the pool they create, so those leak for the lifetime of the process.

`RedisSettings.from_dsn(settings.redis_url)` is copy-pasted at roughly twenty sites, and `redis_url` is declared independently in all six service `settings.py` files.

### The eight ad-hoc sites

| Site | Closes the pool | Should use |
|---|---|---|
| `services/api/anveshak/api/routes/reports.py:96` | yes | `Depends(get_arq_pool)` |
| `services/api/anveshak/api/routes/assessments.py:154` | yes | `Depends(get_arq_pool)` |
| `services/api/anveshak/api/routes/assessments.py:241` | yes | `Depends(get_arq_pool)` |
| `services/api/anveshak/api/routes/topics.py:73` | no, leaks | `Depends(get_arq_pool)` |
| `services/api/anveshak/api/routes/trackers.py:478` | no, leaks | `Depends(get_arq_pool)` |
| `services/analyst/anveshak/analyst/jobs.py:479` | no, leaks | `ctx["redis"]` |
| `services/analyst/anveshak/analyst/jobs.py:710` | no, leaks | `ctx["redis"]` |
| `services/analyst/anveshak/analyst/geocoding_backfill.py:152` | no, leaks | `ctx["redis"]` |

Two related sites are not leaks but are still worth changing.
`services/analyst/anveshak/analyst/mobilization.py:602` builds its own pool and does close it at line 699, with a comment recording that this exact leak was fixed there once before.
`services/api/anveshak/api/routes/health.py:43` builds a fresh `aioredis.from_url` client per health probe and closes it, so it churns a connection on every compose healthcheck interval rather than leaking.

The recurrence at `mobilization.py` is the argument for this work.
The leak was found and fixed in one file, and then reappeared in three others, because nothing in the codebase says where a Redis pool is allowed to be built.

## 1.2 Design

A factory alone enforces nothing.
A factory answers how to build a pool.
A singleton needs a second thing, an owner that builds it once and hands it out, and a third, something that fails the build when anyone else builds their own.

PostgreSQL already has the first three of these four roles.
Redis has parts of two.

| Role | PostgreSQL today | Redis today | Redis after this work |
|---|---|---|---|
| Factory, how to build | `sdk/anveshak/db.py:42` `create_db_pool()` | missing | `sdk/anveshak/redis.py` `create_arq_pool()` |
| Owner, one per process | `services/api/anveshak/api/db/pool.py:18` `_pool`, set by `create_pool()` | `app.state.arq_pool`, `ctx["redis"]` | unchanged, but now the only builders |
| Accessor, how callers get it | `get_db()`, `get_pool()`, `require_pool()` | `routes/vision.py:46`, `routes/tipline.py:88` | one shared `get_arq_pool()` |
| Enforcement | none | none | `tests/contracts/test_redis_pool_ownership.py` |

Note that "singleton" here means one pool per process, not one pool for the whole system.
Six containers are six processes and therefore six pools, exactly as PostgreSQL already works.
What is shared across services is the factory, not the instance.

### What centralising the factory buys

Every current call passes `RedisSettings.from_dsn(url)` and takes the defaults for everything else.

| Field | Current value | PostgreSQL equivalent |
|---|---|---|
| `max_connections` | `None`, unbounded | `settings.postgres_pool_size` |
| `conn_timeout` | 1s | none |
| `conn_retries` | 5 | `create_pool_with_retry()` |
| `retry_on_timeout` | `False` | none |
| `password` | `None` | carried in the DSN |

The unbounded `max_connections` matters here specifically.
The Redis container is capped at `mem_limit: 256m` with `--maxmemory 200mb` at `infra/compose.yml:124-127`.
Six services with unbounded client pools put no ceiling on the connection count that cap has to accommodate.

## 1.3 Connection budget

One pool per process, not one per container.
`services/api/Dockerfile:71-74` runs `uvicorn --workers 2`, so the API is two processes, each running its own lifespan and therefore holding its own pool.

| Container | Processes | Pools | Built at |
|---|---|---|---|
| api | 2 | 2 | `services/api/anveshak/api/main.py:60` lifespan |
| scrape-web-scheduler | 1 | 1 | `services/scraper/anveshak/scraper/main.py:42` |
| scrape-web-worker | 1 | 1 | arq `Worker._pool`, `arq/worker.py:346` |
| scrape-social-scheduler | 1 | 1 | `services/social/anveshak/social/main.py:78` |
| scrape-social-worker | 1 | 1 | arq Worker |
| analyse-scheduler | 1 | 1 | `services/analyst/anveshak/analyst/scheduler.py:859` |
| analyse-worker | 1 | 1 | arq Worker |
| report-worker | 1 | 1 | arq Worker |
| analyse-vision-worker | 1 | 1 | arq Worker |
| whatsapp-bridge | 1 | 1 | `services/whatsapp-bridge/src/redis.js` |
| redis-exporter | 1 | 1 | exporter |
| Total | 12 | 12 | |

Today that same stack is 12 pools plus one extra client per request on each of the five ad-hoc routes, two of which are never closed.
That is the whole delta of section 1: a variable, unbounded number becomes a fixed 12.

### Connections, which are not pools

redis-py opens connections lazily.
`max_connections` is a ceiling, never a preallocation, so steady state is set by concurrent in-flight commands rather than by the cap.

An arq worker needs roughly `max_jobs + 1`, one connection for the poll loop plus one per concurrently running job issuing a command.

| Process | `max_jobs` | Source | Connections under load |
|---|---|---|---|
| scrape-web-worker | 2 | `SCRAPER_CONCURRENCY:-2`, `infra/compose.yml:306` | ~3 |
| scrape-social-worker | 10 | `services/social/anveshak/social/jobs.py:454` | ~11 |
| analyse-worker | 4 | `ANALYST_MAX_JOBS:-4`, `infra/compose.yml:638` | ~5 |
| analyse-vision-worker | 2 | `services/vision/anveshak/vision/jobs.py:714` | ~3 |
| report-worker | 10 | arq default, `arq/worker.py:203` | ~11 |
| api, two processes | n/a | request concurrency | ~2 to 6 |
| three schedulers | n/a | loop cadence | ~3 to 6 |
| whatsapp-bridge | n/a | ioredis single connection | ~1 to 2 |
| redis-exporter | n/a | scrape interval | ~1 |

Idle is about 12 to 15 connections, full load about 40 to 50, plus transient ones from `sdk/arq_health.sh` shelling out to `redis-cli` on each healthcheck interval across five workers.
Redis `maxclients` defaults to 10000, so none of this approaches a server-side limit.

### Why the cap is 20 and derived, not a flat 10

A flat `max_connections: 10` would throttle two services.
`scrape-social-worker` sets `max_jobs = 10` explicitly, and `report-worker` takes the arq default of 10 because `services/reporter/anveshak/reporter/worker.py` sets only `job_timeout`.
Both want about 11 connections under load.
Exceeding the cap is not an error, it is a wait: commands block until a connection frees, which surfaces as latency with no log line, which is exactly the kind of silent degradation this repository treats as a top source of production bugs.

So the ceiling is derived from the worker's own concurrency, with a floor:

```python
max_connections = max(20, worker_max_jobs * 2)
```

Worst case becomes 12 processes times 20, or 240, which Redis does not care about, and which is still a hard bound rather than the current unbounded default.

## 1.4 Steps

1. Add `sdk/anveshak/redis.py`, mirroring the contract and docstring style of `sdk/anveshak/db.py`.

   ```python
   async def create_arq_pool(redis_url: str, max_connections: int = 20) -> ArqRedis:
       """Shared ArqRedis pool. All services MUST use this, not arq.create_pool().

       One pool per process, created at startup. ArqRedis subclasses
       redis.asyncio.Redis, so raw commands (incr, setex, eval) run on the same
       pool. Never open a second client for them.
       """
   ```

   It sets `max_connections`, turns on `retry_on_timeout`, and leaves `conn_retries` at the arq default of 5.
   Each arq `WorkerSettings` passes `max(20, max_jobs * 2)` rather than taking the default, per 1.3.

2. Add `redis_max_connections: int = 20` to all six service `settings.py` files, alongside the existing `redis_url`.
   Twenty is the floor, not the ceiling; see 1.3 for why a flat 10 throttles the social and reporter workers.

3. Add `REDIS_MAX_CONNECTIONS: ${REDIS_MAX_CONNECTIONS:-20}` to the `x-common-env` anchor at `infra/compose.yml:9`.
   One edit covers every Python service, since they all merge that anchor.
   Add the same variable to `.env.example`, on its own line with no inline comment, because pydantic crashes on an inline comment against an integer field.
   Add it to the six `infra/k3s/*.yml` manifests that already carry `REDIS_URL`: `api.yml`, `scraper.yml`, `analyst.yml`, `reporter.yml`, `vision.yml`, `scrape-social.yml`.

4. Rewire the five API route sites to take `arq_pool: ArqRedis = Depends(get_arq_pool)`.
   Promote the duplicate accessors at `routes/vision.py:46` and `routes/tipline.py:88` into one shared `get_arq_pool` and import it in all of them.

5. Rewire the three analyst sites to `ctx["redis"]`, which arq already populates per worker.
   `services/scraper/anveshak/scraper/jobs.py:210` and `services/social/anveshak/social/jobs.py:113` are the reference for this.
   Also convert `mobilization.py:602`, which then drops its own close at line 699 and the comment explaining it.

6. Change `routes/health.py:43` to ping `request.app.state.arq_pool` instead of constructing a client.
   Keep the existing `except` shape so a Redis outage still reports `error: {e}` rather than raising.

7. Point the two startup paths at the new factory.
   `services/api/anveshak/api/main.py:60` and each service's `on_startup`.

8. Add `tests/contracts/test_redis_pool_ownership.py`, in the shape of the existing `tests/contracts/test_outbound_fetch_paths.py`, which already refuses `follow_redirects=True` on scraper paths.
   It fails on any `arq.create_pool` or `redis.asyncio.from_url` outside an allow-list of lifespan and `on_startup` files.

9. Run the wiring check after GREEN.
   Grep that `create_arq_pool` has a caller in every service, and that no service still imports `arq.create_pool` directly.

## 1.5 Exit criteria

- [ ] `sdk/anveshak/redis.py` exists and is the only module importing `arq.create_pool`, except lifespan and `on_startup`
- [ ] All eight ad-hoc sites converted, `mobilization.py` and `health.py` converted alongside
- [ ] `REDIS_MAX_CONNECTIONS` present in `settings.py` for all six services, in `x-common-env`, in `.env.example`, and in the six k3s manifests
- [ ] `tests/contracts/test_redis_pool_ownership.py` passes, and fails when a bare `arq.create_pool` is reintroduced into a route
- [ ] `make test-unit`, `make test-contract` and `make test-integration` pass
- [ ] Every arq `WorkerSettings` passes `max(20, max_jobs * 2)`, so no worker's cap sits below its own `max_jobs`
- [ ] `CLIENT LIST` against a running stack shows a bounded, stable connection count after exercising the five converted routes: about 12 to 15 idle, about 40 to 50 under load, per 1.3

## 1.6 Rejected alternative

Memoising inside the factory, so that repeat callers receive the same object, was considered and rejected.

```python
_cache: dict[str, ArqRedis] = {}   # rejected
```

It makes misuse invisible rather than impossible, and it breaks the test suite.
A redis-py pool binds to the event loop that created it.
pytest-asyncio creates a fresh loop per test, so a cached pool from one test is bound to a closed loop in the next, surfacing as `RuntimeError: Event loop is closed` several frames from the cause.
An explicit owner plus a failing contract test gives a clearer error, and gives it at commit time rather than at runtime.

---

# Section 2: Two durability hazards

Both predate section 1 and are independent of it.

## 2.1 `allkeys-lru` can evict the spend counters

`infra/compose.yml:127-128` sets `--maxmemory 200mb` with `--maxmemory-policy allkeys-lru`.
`infra/compose.prod.yml:51-52` sets the same policy at 400mb.

`allkeys-lru` evicts any key under memory pressure, including `anveshak:x:monthly_reads:*`, the three other quota counters, the WhatsApp buffer, and queued ARQ job payloads.

A budget guard whose counter can be silently evicted is not a budget guard.
Rule 11 requires that the X read budget is never exceeded silently.
Eviction of the counter does exactly that: the guard reads a missing key, treats the month as fresh, and permits a full cap of reads a second time.
`x_adapter.py:107-118` runs check-and-increment as a single Lua script, so it is safe against concurrency, but no Lua script can defend against its own key being evicted between calls.

The WhatsApp buffer is worse, because it is not a counter that can be rebuilt.
`anveshak:whatsapp:buffer` is a list that the Node bridge pushes to with `rpush` at `services/whatsapp-bridge/src/redis.js:39` and `whatsapp.py:144` drains with `lpop`.
There is no other copy of an inbound message before it is drained.
`WHATSAPP_BUFFER_MAX` is 10000, so the list is deliberately allowed to grow large, which is precisely what makes it an attractive LRU eviction candidate.

**Change to `volatile-lru`.**
It evicts only keys carrying a TTL, which means the URL-seen keys, the quota counters within their window, and the heartbeats remain evictable, while the WhatsApp buffer, the breaker state, the geocode cache and queued ARQ jobs are not.
Note the tradeoff: when no volatile key is available to evict, Redis returns an OOM error on the next write instead of silently dropping data.
That is the correct failure for this system, a loud error rather than a quiet overspend, but it needs an alert rather than a surprise.

Add a rule to `infra/configs/prometheus/rules/anveshak_alerts.yml`, in the style of the existing groups, firing on `redis_memory_used_bytes / redis_memory_max_bytes > 0.85`.
The `redis-exporter` at `infra/compose.yml:900` already publishes both series.

### k3s diverges further

`infra/k3s/redis.yml` has no `command:` at all, no volume, and no PVC.
That means the k3s Redis runs the image default: no `--maxmemory`, so the pod hits its 512Mi limit and is OOMKilled rather than evicting, and no `--appendonly`, so nothing survives a restart.
Compose is configured and k3s is not, for the same store holding the same counters.
Bring `infra/k3s/redis.yml` in line with the compose `command:` block, and give it a PVC.

## 2.2 The circuit breaker stores a process-relative clock

`services/social/anveshak/social/circuit_breaker.py:47` writes `time.monotonic()` into `anveshak:social:opened_at:{adapter_id}`.
Line 73 reads it back and compares it against a fresh `time.monotonic()`.

`time.monotonic()` has no defined epoch.
On Linux it is boot-relative, so containers sharing a host kernel do agree, and this works today under compose on a single host.
It breaks in two situations.

First, across a host reboot.
The key has no TTL and Redis has `--appendonly yes`, so `opened_at` survives with a value larger than the post-reboot clock.
`time.monotonic() - opened_at` is then negative, never reaches `cooldown_s`, and the breaker stays `OPEN` permanently until a success resets it, which cannot happen because `allows_call()` returns `False`.
That is a permanently wedged adapter with no log line saying why.

Second, across k3s nodes.
`infra/k3s/scrape-social.yml` runs the scheduler and worker as separate pods, which can land on different nodes with different boot times, so the two never agree on the epoch at all.

**Two changes, both needed.**
Write `time.time()` rather than `time.monotonic()`, so the value is an absolute wall-clock instant that means the same thing in every process.
Separately, set a TTL of `cooldown_s` on `_opened_key` when it is written, and treat absence of the key as expired, so that a stale value can never outlive its own cooldown regardless of clock behaviour.
The TTL also makes the key volatile, which keeps it consistent with the `volatile-lru` policy from 2.1.

One caveat on the mixed state during rollout.
A key written by the old code as a monotonic value and read by the new code as wall-clock will compare as very stale and resolve to `HALF_OPEN`, which is the safe direction: the adapter gets one probe call rather than staying wedged.
No migration step is needed, but the deploy should be noted in case an adapter probes earlier than expected.

## 2.3 Exit criteria

- [ ] `--maxmemory-policy volatile-lru` in `infra/compose.yml` and `infra/compose.prod.yml`
- [ ] `infra/k3s/redis.yml` carries the same `command:` block as compose, plus a PVC
- [ ] Redis memory alert added to `infra/configs/prometheus/rules/anveshak_alerts.yml`
- [ ] `circuit_breaker.py` writes `time.time()` and sets a `cooldown_s` TTL on `_opened_key`
- [ ] A test asserts the breaker recovers to `HALF_OPEN` from a stored value in the distant past, and from a stored value in the future
- [ ] A test asserts `anveshak:whatsapp:buffer` and the breaker keys are written without a TTL, so `volatile-lru` cannot evict them

---

# Test matrix

| Layer | Target | Covers |
|---|---|---|
| unit | `make test-unit` | breaker clock handling, TTL on `_opened_key`, factory returns a configured `ArqRedis` |
| unit | `make test-unit` | invariant: every `WorkerSettings.max_connections` is greater than its own `max_jobs`, per the threshold invariant pattern |
| contract | `make test-contract` | `test_redis_pool_ownership.py`, no `arq.create_pool` outside the allow-list |
| integration | `make test-integration` | the five converted routes enqueue against a real Redis, and `CLIENT LIST` count is unchanged after 100 requests |
| integration | `make test-integration` | analyst jobs enqueue continuations through `ctx["redis"]` |
| manual | `docker exec` | `CONFIG GET maxmemory-policy` returns `volatile-lru` on both compose files |

Every unit test must pass on CPU with the default configuration, and must not reach a real Redis.

# Risk register

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| A converted route loses its enqueue on Redis outage | low | medium | keep the existing `try`/`except` and the `enqueue_failed` logging at each site; this is fail-open enrichment, not required output |
| `max_connections` too low, so commands silently queue instead of erroring | medium | medium | derived as `max(20, max_jobs * 2)` per 1.3, so it cannot sit below a worker's own concurrency; it stays an env var, tunable without a rebuild; watch `redis_connected_clients` |
| `volatile-lru` turns a silent eviction into a hard OOM write error | medium | medium | that is the intent; the 0.85 memory alert gives warning before it happens |
| Stale monotonic values during the breaker rollout | certain | low | resolves to `HALF_OPEN`, which is the safe direction, so no migration is needed |
| A test cached pool binds to a closed event loop | low | high | explicitly rejected memoising in the factory; see 1.6 |

# Out of scope

Redis has no `requirepass`, no `rediss://`, and no `REDIS_PASSWORD` anywhere in the repository, and `infra/compose.yml:138` publishes 6379 to the host.
The comment there marks that as development-only and defers production isolation to the k3s NetworkPolicy, which is a defensible position.
It is worth revisiting now that Redis holds spend counters and breaker state rather than only job queues, but it is a separate change and not part of this plan.
