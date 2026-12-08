# Release path model (Quint)

`release_path.qnt` models the release path: the version pull request, the merge, the release gate, the tag, the publish job, the Maven Central deployment (accepted, then `PUBLISHED` or `FAILED`), the checks after publishing and the GitHub release. `release_path_test.qnt` runs fixed paths through the model.

The model was written for the release path design of the event-store-adapter repositories (the js shape of j5ik2o/event-store-adapter-js#1158 applied to java, kotlin, scala, rs and go). The R2b part models what `.github/central-rules.py` decides before an upload:

- `RECORD_VIEW`: the precheck sees a deployment only through its record (the `central-deployment-<attempt>-<ID>` artifact, or a line in the `CENTRAL_DEPLOYMENTS` variable). A job can fail after the upload step starts and before the ID is recorded.
- `UNKNOWN_DETECTED`: such an attempt is always seen as started (`may_have_uploaded` in `central-rules.py` counts a job as uploaded unless it proves otherwise).
- `UNKNOWN_STOPS`: an attempt that may have uploaded without a record stops every later upload.
- `NONE_SKIPS_QUERY`: the rejected rule where a `=none` line skipped the status query. The instance `noneSkipsQuery` shows that rule breaks the invariants.
- `PRECHECK_LATEST_TAG`: the precheck checks that this version is still the latest tag. The instance `noLatestTagCheck` drops the check and breaks I2 (a `FAILED` version re-run after a later version is `PUBLISHED`), which shows the check is needed. The model decides and uploads in one action, so it always reads the tags at the moment it decides; that `central-portal.py` reads the tags again after a wait is checked by `test_precheck_rereads_the_tags_after_waiting`.

- Concurrency groups (`release-tag` for the tag job, `release-publish` for the publish job): a job that arrives in a group replaces the job waiting there. Every arrival counts, the first run and every re-run (of a failed job or of a cancelled run), whatever its version or commit, so a re-run of an older version can replace the waiting job of a newer one ([#863](https://github.com/j5ik2o/event-store-adapter-java/issues/863)). `RERUN_CANCELLED`: a person re-runs a cancelled run. The instance `cancelledLeftAlone` leaves cancelled runs alone (the recovery row before #863) and breaks I8 and I8b: the latest tag stays unpublished, or a merged version above the latest tag stays untagged, with nothing left to run. The tag gate does not require the commit to be the head of `main` (a merge that does not change the version can come after it), so I8b checks every untagged version commit above the latest tag.

This repository is event-store-adapter-scala. The model is synced with the canonical `release_path.qnt` of j5ik2o/event-store-adapter-rs (at `f3273c4d`, [rs#399](https://github.com/j5ik2o/event-store-adapter-rs/pull/399) and [rs#401](https://github.com/j5ik2o/event-store-adapter-rs/pull/401)), which builds on this repository's model (review on #934) and the kotlin/java models. The scala instances (`scala`, `scalaNoManual`, `scalaReleasesOnly`, `scalaNoRequired`, `scalaBeforeR5`, `scalaOldBumpLive`) keep `RELEASE_AFTER_CONFIRM = false`, `PRECHECK_ACCEPTED_LATEST = false`, and `TARGET_REFUSES_REPUBLISH = false`, and have the R5 shape of this repository:

- `INIT_VER = 1, INIT_PRE = false`: R5 adds the `version` file with `5.2.0` (no pre-release). The merge of R5 itself (its parent has no `version`, so the tag job releases nothing) and the lightweight tag `v5.2.0` are outside the model; the release gate tests cover them.
- `LEGACY = Set(1)`: the tag `v5.2.0` exists, but 5.2.0 is not on Maven Central. It is published by re-running all jobs of the 2026-11-11 `publish` run 42967443751, which has no release gate (`publishLegacy`).
- `REQUIRED_PUBLISHED = Set(1)`: the release gate setting `REQUIRED_PUBLISHED = '5.2.0'` in `.github/release-gate.py`. The gate refuses every newer version, in the tag job and in the `publish` workflow, until repo1 serves the twelve POMs of 5.2.0.
- `RECORD_VIEW = true`: the precheck sees deployments only through their records, as in `javaR2b` and `kotlin`.

`scala`, `scalaNoManual` and `scalaReleasesOnly` are expected to have no violation; `scalaNoRequired` drops the setting and breaks I6b (`legacyBeforeNewer`). `scalaPathsTest` runs the fixed paths of `kotlinPathsTest` with the scala constants. `scalaBeforeR5` and `scalaOldBumpLive` describe the time before R5 (the old Bump Version stopped, or still running).

Outside the model: a tag made by hand on a commit before R5 (`a68723e` of `v5.2.0` or earlier). Such a commit runs its old `publish.yml` (tags `v*`, no gate), which could publish a newer version before 5.2.0. `pushTagByHand` only tags the head after R5, and the scala instances have `OLD_PUBLISH = false`, so `MANUAL_TAGS = true` does not cover that path. CONTRIBUTING forbids such tags; tag rulesets would close it structurally.

Invariants are `safety` (I1 to I11, with I8b `untaggedReleaseRecoverable`, I6c `requiredVisibleBeforeNewer`, I8c `publishedReleaseRecoverable`, I8d `legacyRecoverable`, and I17 `releaseOnlyAfterConfirmed` under `RELEASE_AFTER_CONFIRM`).

## Legacy wait-timeout design (`rs#390`, `scala#937`, `rs#385`)

Pre-migration versions (`LEGACY`, e.g. `v5.2.0` in kotlin and scala) are published by re-running the old release workflow (`publishLegacy`) under manual procedure R3 (verify no `Processing` or `Published` deployment exists on Central Portal before re-running). They do not run the new `publishJob` / `resumePublishJob` workflow.

- **State on `confirmPoll` wait timeout (`waitTimedOut`)**: For `LEGACY` versions, `confirmPoll` does not delete `confirm[v]` and does not add `v` to `publishFailed` (matching `portalResolveAt`'s `Failed` branch). Instead, it marks `confirm[v]` as `TimedOut` with `whileProcessing: true`.
- **Recovery paths**:
  - While `Processing` or after `Published` (with reflection delay `d > 0`): `rerunConfirm(v)` resets `confirm[v]` to `Waiting` (allowed for `LEGACY` even when `whileProcessing` is `true`, modeling the operator re-checking Central Portal / repo1), and `confirmPoll(v)` advances `clock` until `isVisible(s, v)` and `Confirmed` hold.
  - If Central Portal resolves to `Failed`: `publishLegacy(v)` can resubmit under R3.
- **No duplicate legacy publish**: Because `LEGACY` versions never enter `publishPending`, `publishFailed`, or `publishSkipped`, `rerunPublishJob` / `publishJob` (including `OLD_PUBLISH` in `scalaBeforeR5`) can never run on a `LEGACY` version or race with manual `publishLegacy`.
- **Invariant and witness**: `I8d` (`legacyRecoverable`, included in `safety`) asserts that `LEGACY` versions never enter `publishPending`/`publishFailed`/`publishSkipped` and always keep a recoverable `confirm` entry while `inFlightOrDone` and not yet visible. `wLegacyWaitTimedOut` witnesses reachability of the `LEGACY` wait-timeout state, and `legacyTimeoutTest` exercises the `scala#937` path end to end.
- **Scope and limits**: `confirmPoll` polls at the current `clock` (`t0`) first and advances `clock` by 1 only when waiting for the next poll (`rs#386`, [rs#399](https://github.com/j5ik2o/event-store-adapter-rs/pull/399)), so the `k`-th poll runs at `t0 + (k - 1)` matching the implementation's sleep position. Time is abstracted as discrete `confirmPoll` ticks; wall-clock drift and out-of-band workflow edits outside the modeled actions are not modeled.

Changes made in this repository (review on #934), all checked against `publish.yml`:

- `jobOk`: the release job ended with success. For asynchronous portals (`ASYNC_PORTAL = true`, Maven Central), `jobOk` is recorded when its wait step reads `PUBLISHED` (`confirmPoll`) or its precheck reads the deployment as published (`resumePublishJob`, a run or re-run that uploads nothing), and a waiting publish job becomes re-runnable (`publishFailed`) only when `confirmPoll` reads `FAILED` and transitions `confirm[v]` to `Rejected`, preventing a rerun from overwriting a `Waiting` confirmation before `Rejected` is observed (`rs#382`, [rs#401](https://github.com/j5ik2o/event-store-adapter-rs/pull/401)). For synchronous targets (`ASYNC_PORTAL = false`, such as crates.io and npm), `jobOk` is recorded when `publishJob` finishes without failure or duplicate refusal. `githubRelease` needs `jobOk`, as the `github-release` job needs the outputs of the release job. A job that fails after the upload, or whose wait times out while the deployment is still processing, leaves no confirm and no release: the recovery is to re-run the release job. `rerunConfirm` is only for the repo1 timeout of the `Check Maven Central` job. `supplyId` no longer starts the confirm by itself.
- `RELEASE_AFTER_CONFIRM` & I17 `releaseOnlyAfterConfirmed`: for rs (R6), the GitHub release is created only after `confirm[v]` reaches `Confirmed`. Scala instances keep `false` (Maven Central shape: release follows `PUBLISHED`).
- `PRECHECK_ACCEPTED_LATEST`: for rs (R6), the precheck takes the greatest version from every accepted version (`maxOf(r.published)`), not only `visibleLatest`. Scala instances keep `false`.
- `TARGET_REFUSES_REPUBLISH`: when `true`, a duplicate `submit` on an already `Processing` or `Published` version records the version in `publishFailed` (modeling targets such as npm that reject republishing the same version and fail the job; `LEGACY` and `TAG_IS_PUBLISH` are excluded; `rs#382`, [rs#401](https://github.com/j5ik2o/event-store-adapter-rs/pull/401)). Scala instances keep `false`.
- I6c `requiredVisibleBeforeNewer`: a version newer than the required version is in flight or published only when the required version is visible on repo1, not only `PUBLISHED` in the Portal. I6b alone does not catch a gate that reads the Portal state (checked by changing `requiredPublished` to read `published`: I6c is violated, I6b is not).
- I8c `publishedReleaseRecoverable`: a published latest version without a GitHub release can still get one by the documented steps.
- `noLatestTagCheck` drops the latest-tag check of the model's single publish action, which stands for both the publish gate and the precheck (the model decides and uploads in one step). It shows that a latest-tag check right before the upload is needed; `publish.yml` makes it three times (the gate, the precheck after its wait, and the gate again right before the upload).

In CI (`run-quint.sh ci`), every `quint test` runs (fixed paths, including `javaR2bPathsTest`), and `quint run` samples the three scala instances (no violation expected) and six instances that must violate an invariant (`scalaNoRequired` and the R2b failure cases). The random runs of `javaR2b`, `javaR2bReleasesOnly` and the other instances are in `full` only. Instances whose names describe a missing safeguard (`stepRecordDropped`, `unknownIgnored`, `noneSkipsQuery`, `cancelledLeftAlone` and others) are expected to violate an invariant.

## Running

```sh
bash .github/quint/run-quint.sh ci          # what CI runs: typecheck, every quint test (release_path + dynamodb_occ), positive and negative instances with 500 samples
bash .github/quint/run-quint.sh full 3000   # every instance (release_path + dynamodb_occ); run it locally when a model changes and put the result in the pull request
```

The script uses `quint` from `PATH`, or the command in `QUINT` (CI uses `npx --yes @informalsystems/quint@0.32.0`).

When `central-rules.py` changes what it decides, change `release_path.qnt` first, then the code.

---

# DynamoDB EventStore OCC model (`dynamodb_occ.qnt`)

`dynamodb_occ.qnt` is a clean-room Quint specification of the runtime DynamoDB EventStore protocol exposed by `event-store-adapter-scala`: optimistic concurrency control (OCC), monotonic contiguous `seq_nr`, snapshot/event consistency, concurrent conflict-and-retry, and non-atomic `BatchGetItem` snapshot reads with replay consistency. `dynamodb_occ_test.qnt` executes deterministic paths and witness reachability tests against the model.

Unlike dynamic-range specs that fail Apalache's constant-bound requirement (`Expected a constant integer expression`), `dynamodb_occ.qnt` is designed for both random simulation (`quint run`) and Apalache symbolic bounded model checking (`quint verify`) by using static constant bounds (`1.to(MAX_SEQ)`), flat integer event keys (`a * (MAX_SEQ + 1) + seqNr`), fixed-width `SeqBits` bitvectors (`MAX_SEQ <= 5`), and independent `var` state variables (enabling Apalache `UNCHANGED` frame pruning).

## Criterion 1: Real-System Correspondence

`event-store-adapter-scala` exposes `EventStore[P, A]` / `EventStoreAsync[P, A]` via `DynamoDbEventStores.of` / `ofAsync` (and deprecated `EventStore.ofDynamoDB` / `EventStoreAsync.ofDynamoDB`), delegating through `JavaEventStoreAdapter` / `JavaAsyncEventStoreAdapter` (`core/src/main/scala/.../internal/`) to `io.github.j5ik2o:event-store-adapter-java-dynamodb:5.2.0` (`DynamoDbEventStore`), whose wire protocol is verified by `conformance/dynamodb/*.json`.

### State Variables

| Model State Variable | Real DynamoDB / Scala-Java Correspondence |
|---|---|
| `journal: int -> int` (`eventKey(aid, seq_nr) -> eventId`) | `journal` table (`PK=aid (S)`, `SK=seq_nr (N)`): `DynamoDbEventWrite.eventWrites` Put, `DynamoDbEventRead.prepare` Query (`conformance/dynamodb/layout.json`) |
| `headSeq: aid -> int`, `headLastEventId: aid -> int` | `head` table (`PK=aid (S)`, `seq_nr (N)` serves as both current head and OCC version token, `events (L)`): `DynamoDbEventWrite.eventWrites` Put/Update (`0` = absent) |
| `snapSeq: aid -> int`, `snapBits: aid -> SeqBits` | `snapshot` table current item (`PK=aid (S)`, `SK=skey (N)=0`, `seq_nr (N)`, `payload (B)`): `DynamoDbEventWrite.prepare` snapshot Put, `DynamoDbSnapshotRead` BatchGetItem (`0` = absent) |
| `writers: w -> WriterState` | Concurrent callers holding `EventStore[P, A]` / `EventStoreAsync[P, A]` and `SnapshotReadResult[A](snapshot, headSeqNr)` (`SnapshotReadResult.scala`) |
| `commitLog`, `commitCount`, `nextEventId`, `flags` | Ghost / specification history variables and witness flags used only by invariants and witnesses |

### Actions and DynamoDB Condition Expressions

| Model Action | Scala / Java Method & DynamoDB Request | Guard / `ConditionExpression` |
|---|---|---|
| `readHeadFirst` → `readSnapshotSecond` | `getLatestSnapshotById` → `DynamoDbSnapshotRead.read` / `readAsync` (`BatchGetItem`, `ConsistentRead=true`) | Non-atomic across `head` and `snapshot(skey=0)`; concurrent commits may interleave (`R-8`: `snap.seqNr > headSeqNr`). If `head` is absent, returns `None` (`R-1`). |
| `readSnapshotFirst` → `readHeadSecond` | Same `BatchGetItem` with opposite item arrival order | Models `head` advancing ahead of `snapshot(skey=0)` (`headSeqNr > snap.seqNr`) and `R-1` when `head` is absent. |
| `readEventsSince` | `getEventsByIdSinceSeqNr` → `DynamoDbEventRead.prepare` (`Query`, `aid = :aid AND seq_nr >= :seq_nr`, `ConsistentRead=true`, `ScanIndexForward=true`) | Replays from `snapshot.seqNr + 1` (or `1` when no snapshot), per `SnapshotReadResult.scala` contract. |
| `persistEvent` | `EventStore.persistEvent` / `EventStoreAsync.persistEvent` → `DynamoDbEventWrite.prepare` (`TransactWriteItems`: `journal` Put + `head` Put/Update) | `journal`: `attribute_not_exists(aid)` (composite key `(aid, seq_nr)`). `head` (`seq_nr == 1`): `attribute_not_exists(aid)` (`ReturnValuesOnConditionCheckFailure=ALL_OLD`). `head` (`seq_nr > 1`): `seq_nr = :prev` (`:prev = seq_nr - 1`, `ALL_OLD`). |
| `persistEventAndSnapshot` | `EventStore.persistEventAndSnapshot` / `EventStoreAsync.persistEventAndSnapshot` → `DynamoDbEventWrite.prepare` (`TransactWriteItems`: `journal` Put + `head` Put/Update + `snapshot(skey=0)` Put) | Same `journal` and `head` conditions + `EventStoreInputValidation.checkSnapshotSeqNr` (`W-9`: `snapshot.seq_nr == event.seq_nr`). `snapshot(skey=0)` Put has no condition of its own and relies on `TransactWriteItems` atomicity. |
| `retryAfterConflict` | Caller retry loop after `OptimisticLockException` (`DynamoDbEventWrite.classify` on `ConditionalCheckFailed` with `seq_nr <= oldHead`, `seq_nr == 1`, or `TransactionConflict`) | Reloads from `getLatestSnapshotById` + `getEventsByIdSinceSeqNr` before re-attempting write. |
| `attemptGapWrite` | `persistEvent` with `seq_nr = head + 2` | Rejected by `head` condition (`seq_nr = :prev` / `attribute_not_exists(aid)`); classified as `ContractViolationException("W-8")` when `seq_nr - oldHead >= 2`. |
| `attemptZeroSeqWrite` | `persistEvent` with `seq_nr = 0` | Rejected before DynamoDB call by `Validation.checkSeqNr` (`W-6`). |
| `attemptMismatchedSnapshotWrite` | `persistEventAndSnapshot` with `snapshot.seq_nr != event.seq_nr` | Rejected before DynamoDB call by `Validation.checkSnapshotSeqNr` (`W-9`). |

## Criterion 2: Assumptions, Bounds, and Out-of-Scope Boundaries

- **Model bounds**:
  - `dynamodbOcc`: `AGGREGATES = 1.to(2)`, `WRITERS = 1.to(3)`, `MAX_SEQ = 4`.
  - `dynamodbOccHighContention`: `AGGREGATES = Set(1)`, `WRITERS = 1.to(3)`, `MAX_SEQ = 5`.
  - `dynamodbOccVerify`: `AGGREGATES = Set(1)`, `WRITERS = 1.to(2)`, `MAX_SEQ = 3` (registered in `quint-verify.json` for Apalache `quint verify --max-steps=5 --invariant=safety`).
  - Random exploration: `STEPS = 30`, `SEED = 7`, `500` samples in `run-quint.sh ci`, `3000` samples in `run-quint.sh full`.
- **Assumptions**:
  - Single-item reads (`head`, `snapshot(skey=0)`) and `journal` queries use `ConsistentRead = true` (matches `DY-9`, `DY-10`, `DY-11`).
  - `TransactWriteItems` provides serializable all-or-nothing atomicity across `journal`, `head`, and `snapshot(skey=0)` in the positive instances.
  - Event payloads are abstracted as unique monotonic integer IDs in `journal` / `commitLog`; snapshot and restored writer coverage is tracked as exact `SeqBits` bitvectors over `1..MAX_SEQ` (`MAX_SEQ <= 5`) so any missing or skipped sequence is immediately observable.
- **Intentionally unmodeled (out of scope)**:
  - **S3 payload offloading**: Deferred to a dedicated Tier 2 model.
  - **Snapshot retention and TTL** (`DynamoDbSnapshotRetention`, `skey = seq_nr` history items, `active_history_seq_nr` GSI, `ttl`): Runs best-effort after transaction commit and cannot alter commit outcome or `skey = 0` current snapshot state (`conformance/dynamodb/retention.json`).
  - **Network partitions / indeterminate commit outcomes** (timeout after server commit, SDK transport retries): `DynamoDbEventStore` maps non-cancellation transport failures directly to `StorageException` without client-side idempotency tokens.
  - **Item size limits (`DynamoDbItemSize` 400KB), `Query` pagination (`LastEvaluatedKey`), `BatchGetItem` retry backoff (`Sleeper`), `__config__` initialization (`DynamoDbConfigurationInitializer`), `occurred_at` wall-clock timestamps, and serializer failures**: Orthogonally covered by `conformance/dynamodb/{configuration,item-shapes,read,write-errors}.json`.

## Criterion 3: Positive Invariants, Negative Mutations, and Witness Reachability

### Positive Invariants (`safety`)

1. `seqNrMonotonicAndContiguous` (I1): `headStepBroken == false`; when `headSeq[a] > 0`, `headSeq[a] <= MAX_SEQ` and `journal` keys for `a` equal `1..headSeq[a]` (no gaps, no orphans). When `headSeq[a] == 0`, `journal` and `snapshot` for `a` are empty.
2. `noDuplicateOrOverwrite` (I2): `journalOverwritten == false`, and every stored `journal[eventKey(a, k)]` matches the immutable `commitLog[eventKey(a, k)]`.
3. `snapshotConsistentWithJournal` (I3): `snapMonoBroken == false`; when `snapSeq[a] > 0`, `headSeq[a] > 0`, `snapSeq[a] <= headSeq[a]`, and `snapBits[a]` equals `prefixBits(snapSeq[a])` and is a subset of `journal` for `a`.
4. `headMatchesLatestJournal` (I4): `headSeq[a] == maxJournalSeqOf(journal, a)` and `journal[eventKey(a, headSeq[a])] == headLastEventId[a]`.
5. `replayConsistency` (I5): Every writer in `ReadyToWrite` holds `loadedHasDuplicate == false` (no overlap between snapshot `baseBits` and replayed `fetched` bits) and `loadedBits == prefixBits(loadedSeqNr)` with `0 <= loadedSeqNr <= commitCount[a]` (even after non-atomic `R-8` reads where `observedSnapSeq > observedHeadSeq`), and combining current `snapBits[a]` with `journal` from `snapSeq[a] + 1` has no overlap and equals `prefixBits(commitCount[a])`.
6. `occLinearizable` (I6): `commitCount[a] == headSeq[a]` (no lost updates under concurrent writers).

### Negative Mutation Instances (Non-Vacuity Proofs)

| Negative Instance | Disabled Safeguard | Expected Violated Invariant |
|---|---|---|
| `noHeadOccCheck` | `CHECK_HEAD_OCC = false` (drops `head` `ConditionExpression`) | `seqNrMonotonicAndContiguous` |
| `noJournalNotExists` | `CHECK_HEAD_OCC = false`, `CHECK_JOURNAL_NOT_EXISTS = false` (drops `journal` `attribute_not_exists(aid)`) | `noDuplicateOrOverwrite` |
| `noSnapshotSeqCheck` | `CHECK_SNAPSHOT_SEQ_MATCH = false` (drops `W-9` check) | `snapshotConsistentWithJournal` |
| `nonAtomicWrite` | `ATOMIC_TX = false` (allows partial `journal` write when `head` fails) | `seqNrMonotonicAndContiguous` |
| `replayFromHeadBug` | `REPLAY_FROM_SNAP_PLUS_ONE = false` (replays from `headSeqNr + 1` instead of `snapshot.seqNr + 1`) | `replayConsistency` |

### Witnesses and Path Tests (`dynamodb_occ_test.qnt`)

`dynamodbOccPathsTest` exercises all actions and reaches all 8 witnesses (`wEventOnlyCommitted`, `wEventAndSnapCommitted`, `wConflictObserved`, `wConflictThenRetrySucceeded`, `wSnapAheadOfHeadObserved`, `wGapRejected`, `wInvalidInputRejected`, `wReplayCompleted`), including conformance scenarios `R-1`, `R-8` (`dynamodb-snapshot-ahead-of-head`), `W-6`, `W-8`, `W-9`, and `DY-19`. `replayFromHeadBugTest` verifies that the `R-8` double-apply path (`observedHeadSeq = 1`, `observedSnapSeq = 2`, replaying from `observedHeadSeq + 1`) sets `loadedHasDuplicate` and violates `replayConsistency`.

## Criterion 4: CI Integration

- **Random simulation & path tests**: `.github/quint/run-quint.sh` executes `dynamodb_occ.qnt` and `dynamodb_occ_test.qnt` alongside `release_path.qnt` in both `ci` (500 samples, invoked by `.github/workflows/ci.yml`'s `Check the release model` job with a 5-minute timeout) and `full` (default 3000 samples).
- **Apalache symbolic verification**: `quint-verify.json` registers `dynamodbOccVerify` (`--max-steps=5 --invariant=safety`, `timeout_sec: 300`), executed by `.github/workflows/quint-verify.yml`.

## Quint ITF Trace-Replay MBT (`dynamodb_occ_mbt.qnt`)

`dynamodb_occ_mbt.qnt` is a thin MBT wrapper that references `dynamodb_occ.qnt` via qualified import without modifying the base specification. It defines two profiles (`dynamodbOccMbt` and `dynamodbOccMbtHighContention`) with single-step atomic snapshot reads (`readLatestSnapshot` and `retryReadLatestSnapshot`) matching the local Memory and SQLite backends.

```sh
sbt -Dquint.mbt.run=true ++2.13.18 "testOnly com.github.j5ik2o.event.store.adapter.scala.quintmbt.*"
sbt -Dquint.mbt.run=true ++3.6.4   "testOnly com.github.j5ik2o.event.store.adapter.scala.quintmbt.*"
```

- **Important**: Always pass `-Dquint.mbt.run=true` (or `QUINT_MBT_RUN=1`). Normal `sbt test` excludes the `QuintMbt` tag by default so environments without `quint` do not fail; omitting `-Dquint.mbt.run=true` with `testOnly` reports 0 executed tests and exits green without running MBT.
- **Quint version & `QUINT_CMD`**: Requires Quint `0.32.0`. Override the binary via `QUINT_CMD` (a path, whitespace-separated command, or JSON string array such as `'["npx","--yes","@informalsystems/quint@0.32.0"]'`).
- **Reproducibility contract**: `trace_<seq>.itf.json` ranks traces by Quint's internal `best_traces` quality order; the reproducibility unit is the full run under the same `--seed`, `--n-traces`, `--max-samples`, `--max-steps`, and `quint 0.32.0` (create the `--out-itf` parent directory with `mkdir -p` before manual runs).
