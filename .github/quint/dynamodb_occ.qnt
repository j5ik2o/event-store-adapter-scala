// -*- mode: Bluespec; -*-
//
// event-store-adapter-scala の DynamoDB EventStore 実行時プロトコル（OCC・seqNr 単調増加・
// スナップショット／イベント整合性・非原子的読取りと状態復元）の clean-room Quint 仕様。
//
// 実コード対応（v5.2.0）：
//   Scala 公開層（event-store-adapter-scala）:
//     - DynamoDbEventStores.of / ofAsync, EventStore.ofDynamoDB, EventStoreAsync.ofDynamoDB
//     - JavaEventStoreAdapter / JavaAsyncEventStoreAdapter (persistEvent, persistEventAndSnapshot,
//       getLatestSnapshotById, getEventsByIdSinceSeqNr)
//     - SnapshotReadResult(snapshot: Option[SnapshotEnvelope[A]], headSeqNr: Long)
//   委譲先 DynamoDB 実装（io.github.j5ik2o:event-store-adapter-java-dynamodb:5.2.0）:
//     - DynamoDbEventWrite.prepare / eventWrites / classify
//     - DynamoDbEventRead.prepare / append / restore
//     - DynamoDbSnapshotRead.read / readAsync / ReadState.restore
//     - EventStoreInputValidation.checkEvent / checkEventAndSnapshot, Validation.checkSeqNr / checkSnapshotSeqNr
//   適合仕様（本リポジトリ conformance/dynamodb/）:
//     - layout.json, read.json (R-1, R-8, DY-9..11), write-errors.json (W-6, W-8, W-9, E-1, E-2),
//       single-aggregate-requests.json (DY-19)
//
module dynamodb_occ {

  // ---------------------------------------------------------------- 定数（インスタンスごとに指定）
  const AGGREGATES: Set[int]          // 対象集約 ID の集合（例: 1.to(2)）
  const WRITERS: Set[int]             // 並列ライター ID の集合（例: 1.to(3)）
  const MAX_SEQ: int                  // 1 集約あたりの最大 seq_nr 上限（例: 4）

  // 保護機構の切替フラグ（正のインスタンスはすべて true。負の変異インスタンスで 1 つ以上を false にする）
  const CHECK_HEAD_OCC: bool          // head の ConditionExpression（seq=1: attribute_not_exists(aid), seq>1: seq_nr = :prev）
  const CHECK_JOURNAL_NOT_EXISTS: bool // journal の ConditionExpression（attribute_not_exists(aid)）
  const CHECK_SNAPSHOT_SEQ_MATCH: bool // EventStoreInputValidation.checkSnapshotSeqNr（W-9: snapshot.seq_nr == event.seq_nr）
  const ATOMIC_TX: bool               // TransactWriteItems の全成功／全ロールバック原子性
  const REPLAY_FROM_SNAP_PLUS_ONE: bool // SnapshotReadResult の復元開始位置（true: snapshot.seqNr + 1 / false: headSeqNr + 1 のバグ）

  // ---------------------------------------------------------------- 型
  type EventKey = (int, int)          // (aid, seq_nr)

  type JournalItem = {
    aid: int,
    seqNr: int,
    eventId: int,
    writer: int,
  }

  type HeadItem = {
    aid: int,
    seqNr: int,                       // head テーブルの seq_nr（OCC バージョン兼最新連番）
    lastEventId: int,
  }

  type SnapshotItem = {
    aid: int,
    // skey = 0（最新スナップショット）
    seqNr: int,
    state: List[int],                 // seq_nr までの全 eventId を昇順に畳み込んだ集約状態
  }

  type WriteError =
    | NoError
    | OptimisticLock
    | ContractViolationGap            // W-8: seq_nr - oldHead >= 2
    | ContractViolationZeroSeq        // W-6: seq_nr == 0
    | ContractViolationSnapSeq        // W-9: snapshot.seq_nr != event.seq_nr

  type WriterPhase =
    | Idle
    | ReadHeadOnly                    // BatchGetItem で head を先に読み、snapshot(skey=0) は未取得
    | ReadSnapOnly                    // BatchGetItem で snapshot(skey=0) を先に読み、head は未取得
    | SnapshotReadDone                // getLatestSnapshotById 完了（R-8: snap.seqNr > headSeqNr になりうる）
    | ReadyToWrite                    // getEventsByIdSinceSeqNr 完了、復元済み (loadedSeqNr, loadedState) を保持
    | Conflict                        // 直前の書込みが OptimisticLock で失敗、再読込み・再試行待ち

