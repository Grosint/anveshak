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
| `anveshak:geocode:{type}:{text}` | `services/analyst/anveshak/analyst/geocoding_cache.py:21` | `geocode_cache_ttl_s`, 30 days after last hit | re-reads `geocoded_locations`, slower only |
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

## 2.1 An LRU eviction policy can evict the spend counters and queued jobs

`infra/compose.yml` and `infra/compose.prod.yml` set `--maxmemory-policy allkeys-lru`, at 200mb and 400mb, until this change.
`allkeys-lru` evicts any key under memory pressure, including `anveshak:x:monthly_reads:*`, the three other quota counters, the WhatsApp buffer, and queued ARQ job payloads.

### What eviction breaks

A budget guard whose counter can be silently evicted is not a budget guard.
Rule 11 requires that the X read budget is never exceeded silently.
Eviction of the counter does exactly that: the guard reads a missing key, treats the month as fresh, and permits a full cap of reads a second time.
`x_adapter.py:77-93` runs check-and-increment as a single Lua script, so it is safe against concurrency, but no Lua script can defend against its own key being evicted between calls.
The only trace is `x.spend_guard.month_started` at INFO, which reads as an ordinary new month rather than as a fault.

A queued ARQ job is two keys: the job ID in the `arq:queue` sorted set, and the payload at `arq:job:<id>`.
If the payload is evicted, the worker logs `job <id> expired` and fails the job (`arq/worker.py:511`, arq 0.27.0).
The work is lost, and the log blames expiry rather than eviction.

The WhatsApp buffer is worse, because it is not a counter that can be rebuilt.
`anveshak:whatsapp:buffer` is a list that the Node bridge pushes to with `rpush` at `services/whatsapp-bridge/src/redis.js:39` and `whatsapp.py:144` drains with `lpop`.
There is no other copy of an inbound message before it is drained.
`WHATSAPP_BUFFER_MAX` is 10000, so the list is deliberately allowed to grow large, which is precisely what makes it an attractive LRU eviction candidate.

### Why `volatile-lru` is not enough

An earlier draft of this section proposed `volatile-lru`.
That policy evicts only keys that carry a TTL, and both keys rule 11 depends on carry one:

- The X counter gets a TTL to the end of the month, set by `EXPIRE` inside the same Lua script (`x_adapter.py:88`).
- ARQ writes every job payload with `psetex` (`arq/connections.py:174`), with a default expiry of one day past its scheduled start.

So `volatile-lru` still evicts the X counter and queued ARQ jobs.
It protects only keys with no TTL: the WhatsApp buffer, the breaker state, and the geocode cache.
That helps the WhatsApp buffer, but it does not fix rule 11.

### Decision: `noeviction`

`noeviction` is the only built-in policy that never drops a key.
When Redis reaches `maxmemory`, it refuses the next write with an `OOM command not allowed` error instead.
That is the correct failure for this system: a loud error rather than a quiet overspend or a lost job.

What a full Redis does under `noeviction`:

- An ARQ enqueue raises a `ResponseError`. Sites that wrap the enqueue log `enqueue_failed`, and the rest surface the exception to their caller, so either way the failure is visible.
- The X spend guard's Lua script raises, so the adapter makes no X call. That fails closed, which is the safe direction for rule 11.
- Reads, deletes and `lpop` still succeed, so workers keep draining queues and the WhatsApp buffer, and that frees memory.

### Consequence: every cache-like key needs its own TTL

Under `noeviction` nothing makes room on its own.
A key written without a TTL stays until something deletes it.
That is right for state with no other copy, and wrong for a cache.

Audit of every Redis write in `services/` and `sdk/`:

| Key | TTL | Verdict |
|---|---|---|
| `scraper:seen:{sha256}` | `scraper_url_seen_ttl_s` | bounded |
| `anveshak:scheduler:<name>:health-check` | 120s | bounded |
| `blocklist:{jti}` | token lifetime | bounded |
| quota counters (X, YouTube, Instagram, Bluesky) | to window end | bounded |
| `arq:job:*`, `arq:result:*` | ARQ defaults | bounded |
| `anveshak:social:*` and reporter breaker keys | none | one key per adapter, a fixed small set |
| `anveshak:social:last_poll_at` | none | one key |
| `anveshak:whatsapp:buffer` | none | capped by `WHATSAPP_BUFFER_MAX`, and must not expire |
| `anveshak:geocode:{type}:{text}` | was none | **unbounded**: one key per distinct place name, forever |

The geocode cache was the only unbounded key with no TTL.
`geocoded_locations` in Postgres is its durable copy, so expiry costs one lookup and never data.
It now expires `GEOCODE_CACHE_TTL_S` after its last hit, 30 days by default (`services/analyst/anveshak/analyst/settings.py:319`).
`geocode_cache_set` writes the key with that TTL, and `geocode_cache_get` reads it with `GETEX`, which resets the TTL on every hit.
The sliding TTL also handles keys written before this change.
They sit in the AOF with no TTL, and they are the hot places that keep hitting, so a TTL applied only on write would never reach them.
The first hit after deploy gives each one a TTL, and a key never hit again is the only kind left without one.
No migration step is needed.

