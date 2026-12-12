# Benchmarks

Reproducible measurements of the service-free hot paths, using the project's
development toolchain: the standalone harness, pytest-benchmark, pyperf,
yappi, py-spy, memray, and locust. The suite answers one question per case
and needs no Telegram session, PostgreSQL server, or Redis for the in-process
work: it measures application code, not the network.

## Layout

| Path | Purpose |
|---|---|
| `__main__.py` | The standalone command-line entry point: arguments, run, and output. |
| `measure.py` | Measurement primitives: case shapes, statistics, runners, load average, and the report table. |
| `hot_paths.py` | The measured workloads, shared by every runner. |
| `hot_paths_cases.py` | The pytest-benchmark suite over the synchronous workloads. The asynchronous and contended cases run through the standalone harness, which CI executes as a bounded smoke run. |
| `micro.py` | The pyperf microbenchmarks. |
| `profiles.py` | Profiling entry points: yappi CPU stats, an external-profiler workload, and the loopback health server for locust. |
| `locustfile.py` | The locust user that polls the health endpoint. |
| `__init__.py` | Package initializer. It installs hermetic environment defaults and forwards no symbols. |

The package initializer sets dummy values for the required settings before any
workload imports `tcbot`, so a run cannot reach a configured deployment even
when `config.env` holds real credentials.

## Running

Always through UV, from the repository root.

```fish
# Standalone harness: full distribution table, optional JSON.
uv run python -m benchmarks
uv run python -m benchmarks --samples 50 --iterations 200
uv run python -m benchmarks --json

# pytest-benchmark: the synchronous workloads through the benchmark fixture.
uv run pytest benchmarks -q

# pyperf: calibrated microbenchmarks; --fast shortens the calibration.
uv run python -m benchmarks.micro
uv run python -m benchmarks.micro --fast

# yappi: CPU profile of every workload for N seconds.
uv run python -m benchmarks.profiles cpu --seconds 3

# py-spy: sample a running workload and write a flamegraph.
uv run py-spy record -o /tmp/tcbot-pyspy.svg -- python -m benchmarks.profiles workload --seconds 3

# memray: allocation profile, then a stats report.
uv run memray run -o /tmp/tcbot-memray.bin -m benchmarks.profiles workload --seconds 2
uv run memray stats /tmp/tcbot-memray.bin
```

The locust load test needs the isolated health server, which binds loopback
port 5099 for a bounded time and exits on its own:

```fish
uv run python -m benchmarks.profiles serve --seconds 25
uv run locust -f benchmarks/locustfile.py --host http://127.0.0.1:5099 --headless -u 2 -r 2 -t 5s --only-summary
```

The standalone server has no database or polling loop, so `/health` answers
its documented `503` degraded verdict. The locust user counts both `200` and
`503` as answered requests (failure is reserved for anything else), so an
isolated run reports latency with a zero failure rate instead of looking
broken. Run it against a fully started instance to see `200`.

## Methodology

- The standalone harness warms up 20 operations, then measures `samples`
  batches of `iterations` operations each with `time.perf_counter_ns`.
- A batch duration is divided by its iteration count before statistics are
  taken, so every value is a per-operation latency in milliseconds.
- Percentiles use nearest rank over the sorted samples: index
  `round(fraction * (n - 1))`. With thirty samples an interpolated value
  would suggest precision the sample does not carry. For even sample counts
  the nearest-rank p50 is the lower of the two middle values, while the
  reported median averages both middle values, so p50 and median differ by
  construction. Tail percentiles are degenerate at small samples: p99
  equals the maximum at n=30.
- `ops/s` is derived from the median latency (`1000 / median_ms`).
- The host load average is recorded with every standalone run. A run beside
  other work measures contention, not the code: on the same host, identical
  cases have varied by up to eight times between a quiet and a loaded run.
- The harness reports only what it measured. It separates no external
  service latency because it calls none.
- The contended cases (database admission under holders, two bounded bursts,
  a slow fan-out slot, a cold-cache miss sequence, and a 20-way stampede)
  measure whole bursts: one sample is the mean of several bursts, so a
  queueing spike is attenuated by construction and the percentiles are
  percentiles of batch means, not per-call tails. Their `ops/s` reads as
  bursts per second. They exist to prove the gates behave under contention
  (assertions inside each op fail the run when an invariant breaks), not to
  produce per-call latency numbers.
- Circuit-breaker state is process-wide across async cases in one run. The
  contended cases are success-only by construction; a future case that
  injects failures must reset its breakers or it poisons the later cases.
- The five-second locust example above is a smoke run: at that size the
  request count is too small for tail percentiles to mean anything. For a
  recorded baseline use a longer, wider run and always report the request
  count beside any percentile.