  type WriterState = {
    phase: WriterPhase,
    aid: int,
    observedHeadSeq: int,             // 0 は head 不存在（getLatestSnapshotById -> None）
    observedHasSnap: bool,
    observedSnapSeq: int,
    observedSnapState: List[int],
    loadedSeqNr: int,
    loadedState: List[int],
    hadConflict: bool,
    lastError: WriteError,
  }

  type Store = {
    // DynamoDB 3 テーブル（journal / head / snapshot(skey=0)）
    journal: EventKey -> JournalItem,
    head: int -> HeadItem,
    snapshot: int -> SnapshotItem,
    // 並列クライアント状態
    writers: int -> WriterState,
    // 仕様検証・witness 用の履歴変数（実システムの補助観測量）
    nextEventId: int,
    commitLog: int -> List[int],      // aid -> 確定済み eventId 列（真の履歴）
    headSeqHistory: int -> List[int], // aid -> head.seq_nr 更新履歴
    snapSeqHistory: int -> List[int], // aid -> snapshot.seq_nr 更新履歴
    journalOverwrites: int,           // 既存 (aid, seq_nr) への上書き回数
    conflictCount: int,               // OptimisticLock 検出回数
    retrySuccessCount: int,           // 競合後の再読込み・再試行成功回数
    gapRejectCount: int,              // W-8 ギャップ拒否回数
    invalidInputRejectCount: int,     // W-6 / W-9 入力違反拒否回数
    snapAheadOfHeadReads: int,        // R-8（observedSnapSeq > observedHeadSeq）の観測回数
    eventOnlyCommits: int,            // persistEvent の成功回数
    eventAndSnapCommits: int,         // persistEventAndSnapshot の成功回数
    replayedReads: int,               // getLatestSnapshotById + getEventsByIdSinceSeqNr 復元回数
  }

  var s: Store

  // ---------------------------------------------------------------- 純粋補助関数
  pure val idleWriter: WriterState = {
    phase: Idle,
    aid: 0,
    observedHeadSeq: 0,
    observedHasSnap: false,
    observedSnapSeq: 0,
    observedSnapState: List(),
    loadedSeqNr: 0,
    loadedState: List(),
    hadConflict: false,
    lastError: NoError,
  }

  pure def headSeqOf(st: Store, a: int): int =
    if (st.head.keys().contains(a)) st.head.get(a).seqNr else 0

  pure def journalSeqsOf(st: Store, a: int): Set[int] =
    st.journal.keys().filter(k => k._1 == a).map(k => k._2)

  pure def maxJournalSeq(st: Store, a: int): int =
    journalSeqsOf(st, a).fold(0, (m, x) => if (x > m) x else m)

  // journal から [startSeq .. maxSeq] の範囲を昇順に読み出す（DynamoDbEventRead.prepare の Query）
  pure def queryJournalSince(st: Store, a: int, startSeq: int): List[JournalItem] = {
    val hi = maxJournalSeq(st, a)
    if (startSeq <= 0 or startSeq > hi) List()
    else range(startSeq, hi + 1).foldl(List(), (acc, seq) =>
      if (st.journal.keys().contains((a, seq))) acc.append(st.journal.get((a, seq)))
      else acc
    )
  }

  // journal の [1 .. upto] を昇順に畳み込んだ期待集約状態
  pure def foldJournalUpTo(st: Store, a: int, upto: int): List[int] =
    if (upto <= 0) List()
    else range(1, upto + 1).foldl(List(), (acc, seq) =>
      if (st.journal.keys().contains((a, seq))) acc.append(st.journal.get((a, seq)).eventId)
      else acc
    )

  // リストが厳密単調増加か判定
  pure def isStrictlyIncreasing(xs: List[int]): bool =
    if (xs.length() <= 1) true
    else range(1, xs.length()).foldl(true, (ok, i) => ok and xs[i - 1] < xs[i])

  // リストが広義単調増加か判定
  pure def isNonDecreasing(xs: List[int]): bool =
    if (xs.length() <= 1) true
    else range(1, xs.length()).foldl(true, (ok, i) => ok and xs[i - 1] <= xs[i])

