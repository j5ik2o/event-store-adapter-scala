package com.github.j5ik2o.event.store.adapter.scala.quintmbt

final case class SeqBits(s1: Boolean, s2: Boolean, s3: Boolean, s4: Boolean, s5: Boolean) {
  def toSeqSet: Set[Long] =
    Seq((1L, s1), (2L, s2), (3L, s3), (4L, s4), (5L, s5)).collect { case (k, true) => k }.toSet
}

sealed trait WriteError

object WriteError {
  case object NoError extends WriteError
  case object OptimisticLock extends WriteError
  case object ContractViolationGap extends WriteError
  case object ContractViolationZeroSeq extends WriteError
  case object ContractViolationSnapSeq extends WriteError
}

sealed trait WriterPhase

object WriterPhase {
  case object Idle extends WriterPhase
  case object SnapshotReadDone extends WriterPhase
  case object ReadyToWrite extends WriterPhase
  case object Conflict extends WriterPhase
}

final case class WriterState(
  phase: WriterPhase,
  aid: Int,
  observedHeadSeq: Long,
  observedHasSnap: Boolean,
  observedSnapSeq: Long,
  loadedSeqNr: Long,
  loadedBits: SeqBits,
  hadConflict: Boolean,
  lastError: WriteError,
)

final case class ItfState(
  actionTaken: String,
  pickW: Option[Int],
  pickA: Option[Int],
  headSeq: Map[Int, Long],
  snapSeq: Map[Int, Long],
  writers: Map[Int, WriterState],
  hasConflict: Boolean,
  hasRetrySuccess: Boolean,
)

final case class ItfTrace(
  fileName: String,
  vars: Vector[String],
  states: Vector[ItfState],
)