Any new cache key must follow the same rule: give it a TTL, or justify in a comment why its key space is bounded.

### Alerts

Four rules in the `anveshak.redis` group of `infra/configs/prometheus/rules/anveshak_alerts.yml`:

- `RedisMemoryHigh`, warning, when `redis_memory_used_bytes / redis_memory_max_bytes > 0.85` for 5 minutes. It gives warning before writes start failing. The `redis_memory_max_bytes > 0` guard drops a Redis with no `maxmemory` set.
- `RedisWritesRefused`, critical, on any increase of `redis_errors_total{err="OOM"}`. This is the failure `noeviction` introduces, so it alerts on the failure itself and not only on the approach to it.
- `RedisKeysEvicted`, critical, on any increase of `redis_evicted_keys_total`. Under `noeviction` this counter never moves, so any eviction means the policy has drifted.
- `RedisMetricsDown`, critical, on `up{job="redis"} == 0 or redis_up == 0` for 2 minutes. Without it the three rules above go quiet when the exporter stops. `AnveshakServiceDown` does not cover this, because it matches `job=~"anveshak.*"` and this scrape job is named `redis`.

All four metric names were confirmed against a live `oliver006/redis_exporter` with Redis filled past `maxmemory`, and `promtool check rules` passes.

Where these alerts can fire:

- In compose, `redis-exporter` (`infra/compose.yml:995`) and Prometheus run only under the `observability` profile. Without that profile there is no warning, and the first sign of a full Redis is a refused write in a service log.
- In k3s, `infra/k3s/` deploys neither an exporter nor Prometheus, so none of these rules exist there. That is a gap this change does not close.

### k3s diverged further

`infra/k3s/redis.yml` had no flags, no volume, and no PVC.
The k3s Redis therefore ran the image default.
With no `--maxmemory`, the pod would hit its 512Mi limit and be OOMKilled, which is a hard outage, not a refused write.
With no `--appendonly` and no PVC, the X counter reset to zero on every pod restart, which breaks rule 11 by another route.

`infra/k3s/redis.yml` now restates the `infra/compose.prod.yml` flags, since k3s has no `${VAR}` interpolation, and mounts `/data` from a 2Gi `redis-data` PVC.
The flags go in `args`, never `command`.
A Kubernetes `command` replaces the image ENTRYPOINT, and `docker-entrypoint.sh` is what chowns `/data` and drops from root to the `redis` user.
A compose `command` replaces only CMD, so `args` is its Kubernetes equivalent.

It also gains probes.
`redis-cli` exits 0 on an error reply, so a bare `redis-cli ping` passes while Redis answers `-LOADING` during AOF replay.
All three probes match `PONG` instead, and a `startupProbe` allows 5 minutes of replay before the `livenessProbe` applies.

`tests/unit/test_redis_durability.py` asserts the k3s flags equal the prod compose flags in full, and that the k3s container sets no `command`.

### Headroom

`maxmemory` must stay well below the container memory limit, or the kernel OOMKills Redis before Redis refuses a write, and the refusal never happens.
Redis does not count fork copy-on-write pages during `BGSAVE` and AOF rewrite, client output buffers, AOF buffers or fragmentation against `maxmemory`.
`noeviction` is more exposed to this than LRU was, because memory only builds up when something is already wrong.

`maxmemory` is now at most 65% of the limit: 160mb under 256m in compose, and 320mb under 512m and 512Mi in prod compose and k3s.
That lowers usable capacity from 200mb and 400mb.
`tests/unit/test_redis_durability.py` asserts the 65% bound in all three places, parsing Redis units (`mb` is 1024 squared, `m` is 1000 squared) and Docker units (`m` is MiB) separately.

### Option not taken: split the store

A stronger design runs two Redis instances: one with `noeviction` for queues, quotas, breakers and the WhatsApp buffer, and one with `allkeys-lru` for pure caches.
Another moves the X monthly counter into Postgres, so no Redis failure can reset it.
Neither is needed while the only cache is the geocode cache, now bounded by its TTL.
Revisit if a large cache is added, or if Redis memory pressure becomes routine.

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
Under the `noeviction` policy from 2.1, that TTL is also what bounds the key's life, since Redis will not remove it.

One caveat on the mixed state during rollout.
A key written by the old code as a monotonic value and read by the new code as wall-clock will compare as very stale and resolve to `HALF_OPEN`, which is the safe direction: the adapter gets one probe call rather than staying wedged.
No migration step is needed, but the deploy should be noted in case an adapter probes earlier than expected.

## 2.3 Exit criteria