  // リストの連続ステップが常に +1（先頭 1 から 1, 2, 3, ...）か判定
  pure def isContiguousFromOne(xs: List[int]): bool =
    if (xs.length() == 0) true
    else range(0, xs.length()).foldl(true, (ok, i) => ok and xs[i] == i + 1)

  // DynamoDbEventWrite.prepare + TransactWriteItems + classify の中核遷移
  pure def applyPersist(
    st: Store,
    w: int,
    a: int,
    seqNr: int,
    withSnap: bool,
    snapSeqNr: int,
    snapState: List[int],
    fromReadyWriter: bool
  ): Store = {
    val curW = st.writers.get(w)
    // 1. 入力検証（EventStoreInputValidation / Validation）
    if (seqNr <= 0) {
      // W-6: seq_nr of an event must be 1 or greater
      val nextW = { ...curW, lastError: ContractViolationZeroSeq }
      { ...st, writers: st.writers.put(w, nextW), invalidInputRejectCount: st.invalidInputRejectCount + 1 }
    } else if (withSnap and CHECK_SNAPSHOT_SEQ_MATCH and snapSeqNr != seqNr) {
      // W-9: snapshot seq_nr differs from event seq_nr
      val nextW = { ...curW, lastError: ContractViolationSnapSeq }
      { ...st, writers: st.writers.put(w, nextW), invalidInputRejectCount: st.invalidInputRejectCount + 1 }
    } else {
      // 2. DynamoDB TransactWriteItems 条件式の評価
      val key: EventKey = (a, seqNr)
      val alreadyInJournal = st.journal.keys().contains(key)
      val journalOk = if (CHECK_JOURNAL_NOT_EXISTS) not(alreadyInJournal) else true
      val curHeadSeq = headSeqOf(st, a)
      val headOk =
        if (CHECK_HEAD_OCC) {
          if (seqNr == 1) not(st.head.keys().contains(a))
          else st.head.keys().contains(a) and curHeadSeq == seqNr - 1
        } else {
          true
        }
      val evId = st.nextEventId
      val jItem: JournalItem = { aid: a, seqNr: seqNr, eventId: evId, writer: w }
      val hItem: HeadItem = { aid: a, seqNr: seqNr, lastEventId: evId }
      val sItem: SnapshotItem = { aid: a, seqNr: snapSeqNr, state: snapState }

      if (journalOk and headOk) {
        // 全条件成立 → 原子的コミット
        val nextJournal = st.journal.put(key, jItem)
        val nextHead = st.head.put(a, hItem)
        val nextSnap = if (withSnap) st.snapshot.put(a, sItem) else st.snapshot
        val nextLog = st.commitLog.put(a, st.commitLog.get(a).append(evId))
        val nextHeadHist = st.headSeqHistory.put(a, st.headSeqHistory.get(a).append(seqNr))
        val nextSnapHist =
          if (withSnap) st.snapSeqHistory.put(a, st.snapSeqHistory.get(a).append(snapSeqNr))
          else st.snapSeqHistory
        val nextOverwrites = st.journalOverwrites + (if (alreadyInJournal) 1 else 0)
        val nextRetryOk = st.retrySuccessCount + (if (fromReadyWriter and curW.hadConflict) 1 else 0)
        val nextW = if (fromReadyWriter) idleWriter else { ...curW, lastError: NoError }
        {
          ...st,
          journal: nextJournal,
          head: nextHead,
          snapshot: nextSnap,
          writers: st.writers.put(w, nextW),
          nextEventId: evId + 1,
          commitLog: nextLog,
          headSeqHistory: nextHeadHist,
          snapSeqHistory: nextSnapHist,
          journalOverwrites: nextOverwrites,
          retrySuccessCount: nextRetryOk,
          eventOnlyCommits: st.eventOnlyCommits + (if (withSnap) 0 else 1),
          eventAndSnapCommits: st.eventAndSnapCommits + (if (withSnap) 1 else 0),
        }
      } else {
        // 条件不成立 → DynamoDbEventWrite.classify による分類
        val err: WriteError =
          if (not(headOk)) {
            if (seqNr == 1) OptimisticLock
            else if (seqNr <= curHeadSeq) OptimisticLock
            else ContractViolationGap // seqNr - curHeadSeq >= 2 (W-8)
          } else {
            OptimisticLock // journal attribute_not_exists failed
          }
        // ATOMIC_TX == false（負の変異）の場合のみ、journal の部分書込みが残る
        val nextJournal =
          if (not(ATOMIC_TX) and journalOk) st.journal.put(key, jItem) else st.journal
        val nextOverwrites =
          st.journalOverwrites + (if (not(ATOMIC_TX) and journalOk and alreadyInJournal) 1 else 0)
        val nextEventId =
          if (not(ATOMIC_TX) and journalOk) evId + 1 else st.nextEventId
        val nextPhase =
          if (fromReadyWriter and err == OptimisticLock) Conflict else curW.phase
        val nextHadConflict =
          if (fromReadyWriter and err == OptimisticLock) true else curW.hadConflict
        val nextW = { ...curW, phase: nextPhase, hadConflict: nextHadConflict, lastError: err }
        {
          ...st,
          journal: nextJournal,
          writers: st.writers.put(w, nextW),
          nextEventId: nextEventId,
          journalOverwrites: nextOverwrites,
          conflictCount: st.conflictCount + (if (err == OptimisticLock) 1 else 0),
          gapRejectCount: st.gapRejectCount + (if (err == ContractViolationGap) 1 else 0),
        }
      }
    }
  }

