package com.github.j5ik2o.event.store.adapter.scala.quintmbt

import com.github.j5ik2o.event.store.adapter.java.core.{
  AggregateId,
  ContractViolationException,
  EventEnvelope,
  OptimisticLockException,
  SnapshotEnvelope,
}
import com.github.j5ik2o.event.store.adapter.scala.{EventStore, SnapshotReadResult}

import java.time.Instant
import scala.util.{Failure, Success, Try}

final case class ReplayStats(
  traces: Int = 0,
  steps: Int = 0,
  commits: Int = 0,
  conflicts: Int = 0,
  retries: Int = 0,
  retrySuccessTraces: Int = 0,
  w6Rejects: Int = 0,
  w8Rejects: Int = 0,
  w9Rejects: Int = 0,
) {
  def +(other: ReplayStats): ReplayStats =
    ReplayStats(
      traces = traces + other.traces,
      steps = steps + other.steps,
      commits = commits + other.commits,
      conflicts = conflicts + other.conflicts,
      retries = retries + other.retries,
      retrySuccessTraces = retrySuccessTraces + other.retrySuccessTraces,
      w6Rejects = w6Rejects + other.w6Rejects,
      w8Rejects = w8Rejects + other.w8Rejects,
      w9Rejects = w9Rejects + other.w9Rejects,
    )
}

object OccReplayDriver {
  private final case class ReplayContext(
    writerObsSnap: Map[Int, Option[SnapshotReadResult[String]]],
    stats: ReplayStats,
  )

  private def aggId(aid: Int): AggregateId = AggregateId.of("Order", s"agg-$aid")

  private def ev(aid: Int, seqNr: Long): EventEnvelope[String] =
    EventEnvelope
      .builder[String]()
      .aggregateId(aggId(aid))
      .seqNr(seqNr)
      .occurredAt(Instant.EPOCH.plusSeconds(seqNr))
      .manifest("test-event")
      .payload(s"ev-$aid-$seqNr")
      .build()

  private def snap(aid: Int, seqNr: Long): SnapshotEnvelope[String] =
    SnapshotEnvelope
      .builder[String]()
      .seqNr(seqNr)
      .manifest("test-snap")
      .aggregate(s"snap-$aid-$seqNr")
      .build()

  def replayTrace(
    trace: ItfTrace,
    store: EventStore[String, String],
    reproHint: String = "",
  ): ReplayStats = {
    val suffix = if (reproHint.isEmpty) "" else s" | repro: $reproHint"
    verifyStoreState(store, trace.states.head, s"${trace.fileName}[state=0, init]$suffix")

    val initial = ReplayContext(writerObsSnap = Map.empty, stats = ReplayStats(traces = 1))
    val finished = (1 until trace.states.size).foldLeft(initial) { (acc, idx) =>
      val pre = trace.states(idx - 1)
      val post = trace.states(idx)
      val act = post.actionTaken
      val w = post.pickW.getOrElse(
        throw new AssertionError(s"${trace.fileName}[step=$idx, act=$act]: missing nondetPicks.w$suffix"),
      )
      val preW = pre.writers.getOrElse(
        w,
        throw new AssertionError(s"${trace.fileName}[step=$idx, act=$act]: unknown writer $w in pre-state$suffix"),
      )
      val postW = post.writers.getOrElse(
        w,
        throw new AssertionError(s"${trace.fileName}[step=$idx, act=$act]: unknown writer $w in post-state$suffix"),
      )
      val ctx = s"${trace.fileName}[step=$idx, act=$act, w=$w]$suffix"

      val nextCtx = applyAction(act, w, pre, post, preW, postW, store, acc, ctx)
      verifyStoreState(store, post, ctx)
      nextCtx
    }

    val retrySucc = if (trace.states.last.hasRetrySuccess) 1 else 0
    finished.stats.copy(retrySuccessTraces = retrySucc)
  }

  private def requirePreAid(preW: WriterState, ctx: String): Int = {
    if (preW.aid <= 0) {
      throw new AssertionError(s"$ctx: expected positive pre.writers(w).aid for a=None action, got ${preW.aid}")
    }
    preW.aid
  }

