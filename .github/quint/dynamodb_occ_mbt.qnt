// -*- mode: Bluespec; -*-
//
// dynamodb_occ.qnt に対する Quint ITF トレース再生 MBT（Model-Based Testing）用の薄いラッパー。
// 既存の dynamodb_occ.qnt を一切変更せず、qualified import で参照する。

module dynamodb_occ_mbt_common {
  const MBT_AGGREGATES: Set[int]
  const MBT_WRITERS: Set[int]
  const MBT_MAX_SEQ: int

  import dynamodb_occ(
    AGGREGATES = MBT_AGGREGATES,
    WRITERS = MBT_WRITERS,
    MAX_SEQ = MBT_MAX_SEQ,
    CHECK_HEAD_OCC = true,
    CHECK_JOURNAL_NOT_EXISTS = true,
    CHECK_SNAPSHOT_SEQ_MATCH = true,
    ATOMIC_TX = true,
    REPLAY_FROM_SNAP_PLUS_ONE = true
  ) as occ from "./dynamodb_occ"

  pure val AGGREGATES: Set[int] = occ::AGGREGATES
  pure val WRITERS: Set[int] = occ::WRITERS

  action init: bool = occ::init

  // 単一ステップでの getLatestSnapshotById（Idle -> SnapshotReadDone）
  // R-8（observedSnapSeq > observedHeadSeq）フラグ更新式は dynamodb_occ.qnt と同等に保持する
  // （Memory / SQLite の原子的読取りでは成立せず false のまま）。
  action readLatestSnapshot(w: int, a: int): bool = all {
    WRITERS.contains(w),
    AGGREGATES.contains(a),
    occ::writers.get(w).phase == occ::Idle,
    val hSeq = occ::headSeq.get(a)
    val curSnapSeq = occ::snapSeq.get(a)
    val hasSnap = hSeq > 0 and curSnapSeq > 0
    val obsSnapSeq = if (hasSnap) curSnapSeq else 0
    val obsSnapBits = if (hasSnap) occ::snapBits.get(a) else occ::emptyBits
    val snapAhead = hasSnap and obsSnapSeq > hSeq
    val nextW = {
      ...occ::idleWriter,
      phase: occ::SnapshotReadDone,
      aid: a,
      observedHeadSeq: hSeq,
      observedHasSnap: hasSnap,
      observedSnapSeq: obsSnapSeq,
      observedSnapBits: obsSnapBits,
    }
    all {
      occ::journal' = occ::journal,
      occ::headSeq' = occ::headSeq,
      occ::headLastEventId' = occ::headLastEventId,
      occ::snapSeq' = occ::snapSeq,
      occ::snapBits' = occ::snapBits,
      occ::writers' = occ::writers.put(w, nextW),
      occ::nextEventId' = occ::nextEventId,
      occ::commitLog' = occ::commitLog,
      occ::commitCount' = occ::commitCount,
      occ::flags' = {
        ...occ::flags,
        hasSnapAheadOfHead: occ::flags.hasSnapAheadOfHead or snapAhead,
      },
    },
  }

  // 競合後の単一ステップ再読込み（Conflict -> SnapshotReadDone、hadConflict = true を保持）
  action retryReadLatestSnapshot(w: int): bool = all {
    WRITERS.contains(w),
    occ::writers.get(w).phase == occ::Conflict,
    val curW = occ::writers.get(w)
    val a = curW.aid
    val hSeq = occ::headSeq.get(a)
    val curSnapSeq = occ::snapSeq.get(a)
    val hasSnap = hSeq > 0 and curSnapSeq > 0
    val obsSnapSeq = if (hasSnap) curSnapSeq else 0
    val obsSnapBits = if (hasSnap) occ::snapBits.get(a) else occ::emptyBits
    val snapAhead = hasSnap and obsSnapSeq > hSeq
    val nextW = {
      ...occ::idleWriter,
      phase: occ::SnapshotReadDone,
      aid: a,
      observedHeadSeq: hSeq,
      observedHasSnap: hasSnap,
      observedSnapSeq: obsSnapSeq,
      observedSnapBits: obsSnapBits,
      hadConflict: true,
    }
    all {
      occ::journal' = occ::journal,
      occ::headSeq' = occ::headSeq,
      occ::headLastEventId' = occ::headLastEventId,
      occ::snapSeq' = occ::snapSeq,
      occ::snapBits' = occ::snapBits,
      occ::writers' = occ::writers.put(w, nextW),
      occ::nextEventId' = occ::nextEventId,
      occ::commitLog' = occ::commitLog,
      occ::commitCount' = occ::commitCount,
      occ::flags' = {
        ...occ::flags,
        hasSnapAheadOfHead: occ::flags.hasSnapAheadOfHead or snapAhead,
      },
    },
  }

  action readEventsSince(w: int): bool = occ::readEventsSince(w)
  action persistEvent(w: int): bool = occ::persistEvent(w)
  action persistEventAndSnapshot(w: int): bool = occ::persistEventAndSnapshot(w)
  action finishReadOnly(w: int): bool = occ::finishReadOnly(w)
  action attemptGapWrite(w: int, a: int): bool = occ::attemptGapWrite(w, a)
  action attemptZeroSeqWrite(w: int, a: int): bool = occ::attemptZeroSeqWrite(w, a)
  action attemptMismatchedSnapshotWrite(w: int): bool = occ::attemptMismatchedSnapshotWrite(w)

  action step: bool = any {
    nondet w = WRITERS.oneOf()
    nondet a = AGGREGATES.oneOf()
    readLatestSnapshot(w, a),
    nondet w = WRITERS.oneOf()
    readEventsSince(w),
    nondet w = WRITERS.oneOf()
    persistEvent(w),
    nondet w = WRITERS.oneOf()
    persistEventAndSnapshot(w),
    nondet w = WRITERS.oneOf()
    retryReadLatestSnapshot(w),
    nondet w = WRITERS.oneOf()
    finishReadOnly(w),
    nondet w = WRITERS.oneOf()
    nondet a = AGGREGATES.oneOf()
    attemptGapWrite(w, a),
    nondet w = WRITERS.oneOf()
    nondet a = AGGREGATES.oneOf()
    attemptZeroSeqWrite(w, a),
    nondet w = WRITERS.oneOf()
    attemptMismatchedSnapshotWrite(w),
  }

  val safety: bool = occ::safety
}

// 標準プロファイル：2 集約・3 並列ライター・MAX_SEQ=4
module dynamodbOccMbt {
  import dynamodb_occ_mbt_common(
    MBT_AGGREGATES = 1.to(2),
    MBT_WRITERS = 1.to(3),
    MBT_MAX_SEQ = 4
  ).*
}

// 高競合プロファイル：1 集約・3 並列ライター・MAX_SEQ=5
module dynamodbOccMbtHighContention {
  import dynamodb_occ_mbt_common(
    MBT_AGGREGATES = Set(1),
    MBT_WRITERS = 1.to(3),
    MBT_MAX_SEQ = 5
  ).*
}