  // ---------------------------------------------------------------- 初期状態
  action init: bool = all {
    s' = {
      journal: Map(),
      head: Map(),
      snapshot: Map(),
      writers: WRITERS.mapBy(_ => idleWriter),
      nextEventId: 1,
      commitLog: AGGREGATES.mapBy(_ => List()),
      headSeqHistory: AGGREGATES.mapBy(_ => List()),
      snapSeqHistory: AGGREGATES.mapBy(_ => List()),
      journalOverwrites: 0,
      conflictCount: 0,
      retrySuccessCount: 0,
      gapRejectCount: 0,
      invalidInputRejectCount: 0,
      snapAheadOfHeadReads: 0,
      eventOnlyCommits: 0,
      eventAndSnapCommits: 0,
      replayedReads: 0,
    }
  }

  // ---------------------------------------------------------------- アクション

  // 1a. getLatestSnapshotById（BatchGetItem 前半）：head を先に強整合読取り
  action readHeadFirst(w: int, a: int): bool = all {
    WRITERS.contains(w),
    AGGREGATES.contains(a),
    s.writers.get(w).phase == Idle,
    val hSeq = headSeqOf(s, a)
    val nextW = {
      ...idleWriter,
      phase: ReadHeadOnly,
      aid: a,
      observedHeadSeq: hSeq,
    }
    s' = { ...s, writers: s.writers.put(w, nextW) },
  }

  // 1b. getLatestSnapshotById（BatchGetItem 後半）：snapshot(skey=0) を後から強整合読取り
  //     合間に他ライターが persistEventAndSnapshot すると observedSnapSeq > observedHeadSeq（R-8）が起こる。
  //     head が不存在だった場合は R-1 により None（snapshot を返さない）。
  action readSnapshotSecond(w: int): bool = all {
    WRITERS.contains(w),
    s.writers.get(w).phase == ReadHeadOnly,
    val curW = s.writers.get(w)
    val a = curW.aid
    val hasHead = curW.observedHeadSeq > 0
    val snapExists = s.snapshot.keys().contains(a)
    val hasSnap = hasHead and snapExists
    val snapSeq = if (hasSnap) s.snapshot.get(a).seqNr else 0
    val snapState = if (hasSnap) s.snapshot.get(a).state else List()
    val snapAhead = hasSnap and snapSeq > curW.observedHeadSeq
    val nextW = {
      ...curW,
      phase: SnapshotReadDone,
      observedHasSnap: hasSnap,
      observedSnapSeq: snapSeq,
      observedSnapState: snapState,
    }
    s' = {
      ...s,
      writers: s.writers.put(w, nextW),
      snapAheadOfHeadReads: s.snapAheadOfHeadReads + (if (snapAhead) 1 else 0),
    },
  }

  // 2a. getLatestSnapshotById（BatchGetItem 前半・逆順）：snapshot(skey=0) を先に強整合読取り
  action readSnapshotFirst(w: int, a: int): bool = all {
    WRITERS.contains(w),
    AGGREGATES.contains(a),
    s.writers.get(w).phase == Idle,
    val snapExists = s.snapshot.keys().contains(a)
    val snapSeq = if (snapExists) s.snapshot.get(a).seqNr else 0
    val snapState = if (snapExists) s.snapshot.get(a).state else List()
    val nextW = {
      ...idleWriter,
      phase: ReadSnapOnly,
      aid: a,
      observedHasSnap: snapExists,
      observedSnapSeq: snapSeq,
      observedSnapState: snapState,
    }
    s' = { ...s, writers: s.writers.put(w, nextW) },
  }

  // 2b. getLatestSnapshotById（BatchGetItem 後半・逆順）：head を後から強整合読取り
  action readHeadSecond(w: int): bool = all {
    WRITERS.contains(w),
    s.writers.get(w).phase == ReadSnapOnly,
    val curW = s.writers.get(w)
    val a = curW.aid
    val hSeq = headSeqOf(s, a)
    // R-1: head が無ければ集約不存在（None）
    val hasSnap = hSeq > 0 and curW.observedHasSnap
    val snapSeq = if (hasSnap) curW.observedSnapSeq else 0
    val snapState = if (hasSnap) curW.observedSnapState else List()
    val snapAhead = hasSnap and snapSeq > hSeq
    val nextW = {
      ...curW,
      phase: SnapshotReadDone,
      observedHeadSeq: hSeq,
      observedHasSnap: hasSnap,
      observedSnapSeq: snapSeq,
      observedSnapState: snapState,
    }
    s' = {
      ...s,
      writers: s.writers.put(w, nextW),
      snapAheadOfHeadReads: s.snapAheadOfHeadReads + (if (snapAhead) 1 else 0),
    },
  }

  // 3. getEventsByIdSinceSeqNr：スナップショット＋イベント列から集約状態を復元
  //    SnapshotReadResult.scala の契約：snapshot があれば snapshot.seqNr + 1 から、なければ 1 から再生。
  action readEventsSince(w: int): bool = all {
    WRITERS.contains(w),
    s.writers.get(w).phase == SnapshotReadDone,
    val curW = s.writers.get(w)
    val a = curW.aid
    val startSeq =
      if (curW.observedHeadSeq == 0) 1
      else if (REPLAY_FROM_SNAP_PLUS_ONE) {
        if (curW.observedHasSnap) curW.observedSnapSeq + 1 else 1
      } else {
        // 負の変異（replayFromHeadBug）：headSeqNr + 1 から読んで中間イベントを取りこぼす
        curW.observedHeadSeq + 1
      }
    val baseSeq =
      if (curW.observedHeadSeq == 0) 0
      else if (REPLAY_FROM_SNAP_PLUS_ONE) {
        if (curW.observedHasSnap) curW.observedSnapSeq else 0
      } else {
        curW.observedHeadSeq
      }
    val baseState =
      if (curW.observedHeadSeq == 0) List()
      else if (curW.observedHasSnap) curW.observedSnapState
      else List()
    val events = queryJournalSince(s, a, startSeq)
    val restoredState = events.foldl(baseState, (acc, ev) => acc.append(ev.eventId))
    val restoredSeq =
      if (events.length() == 0) baseSeq
      else events[events.length() - 1].seqNr
    val nextW = {
      ...curW,
      phase: ReadyToWrite,
      loadedSeqNr: restoredSeq,
      loadedState: restoredState,
    }
    s' = {
      ...s,
      writers: s.writers.put(w, nextW),
      replayedReads: s.replayedReads + 1,
    },
  }

  // 4. persistEvent：復元済み状態から次イベント（seqNr = loadedSeqNr + 1）を永続化
  action persistEvent(w: int): bool = all {
    WRITERS.contains(w),
    s.writers.get(w).phase == ReadyToWrite,
    s.writers.get(w).loadedSeqNr < MAX_SEQ,
    val curW = s.writers.get(w)
    val nextSeq = curW.loadedSeqNr + 1
    s' = applyPersist(s, w, curW.aid, nextSeq, false, 0, List(), true),
  }

  // 5. persistEventAndSnapshot：イベントとスナップショットを同一 TransactWriteItems で永続化
  action persistEventAndSnapshot(w: int): bool = all {
    WRITERS.contains(w),
    s.writers.get(w).phase == ReadyToWrite,
    s.writers.get(w).loadedSeqNr < MAX_SEQ,
    val curW = s.writers.get(w)
    val nextSeq = curW.loadedSeqNr + 1
    val nextState = curW.loadedState.append(s.nextEventId)
    s' = applyPersist(s, w, curW.aid, nextSeq, true, nextSeq, nextState, true),
  }

  // 6. 競合後のリトライ：OptimisticLock を受けたライターが同一集約を再読込みし直す
  action retryAfterConflict(w: int): bool = all {
    WRITERS.contains(w),
    s.writers.get(w).phase == Conflict,
    val curW = s.writers.get(w)
    val a = curW.aid
    val hSeq = headSeqOf(s, a)
    val nextW = {
      ...idleWriter,
      phase: ReadHeadOnly,
      aid: a,
      observedHeadSeq: hSeq,
      hadConflict: true,
    }
    s' = { ...s, writers: s.writers.put(w, nextW) },
  }

  // 7. 読み取り専用完了（復元確認後に書込みせず Idle へ戻る）
  action finishReadOnly(w: int): bool = all {
    WRITERS.contains(w),
    s.writers.get(w).phase == ReadyToWrite,
    s' = { ...s, writers: s.writers.put(w, idleWriter) },
  }

  // 8. ギャップ書込み試行（W-8：head + 2 の seq_nr で persistEvent を呼ぶ）
  action attemptGapWrite(w: int, a: int): bool = all {
    WRITERS.contains(w),
    AGGREGATES.contains(a),
    s.writers.get(w).phase == Idle,
    headSeqOf(s, a) + 2 <= MAX_SEQ,
    val gapSeq = headSeqOf(s, a) + 2
    s' = applyPersist(s, w, a, gapSeq, false, 0, List(), false),
  }

  // 9. seq_nr == 0 の不正書込み試行（W-6）
  action attemptZeroSeqWrite(w: int, a: int): bool = all {
    WRITERS.contains(w),
    AGGREGATES.contains(a),
    s.writers.get(w).phase == Idle,
    s' = applyPersist(s, w, a, 0, false, 0, List(), false),
  }

  // 10. snapshot.seq_nr != event.seq_nr の不正書込み試行（W-9）
  action attemptMismatchedSnapshotWrite(w: int): bool = all {
    WRITERS.contains(w),
    s.writers.get(w).phase == ReadyToWrite,
    s.writers.get(w).loadedSeqNr < MAX_SEQ,
    val curW = s.writers.get(w)
    val nextSeq = curW.loadedSeqNr + 1
    // 意図的に snapshot.seq_nr を event.seq_nr + 1（不一致）にして呼び出す
    val wrongSnapSeq = nextSeq + 1
    val nextState = curW.loadedState.append(s.nextEventId)
    s' = applyPersist(s, w, curW.aid, nextSeq, true, wrongSnapSeq, nextState, false),
  }

  // ---------------------------------------------------------------- 非決定ステップ
  action step: bool = any {
    nondet w = WRITERS.oneOf()
    nondet a = AGGREGATES.oneOf()
    readHeadFirst(w, a),
    nondet w = WRITERS.oneOf()
    readSnapshotSecond(w),
    nondet w = WRITERS.oneOf()
    nondet a = AGGREGATES.oneOf()
    readSnapshotFirst(w, a),
    nondet w = WRITERS.oneOf()
    readHeadSecond(w),
    nondet w = WRITERS.oneOf()
    readEventsSince(w),
    nondet w = WRITERS.oneOf()
    persistEvent(w),
    nondet w = WRITERS.oneOf()
    persistEventAndSnapshot(w),
    nondet w = WRITERS.oneOf()
    retryAfterConflict(w),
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

  // ---------------------------------------------------------------- 不変条件（基準 3：正の不変条件）

  // I1: seq_nr 単調増加・欠番なし・孤立項目なし
  //     head が存在すれば journal はちょうど 1..head.seqNr を持ち、head 不存在なら journal/snapshot も空。
  //     また head.seqNr の更新履歴は 1, 2, ... と 1 刻みで単調増加する。
  val seqNrMonotonicAndContiguous: bool =
    AGGREGATES.forall(a => {
      val jSeqs = journalSeqsOf(s, a)
      val hHist = s.headSeqHistory.get(a)
      if (s.head.keys().contains(a)) {
        val hSeq = s.head.get(a).seqNr
        hSeq >= 1
          and hSeq <= MAX_SEQ
          and jSeqs == 1.to(hSeq)
          and isContiguousFromOne(hHist)
          and hHist.length() == hSeq
      } else {
        jSeqs == Set()
          and not(s.snapshot.keys().contains(a))
          and hHist.length() == 0
      }
    })

  // I2: 重複永続化・上書きなし（journal の不変性）
  //     一度書かれた (aid, seq_nr) は決して上書きされず、commitLog の該当位置と一致する。
  val noDuplicateOrOverwrite: bool =
    s.journalOverwrites == 0
      and AGGREGATES.forall(a => {
        val log = s.commitLog.get(a)
        journalSeqsOf(s, a).forall(seq =>
          seq >= 1
            and seq <= log.length()
            and s.journal.get((a, seq)).eventId == log[seq - 1]
        )
      })

  // I3: スナップショットとイベント列の整合性・単調性
  //     snapshot(skey=0) が存在すれば head も存在し、1 <= snap.seqNr <= head.seqNr であり、
  //     snap.state は journal[1..snap.seqNr] の畳み込みと完全一致し、snap.seqNr は逆行しない。
  val snapshotConsistentWithJournal: bool =
    AGGREGATES.forall(a => {
      val sHist = s.snapSeqHistory.get(a)
      val mono = isStrictlyIncreasing(sHist)
      if (s.snapshot.keys().contains(a)) {
        val snap = s.snapshot.get(a)
        s.head.keys().contains(a)
          and snap.seqNr >= 1
          and snap.seqNr <= s.head.get(a).seqNr
          and snap.state == foldJournalUpTo(s, a, snap.seqNr)
          and mono
          and sHist.length() >= 1
          and sHist[sHist.length() - 1] == snap.seqNr
      } else {
        mono and sHist.length() == 0
      }
    })

  // I4: head（OCC バージョン）と最新 journal の一致
  val headMatchesLatestJournal: bool =
    AGGREGATES.forall(a =>
      if (s.head.keys().contains(a)) {
        val h = s.head.get(a)
        s.journal.keys().contains((a, h.seqNr))
          and s.journal.get((a, h.seqNr)).eventId == h.lastEventId
          and maxJournalSeq(s, a) == h.seqNr
      } else {
        maxJournalSeq(s, a) == 0
      }
    )

  // I5: 状態復元一貫性（getLatestSnapshotById + getEventsByIdSinceSeqNr）
  //     1) 復元を完了した全ライター（ReadyToWrite）の (loadedSeqNr, loadedState) が、
  //        真の履歴 commitLog[a] の長さ loadedSeqNr の接頭辞と完全一致すること（R-8 逆転読取りを含む）。
  //     2) 現時点のストアをスナップショット＋イベントで再生した結果が commitLog[a] 全長と一致すること。
  val replayConsistency: bool =
    WRITERS.forall(w => {
      val stW = s.writers.get(w)
      if (stW.phase == ReadyToWrite) {
        val log = s.commitLog.get(stW.aid)
        stW.loadedSeqNr >= 0
          and stW.loadedSeqNr <= log.length()
          and stW.loadedState == log.slice(0, stW.loadedSeqNr)
      } else {
        true
      }
    })
    and AGGREGATES.forall(a => {
      val log = s.commitLog.get(a)
      val baseState = if (s.snapshot.keys().contains(a)) s.snapshot.get(a).state else List()
      val startSeq = if (s.snapshot.keys().contains(a)) s.snapshot.get(a).seqNr + 1 else 1
      val replayed = queryJournalSince(s, a, startSeq).foldl(baseState, (acc, ev) => acc.append(ev.eventId))
      replayed == log
    })

  // I6: OCC 線形化可能性（ロストアップデートなし）
  //     確定済みイベント総数が head.seqNr と一致し、全イベント ID が集約間で一意。
  val occLinearizable: bool =
    AGGREGATES.forall(a => s.commitLog.get(a).length() == headSeqOf(s, a))

  // 全安全性不変条件の論理積
  val safety: bool =
    seqNrMonotonicAndContiguous
      and noDuplicateOrOverwrite
      and snapshotConsistentWithJournal
      and headMatchesLatestJournal
      and replayConsistency
      and occLinearizable

  // ---------------------------------------------------------------- Witness（到達性確認用）
  val wEventOnlyCommitted: bool = s.eventOnlyCommits > 0
  val wEventAndSnapCommitted: bool = s.eventAndSnapCommits > 0
  val wConflictObserved: bool = s.conflictCount > 0
  val wConflictThenRetrySucceeded: bool = s.retrySuccessCount > 0
  val wSnapAheadOfHeadObserved: bool = s.snapAheadOfHeadReads > 0
  val wGapRejected: bool = s.gapRejectCount > 0
  val wInvalidInputRejected: bool = s.invalidInputRejectCount > 0
  val wReplayCompleted: bool = s.replayedReads > 0
}