## Recorded baseline

Recorded 2026-12-08 on the development host:

- Linux 7.3.7-2-cachyos-bore, x86_64, glibc 2.44, 4 CPUs.
- Python 3.14.10 through UV 0.13.13, default asyncio event loop.
- `--samples 30 --iterations 100`.
- Load average at the run: 0.89 / 3.08 / 4.54. The five-minute value was
  still falling from earlier work, so even this table is a relative
  reference, not the code's best case. Keep the load with any comparison and
  re-record on an idle host when a clean regression baseline is needed.

| Case | n | it | min | p50 | mean | p75 | p90 | p95 | p99 | max | ops/s |
|---|---|---|---|---|---|---|---|---|---|---|---|
| rich: `blocks()` over a 20-line fragment | 30 | 100 | 0.0009 | 0.0009 | 0.0009 | 0.0009 | 0.0010 | 0.0010 | 0.0011 | 0.0011 | 1080468 |
| rich: `text_message()` payload | 30 | 100 | 0.0015 | 0.0016 | 0.0016 | 0.0016 | 0.0017 | 0.0020 | 0.0023 | 0.0023 | 643066 |
| rich: `table()` 8 rows x 4 columns | 30 | 100 | 0.0465 | 0.0474 | 0.0474 | 0.0479 | 0.0483 | 0.0484 | 0.0489 | 0.0489 | 21099 |
| rich: `mention_button()` | 30 | 100 | 0.0031 | 0.0031 | 0.0031 | 0.0031 | 0.0031 | 0.0033 | 0.0036 | 0.0036 | 323580 |
| i18n: `t()` render en-US | 30 | 1000 | 0.0198 | 0.0216 | 0.0222 | 0.0225 | 0.0231 | 0.0271 | 0.0308 | 0.0308 | 46293 |
| text: `display_width()` ASCII | 30 | 1000 | 0.0001 | 0.0001 | 0.0001 | 0.0001 | 0.0001 | 0.0001 | 0.0001 | 0.0001 | 8403785 |
| text: `truncate()` ASCII | 30 | 1000 | 0.0004 | 0.0004 | 0.0004 | 0.0004 | 0.0004 | 0.0005 | 0.0005 | 0.0005 | 2377604 |
| text: `display_width()` CJK+emoji | 30 | 1000 | 0.5027 | 0.5245 | 0.5249 | 0.5304 | 0.5332 | 0.5397 | 0.5727 | 0.5727 | 1905 |
| text: `truncate()` CJK+emoji | 30 | 1000 | 0.0611 | 0.0662 | 0.0667 | 0.0684 | 0.0693 | 0.0701 | 0.0764 | 0.0764 | 15082 |
| cache: L1 hit | 30 | 1000 | 0.0007 | 0.0007 | 0.0007 | 0.0007 | 0.0008 | 0.0008 | 0.0008 | 0.0008 | 1389330 |
| dispatch: `fan_out()` 20 no-op slots | 30 | 10 | 0.2978 | 0.3338 | 0.3420 | 0.3489 | 0.4087 | 0.4216 | 0.4619 | 0.4619 | 2987 |
| database: `db_call()` admission | 30 | 10 | 0.0092 | 0.0095 | 0.0103 | 0.0100 | 0.0115 | 0.0126 | 0.0224 | 0.0224 | 104524 |

Latencies are milliseconds per operation. Sub-microsecond cases sit near the
timer resolution: their absolute values are less trustworthy than their
relative movement between runs on the same host.

## Recorded comparisons

Both comparisons ran the old and new implementations back to back, on the
same host and input, after a warm-up, so load affects both sides alike. They
are not part of the harness output.

| Change | Input | Old | New | Method |
|---|---|---|---|---|
| ASCII fast path in `display_width()` | 225 ASCII characters | 2.212179 ms/op | 0.000416 ms/op | 200 warm-up, 5000 iterations each |
| Slice-based grapheme walk | 640 CJK+emoji characters | 0.7614 ms/op | 0.5283 ms/op | 50 warm-up, 500 iterations each |

The old implementations were copied from the previous revision into the
measuring command, and the comparison asserted that both sides return the
same width before timing them.

## Interpreting results

- Compare runs only on the same host, runtime, workload, and comparable load
  average. A different CPU, Python build, iteration count, or busy host makes
  the numbers incomparable.
- Treat this as a relative reference for spotting regressions, never as a
  production latency promise. Real end-to-end latency adds Telegram,
  PostgreSQL, Redis, queueing, and network time that these measurements
  exclude.
- A statistically meaningful regression is a change beyond the p95 spread of
  a comparable baseline, not a single noisy sample.
