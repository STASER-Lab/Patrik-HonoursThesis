# Tutorial

This page covers setting up the project, running each stage, and how the experiments are organised. All commands run from the repository root.

## Requirements

| What | Version | Needed for |
|---|---|---|
| Python | 3.14 | Everything |
| Elasticsearch | 9.5.4 | Loading and benchmarking |
| Docker | Any recent | Running Elasticsearch locally |
| Google account | | BigQuery, only to rebuild the tier pool |

The experiments run on the Arbutus cloud: four Elasticsearch data nodes, plus a tooling server for ingest, Rally and monitoring. Nothing in the pipeline depends on that setup, though. Every stage also runs on a single machine against a local Elasticsearch, which is how it was developed. Only the amount of data that can be handled changes.

Rough resource needs:

| Resource | Need |
|---|---|
| Disk, raw data | About 100 MB per hourly file (2.5 GB per day). All of 2024 is about 900 GB. |
| Disk, outputs | Records take about half the size of the raw files. Bulk files are one more copy of the records per layout. |
| Memory | Transform holds one repository bucket at a time, so `--buckets` bounds memory rather than the tier size. |

## Getting started

Clone the repository, create a virtual environment and install the exact versions the project was tested with:

```bash
git clone https://github.com/STASER-Lab/Patrik-HonoursThesis.git
cd Patrik-HonoursThesis
python3.14 -m venv .venv && source .venv/bin/activate
pip install -r requirements.lock
pip install -e . --no-deps
pytest
```

For a local Elasticsearch, Elastic's `start-local` script runs it in Docker. Pin the same version as the experiments, and skip Kibana:

```bash
curl -fsSL https://elastic.co/start-local | sh -s -- -v 9.5.4 -esonly
```

This creates an `elastic-start-local/` folder whose `.env` file holds the connection details. Pass it to any command that talks to Elasticsearch with `--env-file elastic-start-local/.env`. To use another cluster, set `ES_URL` and either `ES_API_KEY` or `ES_USER` and `ES_PASSWORD` (plus `ES_CA_CERTS` for a self-signed certificate) instead.

The pipeline runs in this order:

```
profile → select → extract → transform → load → benchmark
```

Profile and select are already done for 2024, and the tier lists in `ingest/select/` are committed, so a run can start at extract.

### Profile and select