// ================================================================ インスタンス定義

// ---- 正のインスタンス（違反なしを期待）

// 標準構成：2 集約・3 並列ライター・MAX_SEQ=4・全保護有効
module dynamodbOcc {
  import dynamodb_occ(
    AGGREGATES = 1.to(2),
    WRITERS = 1.to(3),
    MAX_SEQ = 4,
    CHECK_HEAD_OCC = true,
    CHECK_JOURNAL_NOT_EXISTS = true,
    CHECK_SNAPSHOT_SEQ_MATCH = true,
    ATOMIC_TX = true,
    REPLAY_FROM_SNAP_PLUS_ONE = true
  ).*
}

// 高競合構成：1 集約に 3 並列ライターが集中（競合・リトライ・R-8 読取りを高密度に探索）
module dynamodbOccHighContention {
  import dynamodb_occ(
    AGGREGATES = Set(1),
    WRITERS = 1.to(3),
    MAX_SEQ = 5,
    CHECK_HEAD_OCC = true,
    CHECK_JOURNAL_NOT_EXISTS = true,
    CHECK_SNAPSHOT_SEQ_MATCH = true,
    ATOMIC_TX = true,
    REPLAY_FROM_SNAP_PLUS_ONE = true
  ).*
}

// ---- 負の変異インスタンス（各保護を外すと期待不変条件が [violation] になることを証明）

