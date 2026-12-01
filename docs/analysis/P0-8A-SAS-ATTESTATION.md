# P0–8A — Alibaba SAS Read-Only Production Attestation

**Authorization:** Read-only via `polkaudit-sas` only  
**Attested at:** 2026-12-01 ~21:58–22:00 UTC  
**Decision for Package A:** **GO** (runtime-upgrade milestone remains **PENDING**, non-blocking for additive `i9` deploy)  
**Package B / push / merge / deploy:** **Not initiated** under this gate

---

## 1. Production attestation evidence

| Check | Result |
|-------|--------|
| Host | `polkaudit-sas` → `iZj6c04lbuzflni0ae0qinZ` |
| Deployed Git HEAD | `8a6eb94e44a51e1dd082dd948787aea739fa6734` |
| Alembic | `h8i9j0k1l2m3` |
| `historical_island_blocks` | **Absent** (`to_regclass` NULL) |
| PostgreSQL | **16.15**, DB size **3736 MB** |
| Services | indexer / backend / frontend / console / nginx = **active** |
| Indexer MainPID | `277794` · RSS ≈ **189 MB** · uptime ~5h11m |
| WriterLock | Exactly **one** advisory lock `POLKAUDI` (`504F4C4B41554449`), held by indexer DB session (pid 277866, child of indexer traffic) |
| Host RAM | 1613 MB total · ~665 MB available |
| Disk `/` | 40G · **26G avail (32% used)** |

No credentials or connection strings were printed.

---

## 2. Runtime upgrade (33844574–33844576)

| Item | Result |
|------|--------|
| Cursor / MAX(processed) at attest | **33802716 → advanced to 33802765** during check |
| Blocks 33844574/5/6 in DB | **Not present** |
| Verdict | **PENDING** |

On-chain finalized ≈ **34123516** (upgrade height has passed on Polkadot). Production indexer has **not** reached the boundary yet (~41.8k blocks remaining at ~0.8 blk/s ≈ order of ~15h catch-up; not waited).

Independent marker / 2005002→2005003 / 240 extrinsics / 271 events checks: **not applicable until tip crosses the boundary**.

---

## 3. Cursor and backlog

| Metric | Value |
|--------|-------|
| `range_start` | 33761048 |
| `contiguous_through` / MAX(processed) | **33802765** (was 33802716 at first sample) |
| `coverage_complete` | 0 |
| Processed rows | 41669 (min=range_start) |
| Finalized (public RPC) | **34123516** |
| Outstanding backlog | ≈ **320.8k** blocks |
| Rolling throughput | **36 blocks / 45s** (~0.8 blk/s); **3559 / 60m** |

Indexer is catching up continuously; no gap between `contiguous_through` and MAX(processed_blocks).

---

## 4. DLQ, memory, disk, pruning

### DLQ
| Metric | Value |
|--------|-------|
| Total rows | 268108 (historical pile; **not cleaned** — out of scope) |
| Since 2026-12-01 00:00 | 5012 (contiguity violations at 33781907 during earlier catch-up) |
| Last 2 hours | **0** |
| Newest entry | 2026-12-01 17:19:06 +08 |
| Around upgrade heights | **0** |
| Journal errors (1h) | **0** |

### Memory / disk
- Indexer RSS ~189 MB — healthy for P1-A single-runtime cache  
- Host available RAM ~665 MB — adequate but tight for concurrent heavy jobs  
- Disk 26G free; DB 3.7G

### Latest prune (cron `15 3 * * *`, RETAIN_BLOCKS=100000)
From `/var/log/polkaudit-prune.log` (run ~2026-12-02 03:15 +08):

```
PRUNE_SUMMARY: logical_coverage=[33761048..33793058] physical_retention_cutoff=33693058
physical_min_retained=33761048 tip=33793058 retain_blocks=100000 islands_table=f
deleted_extrinsics=0 deleted_blocks=0 deleted_processed_blocks=0 dead_letter_queue=preserved
```

| Check | Result |
|-------|--------|
| Successful `PRUNE_SUMMARY` | YES |
| Retention | 100k; cutoff below `range_start` → **0 deletions** (expected) |
| Logical coverage preserved | YES (`33761048..tip`) |
| DLQ preserved | YES |
| Indexing after prune | YES (tip advanced past prune-time tip 33793058) |
| Script on host | Hardened (POLKPRUN, island-aware, PRUNE_SUMMARY); sha256 `e79fecdc8a04135eacb92efba2851260930a9b75571f625603b7c2810ad3e44e` matches local `8a6eb94` |

---

## 5. Package A readiness reconfirm

| Item | Result |
|------|--------|
| Diff only approved island integration files | YES (10 files vs `8a6eb94`) |
| `prune-old-blocks.sh` unchanged vs baseline | YES |
| `i9` `down_revision=h8i9j0k1l2m3` | YES |
| GHA stops indexer before `alembic upgrade head` | YES (`remote-deploy.sh`) |
| Deploy does **not** run `island_ingest` | YES (0 refs) |
| `c6613ee` / `a810b54` excluded from feat branch | YES (not ancestors of HEAD) |

---

## 6. Package A decision and blockers

**Package A (code deploy + additive `i9`): GO**

Non-blocking residuals (document in deploy ticket; do not treat as Package A NO-GO):

1. **Runtime upgrade boundary PENDING** — indexer still ~42k blocks short of 33844576.  
2. **Large tip backlog (~321k)** — deploy briefly stops the indexer; expect catch-up resume after restart.  
3. **Historical DLQ volume** — stale; not growing in last 2h; do not clean under this release.  
4. **Tight host RAM (1.6 GB)** — avoid concurrent heavy RPCs during deploy window.

**Package B (island ingest): still NO-GO** without separate owner authorization.  
**This gate:** no push, merge, deploy, migrate, restart, or ingest performed.

---

## Package A deployment authorization

Owner authorized Package A (2026-12-02). Package B remains excluded.
Pre-deploy origin/main confirmed at `8a6eb94`. Uncommitted readiness docs committed with release.