The queries in `ingest/profile/` profile GH Archive's data and build the pool the tiers are sampled from. Run them in the order below in the [BigQuery console](https://console.cloud.google.com/bigquery), which shows each query's size before it runs. The [sandbox](https://docs.cloud.google.com/bigquery/docs/sandbox) allows 1 TB of queries per month for free.

| Query | Result |
| --- | --- |
| `repository_ranking_2024.sql` | Save as table `repository_ranking_2024` |
| `repository_actors_2024.sql` | Save as table `repository_actors_2024` |
| `ranking_shape_2024.sql` | How skewed activity is |
| `volume_estimate_2024.sql` | Raw data size |
| `filter_rules_2024.sql` | Filter rules compared |
| `tier_pool_2024.sql` | Export as `ingest/select/pool.csv` |

Replace `your_project.your_dataset` with the location of the two saved tables. Only `tier_pool_2024.sql` feeds the pipeline. The others are the evidence behind the [Profile](profile.md) page.

To profile another period, change the year in the `FROM` clauses (for example `githubarchive.month.2023*`) and the table names. Then rebuild the tiers from the new pool:

```bash
python -m ingest.select.build_tiers ingest/select/pool.csv
```

This writes `10gb.txt`, `100gb.txt`, `1tb.txt` and `summary.json` to `ingest/select/`. The summary records the pool's checksum and each tier's size, so rebuilt lists can be compared with the committed ones.

### Ingest

**Extract.** Download a range of hours. The start is inclusive and the end exclusive, and either can be a day or a specific hour (`2024-01-10T05`):

```bash
python -m ingest.extract.download_hours --start 2024-01-10 --end 2024-01-11
```

Files go to `data/raw/` (change with `--out`), and every attempt is logged to `data/raw/manifest.csv`. If some hours fail, run the same command again: complete files are skipped. `--dry-run` only prints the URLs. `--repos ingest/select/1tb.txt` keeps only the events of that list's repositories while downloading, which is enough for every tier, because each tier contains the smaller ones.

{: .note }
The tiers are drawn from repositories across all of 2024, so building a real tier needs the whole year downloaded. A single day is enough to try the pipeline.

**Transform.** Turn the raw files into records:

```bash
python -m ingest.transform.build_records data/raw --tier dev
```

| Option | Use |
|---|---|
| `--tier` | Required. Names the tier, whose files go to `data/<tier>/`. Every later command finds them from the same `--tier`. |
| `--repos ingest/select/10gb.txt` | Keep only a tier's repositories. Required for a tier that has a list in `ingest/select/`. Without it (`dev`), every repository is kept. |
| `--buckets N` | Fold N repository buckets one at a time to bound memory. 1 (the default) is fine for a day of data. Start around 16 for 100 GB and 128 for 1 TB, and measure. |
| `--work DIR` | Put the temporary bucket files in `DIR`, for example a fast local disk. Defaults to the output folder. `build_bulk` and `derive` take it too. |

The command prints and saves `data/<tier>/records/summary.json`: events read, rejected (and why), the raw size of the events kept, forks dropped, records written per entity, links found, and the share of records written by bots.

**Load.** Build the bulk files for every layout, then load one layout at a time:

```bash
python -m ingest.load.build_bulk --tier dev --layout all
python -m ingest.load.index_bulk --layout s1 --tier dev --recreate --env-file elastic-start-local/.env
```

| Option | Use |
|---|---|
| `--tier` | Required. Finds the bulk files in `data/<tier>/bulk/` and names the indexes (for example `s1-dev-issue`), so tiers can sit side by side |
| `--recreate` | Replace the layout's indexes if they exist. Without it, the command stops rather than load into existing data. |
| `--shards`, `--replicas` | Index settings (defaults 1 and 0) |
| `--batch-docs` | Documents per bulk request (default 1,000) |
| `--clients` | Bulk requests sent at the same time (default 16, chosen from a test at 10 GB with 8, 16 and 32). Keep it equal for every layout. |
| `--data DIR` | Read `DIR/<tier>/bulk/` instead of `data/<tier>/bulk/`. The bulk files must be on a fast local disk, or the load measures how fast they are read. `campaign --scratch DIR` copies them there first. |

`index_bulk` prints the speed of each index and saves `data/results/load-<layout>-<tier>-<time>.json`. It exits with an error if any document was rejected.

### Benchmark

Check that every layout gives the right answers:

```bash
python -m benchmark.check_answers --tier dev --env-file elastic-start-local/.env
```

The first run for a tier picks the repositories to ask about and saves them in `benchmark/repositories.json`. Later runs reuse them. The 100 GB and 1 TB tiers ask about the 10 GB tier's repositories, so run it on the 10 GB tier first. Use `--repick` after the tier's records change. `--queries`, `--layouts` and `--repos` narrow a run, for example `--queries q2,q4 --layouts s4`. Each result is PASS, FAIL or LIMIT, and the run fails only on FAIL. Passes on the 100 sampled repositories are counted but not printed. The full results go to `data/results/check-<tier>-<time>.json`.

Measure storage, which also force-merges the indexes. A campaign does this right after loading:

```bash
python -m benchmark.measure_storage --tier dev --env-file elastic-start-local/.env
```

Query speed (Rally) and update replay are under construction.

## Experiments

The main question of this research:

> How do alternative Elasticsearch document layouts affect practicality, performance and resource use when analysing software repository activity, and when is each one preferable?

It is answered through three research questions:

| RQ | Question | Answered by |
|---|---|---|
| RQ1 Practicality | Which common repository-mining questions can each layout answer exactly, and how much work is left to the researcher? | Capability ratings for the nine queries |
| RQ2 Performance | How do the layouts compare in loading, storage, query and update performance, and how does this change as the data grows? | Load, storage, query and update benchmarks across three tiers |
| RQ3 Configuration | For the best read layout, how do shard, replica and node counts affect performance, and does Elastic's shard-size guidance hold for this data? | Configuration benchmarks on the best read layout |

### Test matrix

| Test | RQ | 10 GB | 100 GB | 1 TB |
|---|---|---|---|---|
| Capability ratings | 1 | S1–S5 | | |
| Ingestion speed | 2 | S1–S5 | S1–S5 | Finalists |
| Storage size | 2 | S1–S5 | S1–S5 | Finalists |
| Query speed | 2 | S1–S5 | S1–S5 | Finalists |
| Update replay | 2 | S1–S5 | S1–S5 | Finalists |
| Cluster configuration | 3 | | | Best read layout |

Finalists are the best layout for reading and the best for updating (highest update throughput). For reading, each layout's p90 latency is divided by the fastest layout's for every pair of query and repository, and the lowest geometric mean of these ratios wins. This way every pair counts equally, whether it takes milliseconds or seconds. The analysis prints each layout's distance from the best on both measures (1 is the best). If one layout wins both, the runner-up with the smallest distance on either measure joins it. A layout that was cut still goes to 1 TB if it was closing the gap from 10 GB to 100 GB.

**Capability ratings** say how much work a layout leaves to the researcher. `check_answers` records the number of requests, and the rating is read from the query itself:

| Rating | Meaning |
|---|---|
| Direct | One request, and Elasticsearch does all the joining and filtering |
| Workaround | Several requests, or joining or filtering in Python |
| Not supported | No exact answer, for example beyond the ES\|QL row limit |

Copied fields (S2) do not count as a workaround: their cost is measured by the storage and update tests.

**Update replay** applies January 2025 events, in time order, to a loaded 2024 index. It shows what a change costs in each layout: one document in S1, S4 and S5, a document plus every copy in S2, and a whole pull request in S3. Each repetition starts from the same 2024 index: an untouched, write-blocked copy is kept, and the replay runs on a fresh clone of it.

**Same repositories in every tier.** Q1 to Q8 ask about one repository, and the larger tiers ask about the 10 GB tier's repositories again. A change between tiers then comes from the data around a repository. The 100 GB and 1 TB tiers also ask about their own largest repository, which shows the effect of a repository's size.

**Cluster configuration** changes one setting at a time from the baseline, at 1 TB. Loads and queries are measured, not updates:

| Configuration | Nodes | Replicas | Primary shards |
|---|---|---|---|
| Baseline | 4 | 1 | 4 |
| Fewer nodes | 2 | 1 | 4 |
| No replica | 4 | 0 | 4 |
| One shard | 4 | 1 | 1 |
| Many shards | 4 | 1 | 16 |

It runs at 1 TB because smaller tiers give very small shards. A tier is named after its raw events, and the largest index at 1 TB is only about 36 GB (an estimate until it is built). So 1, 4 and 16 shards give about 36, 9 and 2 GB per shard: one size within Elastic's [recommended 10–50 GB per shard](https://www.elastic.co/docs/deploy-manage/production-guidance/optimize-performance/size-shards), and two below it. Shards above 50 GB are not tested. If S4 is the best read layout, the next best is used, because S4's lookup indexes always have one shard.

### Metrics

| Metric | Unit | Source | RQ |
|---|---|---|---|
| Correctness | pass, fail or limit per query and layout | `check_answers` | 1 |
| Ingestion throughput | docs/s and MB/s | `index_bulk` | 2, 3 |
| Storage | index size ÷ size of the raw events behind it, merged | `measure_storage` | 2 |
| Query latency | p50, p90 and p99 in ms | Rally | 2, 3 |
| Query throughput | queries/s at a fixed number of clients | Rally | 2, 3 |
| Update throughput | events/s, leaving out the time spent reading the file of writes | Replay runner | 2 |
| Write amplification | documents written per event | Replay runner | 2 |
| Shard balance | largest ÷ median shard size | Elasticsearch stats | 3 |
| Resource use | CPU, heap, disk I/O and GC time per node | Monitoring | 2, 3 |

### Protocol

- Warm-up runs, then 5 repetitions of every test. Each query is timed 200 times per repetition, after 20 warm-up runs. The larger tiers' own largest repository is timed 50 times, and Q9, which covers the whole tier, 20 times after 5 warm-up runs. These take much longer, so they have no p99. Q9 is not part of the throughput test.
- Layouts are interleaved rather than run back to back, so a slow period on the hardware does not land on one layout.
- Only warm runs are measured. The queries repeat, so after the warm-up their data is in memory whatever the tier. The request cache is off, so every answer is worked out again.
- Every index is merged to one segment per shard after loading, so chance differences between loads do not affect the queries.
- Reported: the median, p90, p99 and the spread between repetitions. Two layouts are called different only if their ranges over the repetitions do not overlap.
- The heap and the memory limit are the same on every node. They are chosen in a trial run at 10 GB and then fixed. The code version, Elasticsearch version, heap, memory limit and processors are recorded with every result.

### Hypotheses

Written before any real measurement, and reported as confirmed or not. Hypotheses 1 to 4 date from November 2026, before the first cluster run. Hypothesis 7 was added with Q9, before Q9 had run on any layout. Hypothesis 8 was added with S5, after the first complete runs of S1 to S4 but before S5 had run on any tier. Hypotheses 5 and 6 were rewritten in December 2026, after short development runs on one day of data, when a review showed that the old versions could not be tested:

1. S2 is fastest on one-hop reads (Q2, Q3), but slowest to update and largest on disk, because every child repeats its parent's fields.
2. S3 is fast for reads within one issue or PR, but has the most expensive updates, because changing any child re-indexes the whole document. On the largest repositories, it reaches Elasticsearch's nested limit.
3. S1 is the smallest and cheapest to update, but slowest on history and link queries (Q4 to Q7), because it joins in the client and needs the most requests.
4. S4 stores and updates like S1, but hits the ES\|QL row limit on the largest repositories for queries that return a row per PR or issue (Q2, Q4, Q6).
5. For the same repositories, query time grows little from 10 GB to 1 TB, while the cost of an update grows more, most of all in S3.
6. For RQ3, one large shard answers single queries fastest, because each query asks about one repository but goes to every shard. Four shards load faster and handle more queries at once. Going from 2 to 4 nodes improves query throughput.
7. For Q9, S1 is by far the slowest, because it joins every repository in Python. Unlike the other queries, Q9 gets slower as the tier grows, in every layout.
8. S5 loads, stores and updates about like S1, because it holds the same records. Its joins need fewer requests than S1's but are slower than S3's, because they happen at query time. Of the two layouts that join at query time, S5 is faster on small repositories and S4 on the largest.

## Tests

Run the test suite and the same style checks as GitHub Actions:

```bash
pytest
ruff format --check .
ruff check .
```

`ruff format .` and `ruff check --fix .` fix most style problems automatically. On every push to `main` and every pull request, GitHub Actions (`.github/workflows/tests.yml`) installs the locked versions and runs these three commands. A separate workflow (`pages.yml`) rebuilds this documentation whenever `documentation/` changes.

The tests check the parts that could silently change results, such as folding, links, mappings and the Python reference answers. They do not need Elasticsearch, so they cannot check that each layout returns the right answers. `check_answers` does that against a running cluster.
