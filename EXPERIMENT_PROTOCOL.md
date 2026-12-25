# Experiment protocol: journal version on separate machines

This document describes what `./run_everything.sh` does and why. The aim is to repeat the ICCA study on
real, separate machines and to answer the reviewers' questions with new measurements:
- What do the configurations cost in CPU, memory, disk and network?
- Where do the slow degraded reads come from?
- How do concurrency and object size change the results?
- How long does a rebuild take?

## Configurations

The same six configurations as the ICCA paper (`configs.json`), each on a fresh cluster with empty drives:

| Configuration | Servers x drives | Data + parity | Notes |
|---|---|---|---|
| EC 4+2 | 3 x 2 | 4+2 | one 6-drive erasure set |
| EC 5+2 | 7 x 1 | 5+2 | one 7-drive erasure set |
| EC 8+2 | 5 x 2 | 8+2 | parity sweep on the same 10 drives |
| EC 7+3 | 5 x 2 | 7+3 | parity sweep |
| EC 6+4 | 5 x 2 | 6+4 | parity sweep, MinIO default for 10 drives |
| Replication x3 | 3 x 1 | 3 copies | three standalone servers; the client writes every object to all three |

Before any measurement, the script reads the real layout back from the cluster (`mc admin info`). It
stops the run if the drives per set or the parity differ from the table.

MinIO runs directly on Linux, without Docker. The version is the one used in the paper
(`RELEASE.2025-09-07T16-13-09Z`), checked on every server.

## Data

Synthetic CT-like DICOM files (`bench/dataset.py`). Every byte is derived from a seed, including the
DICOM identifiers, so the files are identical on every machine. Their checksums are saved in
`datasets_manifest.json`. They contain no patient data.

| Name | Image | File size | Files |
|---|---|---|---|
| 0.5MB | 512 x 512 x 16 bit | about 0.5 MB (one CT slice) | 100 |
| 5MB | 1600 x 1600 x 16 bit | about 5 MB | 100 |
| 50MB | 5000 x 5000 x 16 bit | about 50 MB | 20 |

## Stages

1. **Pre-flight check.** It checks:
   - that SSH works;
   - that the drives exist, are writable and are not on the system disk;
   - free space;
   - passwordless sudo for the two root commands;
   - that the tools are installed;
   - the clock offset of every server against the client.

   The run stops if something essential is missing (`preflight.json`).
2. **Install.** Copies MinIO, `mc` and two helper scripts to every server and checks the version.
3. **Hardware record.** Records CPU, memory, disks, network cards, the kernel and software versions of
   every machine (`hardware/`).
4. **Baseline.** Measures the network with `ping` and `iperf3`, and every data disk with `fio`
   (sequential write and read at 1 MB blocks, random read at 64 KB, 20 s each, direct I/O; `baseline/`).
5. **Datasets.** Generates and checksums the datasets.
6. **Smoke test.** A short version of every experiment. If any of them fails, the campaign stops before
   the long runs.
7. **Sampler check.** One configuration (EC 6+4) runs twice, without and with resource sampling, to show
   that sampling does not change the latencies.
8. **E1, main campaign.**
9. **E2, degraded reads.**
10. **E4, concurrency and object size.**
11. **Healing.**
12. **Repeat test for the failed runs.**
13. **Summaries and zip.**

## E1: main campaign (5 rounds)

Each round runs every configuration once, **in a new random order**. The order is drawn from a fixed
seed and saved in `plan.json`. In the ICCA runs, all repetitions of one configuration ran before the
next, so slow drift of the machines could look like a difference between configurations. Rounds spread
every configuration over the whole campaign.

Each run follows the ICCA procedure, and adds resource sampling and a cold read:
1. Start a fresh cluster, wait until all drives are online, check the layout.
2. Start resource sampling on every server and the client: one sample per second of CPU, memory,
   network, disk and the MinIO process, from `/proc`.
3. Upload the 100 files (0.5MB dataset) and measure the bytes added on disk (storage overhead).
4. **Read-only:** 50 warm-up reads (discarded), then 200 timed random reads, one at a time.
5. **Cold read:** drop the page cache on every server, then read every object once in random order.
   This answers the question whether the ICCA reads came from memory.
6. **Mixed:** 70% reads and 30% writes for 60 s (5 s warm-up discarded).
7. Stop sampling, collect the MinIO logs, stop and wipe the cluster.

## E2: degraded reads (2 repetitions per configuration)

On a fresh cluster with the data uploaded, servers are made to fail in three ways:

| Method | What happens | What it shows |
|---|---|---|
| stop | MinIO is stopped normally (SIGTERM) | a clean shutdown |
| kill | the MinIO process is killed (SIGKILL) | a crash |
| netdrop | all incoming traffic to the MinIO port is blocked with iptables | a network failure; requests hang until a timeout |