  private def applyAction(
    act: String,
    w: Int,
    pre: ItfState,
    post: ItfState,
    preW: WriterState,
    postW: WriterState,
    store: EventStore[String, String],
    acc: ReplayContext,
    ctx: String,
  ): ReplayContext = {
    val baseStats = acc.stats.copy(steps = acc.stats.steps + 1)
    act match {
      case "readLatestSnapshot" =>
        val a = post.pickA.getOrElse(throw new AssertionError(s"$ctx: missing nondetPicks.a"))
        val resOpt = store.getLatestSnapshotById(aggId(a)).get
        assertSnapshotObservation(resOpt, postW, ctx)
        ReplayContext(acc.writerObsSnap.updated(w, resOpt), baseStats)

      case "retryReadLatestSnapshot" =>
        val a = requirePreAid(preW, ctx)
        val resOpt = store.getLatestSnapshotById(aggId(a)).get
        assertSnapshotObservation(resOpt, postW, ctx)
        ReplayContext(acc.writerObsSnap.updated(w, resOpt), baseStats.copy(retries = baseStats.retries + 1))

      case "readEventsSince" =>
        val a = requirePreAid(preW, ctx)
        val obs = acc.writerObsSnap.getOrElse(w, None)
        val startSeq = obs.flatMap(_.snapshot).map(_.seqNr() + 1L).getOrElse(1L)
        val events = store.getEventsByIdSinceSeqNr(aggId(a), startSeq).get
        val baseSeq = obs.flatMap(_.snapshot).map(_.seqNr()).getOrElse(0L)
        val restoredSeq = events.lastOption.map(_.seqNr()).getOrElse(baseSeq)
        val restoredSet = (1L to baseSeq).toSet ++ events.map(_.seqNr()).toSet
        if (restoredSeq != postW.loadedSeqNr || restoredSet != postW.loadedBits.toSeqSet) {
          throw new AssertionError(
            s"$ctx: readEventsSince mismatch: restoredSeq=$restoredSeq modelSeq=${postW.loadedSeqNr}, " +
              s"restoredSet=$restoredSet modelBits=${postW.loadedBits.toSeqSet}",
          )
        }
        ReplayContext(acc.writerObsSnap, baseStats)

      case "persistEvent" =>
        val a = requirePreAid(preW, ctx)
        val nextSeq = preW.loadedSeqNr + 1L
        val res = store.persistEvent(ev(a, nextSeq))
        assertWriteOutcome(postW.lastError, res, ctx)
        val nextStats = postW.lastError match {
          case WriteError.NoError => baseStats.copy(commits = baseStats.commits + 1)
          case WriteError.OptimisticLock => baseStats.copy(conflicts = baseStats.conflicts + 1)
          case _ => baseStats
        }
        ReplayContext(acc.writerObsSnap, nextStats)

      case "persistEventAndSnapshot" =>
        val a = requirePreAid(preW, ctx)
        val nextSeq = preW.loadedSeqNr + 1L
        val res = store.persistEventAndSnapshot(ev(a, nextSeq), snap(a, nextSeq))
        assertWriteOutcome(postW.lastError, res, ctx)
        val nextStats = postW.lastError match {
          case WriteError.NoError => baseStats.copy(commits = baseStats.commits + 1)
          case WriteError.OptimisticLock => baseStats.copy(conflicts = baseStats.conflicts + 1)
          case _ => baseStats
        }
        ReplayContext(acc.writerObsSnap, nextStats)

      case "finishReadOnly" =>
        val _ = requirePreAid(preW, ctx)
        ReplayContext(acc.writerObsSnap - w, baseStats)

      case "attemptGapWrite" =>
        val a = post.pickA.getOrElse(throw new AssertionError(s"$ctx: missing nondetPicks.a"))
        val gapSeq = pre.headSeq(a) + 2L
        val res = store.persistEvent(ev(a, gapSeq))
        assertWriteOutcome(postW.lastError, res, ctx)
        val nextStats =
          if (postW.lastError == WriteError.ContractViolationGap) baseStats.copy(w8Rejects = baseStats.w8Rejects + 1)
          else baseStats
        ReplayContext(acc.writerObsSnap, nextStats)

      case "attemptZeroSeqWrite" =>
        val a = post.pickA.getOrElse(throw new AssertionError(s"$ctx: missing nondetPicks.a"))
        val res = Try(ev(a, 0L)).flatMap(store.persistEvent)
        assertWriteOutcome(postW.lastError, res, ctx)
        ReplayContext(acc.writerObsSnap, baseStats.copy(w6Rejects = baseStats.w6Rejects + 1))

      case "attemptMismatchedSnapshotWrite" =>
        val a = requirePreAid(preW, ctx)
        val nextSeq = preW.loadedSeqNr + 1L
        val res = Try((ev(a, nextSeq), snap(a, nextSeq + 1L))).flatMap { case (e, s) =>
          store.persistEventAndSnapshot(e, s)
        }
        assertWriteOutcome(postW.lastError, res, ctx)
        ReplayContext(acc.writerObsSnap, baseStats.copy(w9Rejects = baseStats.w9Rejects + 1))

      case other =>
        throw new AssertionError(s"$ctx: unknown action '$other'")
    }
  }