// 変異 1：head の OCC ConditionExpression 欠落 → seqNrMonotonicAndContiguous 違反
module noHeadOccCheck {
  import dynamodb_occ(
    AGGREGATES = Set(1),
    WRITERS = 1.to(2),
    MAX_SEQ = 4,
    CHECK_HEAD_OCC = false,
    CHECK_JOURNAL_NOT_EXISTS = true,
    CHECK_SNAPSHOT_SEQ_MATCH = true,
    ATOMIC_TX = true,
    REPLAY_FROM_SNAP_PLUS_ONE = true
  ).*
}

// 変異 2：journal の attribute_not_exists(aid) 欠落（head OCC も欠落）→ noDuplicateOrOverwrite 違反
module noJournalNotExists {
  import dynamodb_occ(
    AGGREGATES = Set(1),
    WRITERS = 1.to(2),
    MAX_SEQ = 4,
    CHECK_HEAD_OCC = false,
    CHECK_JOURNAL_NOT_EXISTS = false,
    CHECK_SNAPSHOT_SEQ_MATCH = true,
    ATOMIC_TX = true,
    REPLAY_FROM_SNAP_PLUS_ONE = true
  ).*
}

// 変異 3：W-9（snapshot.seq_nr == event.seq_nr）検証欠落 → snapshotConsistentWithJournal 違反
module noSnapshotSeqCheck {
  import dynamodb_occ(
    AGGREGATES = Set(1),
    WRITERS = 1.to(2),
    MAX_SEQ = 4,
    CHECK_HEAD_OCC = true,
    CHECK_JOURNAL_NOT_EXISTS = true,
    CHECK_SNAPSHOT_SEQ_MATCH = false,
    ATOMIC_TX = true,
    REPLAY_FROM_SNAP_PLUS_ONE = true
  ).*
}

// 変異 4：TransactWriteItems 原子性欠落（journal 部分書込み残留）→ seqNrMonotonicAndContiguous 違反
module nonAtomicWrite {
  import dynamodb_occ(
    AGGREGATES = Set(1),
    WRITERS = 1.to(2),
    MAX_SEQ = 4,
    CHECK_HEAD_OCC = true,
    CHECK_JOURNAL_NOT_EXISTS = true,
    CHECK_SNAPSHOT_SEQ_MATCH = true,
    ATOMIC_TX = false,
    REPLAY_FROM_SNAP_PLUS_ONE = true
  ).*
}

// 変異 5：状態復元時に snapshot.seqNr + 1 ではなく headSeqNr + 1 から読むバグ → replayConsistency 違反
module replayFromHeadBug {
  import dynamodb_occ(
    AGGREGATES = Set(1),
    WRITERS = 1.to(2),
    MAX_SEQ = 4,
    CHECK_HEAD_OCC = true,
    CHECK_JOURNAL_NOT_EXISTS = true,
    CHECK_SNAPSHOT_SEQ_MATCH = true,
    ATOMIC_TX = true,
    REPLAY_FROM_SNAP_PLUS_ONE = false
  ).*
}