For each method, 1 and then 2 of the last servers fail (beyond the parity limit where that applies).
Every read is logged, with every attempt, its time and its error code. Retries in the S3 client are
turned off, so every attempt is visible. Two kinds of client are measured:
- **aware:** the client is told which servers are down and uses only the others, as in ICCA;
- **unaware** (1 failed server): the client uses all servers and moves to the next one when one fails,
  like a client that does not know about the failure. For replication this is real failover, which the
  ICCA test did not measure.

After each failure the servers are restored, and the time until the cluster is complete again is
recorded. `mc admin trace` and the server logs are saved for EC configurations. They show where the
time of a slow read is spent.

## E4: concurrency and object size (3 repetitions)

For every configuration and every dataset (0.5MB, 5MB, 50MB): a fresh cluster and an upload, then
read-only passes with 1, 4 and 16 parallel readers, in a random order. Warm-up reads are discarded.

## Healing (2 repetitions per EC configuration)

On a fresh cluster with the data uploaded:
1. MinIO on the last server is stopped.
2. Its first data drive is wiped.
3. MinIO is started again, and the script measures how long it takes until every object has its
   metadata (`xl.meta`) on the wiped drive again. MinIO rebuilds a new drive in the background.

Replication is not included, because its copies are made by the client, not by MinIO.

## Repeat test for the failed runs (10 repetitions of EC 4+2 and EC 7+3)

Two runs of the conference study were excluded: one had failed reads and less data on disk than expected,
the other had more data than expected. The cause could not be found from what was saved. This stage repeats
the start of those runs. No request is retried.
1. A fresh cluster is started and the data is uploaded.
2. The bytes of every object on every drive are measured 2 s after the upload, 30 s after it, and after
   the reads.
3. Every object is read once through every server.

Error codes of failed requests are saved in every experiment (`errors.csv`), and the server logs are kept.

## Rules that protect the results

- Every run starts with empty drives and a fresh cluster.
- The order of runs is random, from a saved seed.
- A failed run is recorded in `incidents.log` and `state.json`, and is not repeated automatically. If it
  is repeated on request, the old files are kept next to the new ones.
- A run interrupted half-way is started again, and its partial files are kept as `*.interrupted-N`.
- Nothing is parsed from printed text. Every operation is written to CSV as it happens.
- The zip contains the exact code commit, the settings and the hosts file used.

## Output (inside the zip)

```
results/<run>/
  preflight.json  plan.json  state.json  incidents.log  datasets_manifest.json  collect.json
  hardware/<machine>.txt          baseline/<server>/{ping.txt,iperf3.json,fio_drive*.json}
  smoke/ ...                      sampler_check/{without_sampling,with_sampling}/
  e1/<config>/rep<round>/         upload.csv read.csv read_cold.csv mixed.csv overhead.json layout.json
                                  phases.csv resources.csv run.json hosts/<machine>/{resources.csv,minio.log}
  e2/<config>/rep<k>/             failure_reads.csv failure_summary.csv trace.jsonl ...
  e4/<config>/<size>/rep<k>/      read_c1.csv read_c4.csv read_c16.csv ...
  healing/<config>/rep<k>/        healing.json healing_timeline.csv healing_info.jsonl ...
  repeat/<config>/rep<k>/         repeat.json upload.csv disk.csv read_all.csv errors.csv (if any) ...
  summaries/                      e1_summary.csv e1_table_x.tex e2_failure_summary.csv e4_summary.csv healing_summary.csv
                                  repeat_summary.csv
```

## Significance tests (after the run)

On the computer that analyses the results (needs `scipy`):
```bash
python -m bench.significance results/<run>
```

## Runtime: native or Docker

`minio_runtime` in `hosts.yaml` chooses how MinIO runs on the servers. `native` runs the MinIO program directly;
`docker` runs it in a container on each server (host networking, data directories mounted at the same paths, the
container running as the login user, the image pinned by digest in `configs.json`). The runtime and the Docker
version are written to `preflight.json` and the hardware record, and the hosts file is in the zip. One campaign
uses one runtime. Container overhead is small with host networking and bind mounts, but it is not zero, so results
from the two runtimes are never pooled, and a comparison of the two is a separate experiment.

## Known limits

- One client machine. The servers share one switch, so this is not a wide-area or multi-rack setup.
- Replication is still done by the client, as in ICCA. A server-side replication baseline (for example
  Ceph) is not part of this package.
- Clock offsets between machines are recorded but not corrected in the resource summaries. With chrony
  running they are normally a few milliseconds.
- The healing time is measured from file metadata on the drive. It does not check every byte.