- [x] `--maxmemory-policy noeviction` in `infra/compose.yml` and `infra/compose.prod.yml`
- [x] `infra/k3s/redis.yml` carries the same `command:` block as prod compose, plus a PVC and a `livenessProbe`
- [x] `RedisMemoryHigh`, `RedisWritesRefused`, `RedisKeysEvicted` and `RedisMetricsDown` added to `infra/configs/prometheus/rules/anveshak_alerts.yml`
- [ ] k3s runs `redis-exporter` and Prometheus, so the Redis alerts exist there too
- [ ] `circuit_breaker.py` writes `time.time()` and sets a `cooldown_s` TTL on `_opened_key`
- [ ] A test asserts the breaker recovers to `HALF_OPEN` from a stored value in the distant past, and from a stored value in the future
- [x] `anveshak:geocode:*` keys expire after `GEOCODE_CACHE_TTL_S`, so no unbounded cache key lacks a TTL
- [x] `tests/unit/test_redis_durability.py` pins the policy, the k3s and prod compose parity, `maxmemory` headroom, the PVC, both alerts, and the geocode TTL

---

# Test matrix

| Layer | Target | Covers |
|---|---|---|
| unit | `make test-unit` | breaker clock handling, TTL on `_opened_key`, factory returns a configured `ArqRedis` |
| unit | `make test-unit` | invariant: every `WorkerSettings.max_connections` is greater than its own `max_jobs`, per the threshold invariant pattern |
| contract | `make test-contract` | `test_redis_pool_ownership.py`, no `arq.create_pool` outside the allow-list |
| integration | `make test-integration` | the five converted routes enqueue against a real Redis, and `CLIENT LIST` count is unchanged after 100 requests |
| integration | `make test-integration` | analyst jobs enqueue continuations through `ctx["redis"]` |
| unit | `make test-unit` | `test_redis_durability.py`: `noeviction` in all three Redis configs, k3s equals prod compose, `maxmemory` below the memory limit, PVC on `/data`, both alerts, geocode TTL |
| manual | `docker exec` | `CONFIG GET maxmemory-policy` returns `noeviction` on both compose files and in k3s |

Every unit test must pass on CPU with the default configuration, and must not reach a real Redis.

# Risk register

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| A converted route loses its enqueue on Redis outage | low | medium | keep the existing `try`/`except` and the `enqueue_failed` logging at each site; this is fail-open enrichment, not required output |
| `max_connections` too low, so commands silently queue instead of erroring | medium | medium | derived as `max(20, max_jobs * 2)` per 1.3, so it cannot sit below a worker's own concurrency; it stays an env var, tunable without a rebuild; watch `redis_connected_clients` |
| `noeviction` turns a silent eviction into a hard OOM write error | medium | medium | that is the intent; `RedisMemoryHigh` warns at 0.85, enqueue sites log `enqueue_failed`, and the X guard fails closed |
| Lower `maxmemory` (160mb and 320mb) fills sooner | medium | low | `RedisMemoryHigh` warns at 0.85; raise `mem_limit` and `maxmemory` together, keeping the 65% bound |
| A future cache key is written without a TTL and grows until Redis refuses writes | medium | medium | the 2.1 rule: every cache key carries a TTL or a comment justifying a bounded key space; `RedisMemoryHigh` catches a miss |
| Stale monotonic values during the breaker rollout | certain | low | resolves to `HALF_OPEN`, which is the safe direction, so no migration is needed |
| A test cached pool binds to a closed event loop | low | high | explicitly rejected memoising in the factory; see 1.6 |

# Follow-ups found while applying 2.1

These are risks `noeviction` exposes or makes louder.
None is a regression in what the platform guarantees, and each is a separate change.

- **WhatsApp buffer is capped by count, not bytes.** `WHATSAPP_BUFFER_MAX` bounds the list at 10000 messages, and message text is not truncated (`services/whatsapp-bridge/src/index.js:110`). A monitored group posting long messages while the Python drain is down can fill Redis. Under `noeviction` that refuses writes platform-wide, so scraped content can stop the platform. Cap message size in the bridge, or cap the buffer in bytes.
- **Logout revocation depends on a Redis write.** `revoke_token` (`services/api/anveshak/api/auth/jwt.py:152`) does a `SETEX`. With Redis full, `/logout` returns 500 and the token stays valid until it expires. Under `allkeys-lru` it was worse: the blocklist key could be evicted and a revoked token silently became valid again. Writing revocations to the existing Postgres `token_blocklist` table would remove the dependency.
- **Spend guard OOM is logged as a generic adapter error.** The X guard fails closed, but `services/social/anveshak/social/jobs.py:385` logs it as `social.adapter_error`, and `cb.record_failure()` raises on the same OOM inside that handler.
- **k3s Redis pod hardening.** The Deployment has no `securityContext`, and its 128Mi request against a 512Mi limit makes it Burstable, so node memory pressure can evict it.
- **`redis-exporter` image is unpinned** (`oliver006/redis_exporter:latest`).

# Out of scope

Redis has no `requirepass`, no `rediss://`, and no `REDIS_PASSWORD` anywhere in the repository, and `infra/compose.yml:138` publishes 6379 to the host.
The comment there marks that as development-only and defers production isolation to the k3s NetworkPolicy, which is a defensible position.
It is worth revisiting now that Redis holds spend counters and breaker state rather than only job queues, but it is a separate change and not part of this plan.
Under `noeviction` the stakes rise: anyone who reaches 6379 could already `DEL` the X counter, and can now also stop every service with one large `SET`.