  private def assertSnapshotObservation(
    resOpt: Option[SnapshotReadResult[String]],
    postW: WriterState,
    ctx: String,
  ): Unit = {
    val obsHead = resOpt.map(_.headSeqNr).getOrElse(0L)
    val obsSnap = resOpt.flatMap(_.snapshot).map(_.seqNr()).getOrElse(0L)
    if (obsHead != postW.observedHeadSeq || obsSnap != postW.observedSnapSeq) {
      throw new AssertionError(
        s"$ctx: snapshot read mismatch: actual=($obsHead,$obsSnap) model=(${postW.observedHeadSeq},${postW.observedSnapSeq})",
      )
    }
  }

  private def assertWriteOutcome(expected: WriteError, actual: Try[Unit], ctx: String): Unit =
    (expected, actual) match {
      case (WriteError.NoError, Success(_)) => ()
      case (WriteError.OptimisticLock, Failure(_: OptimisticLockException)) => ()
      case (WriteError.ContractViolationGap, Failure(e: ContractViolationException)) if e.rule() == "W-8" => ()
      case (WriteError.ContractViolationZeroSeq, Failure(e: ContractViolationException)) if e.rule() == "W-6" => ()
      case (WriteError.ContractViolationSnapSeq, Failure(e: ContractViolationException)) if e.rule() == "W-9" => ()
      case (exp, act) =>
        throw new AssertionError(s"Write outcome mismatch at $ctx: expected=$exp actual=$act")
    }

  private def verifyStoreState(store: EventStore[String, String], post: ItfState, ctx: String): Unit =
    post.headSeq.foreach { case (aid, expHead) =>
      val expSnap = post.snapSeq(aid)
      val snapOpt = store.getLatestSnapshotById(aggId(aid)).get
      if (expHead == 0L) {
        if (snapOpt.nonEmpty) {
          throw new AssertionError(s"$ctx: aid=$aid expected no head, got $snapOpt")
        }
      } else {
        val res = snapOpt.getOrElse(throw new AssertionError(s"$ctx: aid=$aid expected head=$expHead, got None"))
        if (res.headSeqNr != expHead) {
          throw new AssertionError(s"$ctx: aid=$aid expected headSeqNr=$expHead, got ${res.headSeqNr}")
        }
        val actualSnapSeq = res.snapshot.map(_.seqNr()).getOrElse(0L)
        if (actualSnapSeq != expSnap) {
          throw new AssertionError(s"$ctx: aid=$aid expected snapSeq=$expSnap, got $actualSnapSeq")
        }
        val events = store.getEventsByIdSinceSeqNr(aggId(aid), 1L).get
        val actualSeqs = events.map(_.seqNr()).toVector
        val expectedSeqs = (1L to expHead).toVector
        if (actualSeqs != expectedSeqs) {
          throw new AssertionError(s"$ctx: aid=$aid expected journal=$expectedSeqs, got $actualSeqs")
        }
      }
    }
}
