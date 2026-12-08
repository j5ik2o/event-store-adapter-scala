package com.github.j5ik2o.event.store.adapter.scala.quintmbt

import com.github.j5ik2o.event.store.adapter.java.core.{
  AggregateId,
  ContractViolationException,
  EventEnvelope,
  EventStoreConfig,
  JsonPayloadSerializer,
  OptimisticLockException,
  RetentionPolicy,
  SnapshotEnvelope,
}
import com.github.j5ik2o.event.store.adapter.java.memory.MemoryStorage
import com.github.j5ik2o.event.store.adapter.java.sqlite.{SqliteStorage, SqliteStorageConfig}
import com.github.j5ik2o.event.store.adapter.scala.{EventStore, EventStoreAsync, SnapshotReadResult, SqliteEventStores}
import org.scalatest.freespec.AnyFreeSpec

import java.nio.file.{Files, Path, Paths}
import java.time.Duration
import java.util.OptionalLong
import scala.concurrent.{Await, ExecutionContext, Future}
import scala.concurrent.duration._
import scala.util.{Failure, Try}

final class QuintMbtSpec extends AnyFreeSpec {
  private implicit val ec: ExecutionContext = ExecutionContext.global

  private val specPath: Path = Paths.get(".github", "quint", "dynamodb_occ_mbt.qnt")
  private val stdConfig: QuintRunConfig = QuintRunConfig(specPath = specPath, mainModule = "dynamodbOccMbt")
  private val hcConfig: QuintRunConfig =
    QuintRunConfig(specPath = specPath, mainModule = "dynamodbOccMbtHighContention")

  private lazy val stdTraces: Vector[ItfTrace] = QuintRunner.generateTraces(stdConfig)
  private lazy val hcTraces: Vector[ItfTrace] = QuintRunner.generateTraces(hcConfig)

  private val storeConfig: EventStoreConfig[String, String] =
    EventStoreConfig
      .builder[String, String]()
      .payloadSerializer(JsonPayloadSerializer.of(classOf[String]))
      .snapshotSerializer(JsonPayloadSerializer.of(classOf[String]))
      .build()

  private val sqliteSettings: SqliteStorageConfig =
    SqliteStorageConfig.builder().retentionPolicy(RetentionPolicy.none()).lockWait(Duration.ofSeconds(10)).build()

  private def awaitAdapter(asyncStore: EventStoreAsync[String, String]): EventStore[String, String] =
    new EventStore[String, String] {
      private def awaitTry[T](future: Future[T]): Try[T] = Await.ready(future, 30.seconds).value.get
      override def persistEvent(event: EventEnvelope[String]): Try[Unit] = awaitTry(asyncStore.persistEvent(event))
      override def persistEventAndSnapshot(event: EventEnvelope[String], snapshot: SnapshotEnvelope[String]): Try[Unit] =
        awaitTry(asyncStore.persistEventAndSnapshot(event, snapshot))
      override def getLatestSnapshotById(id: AggregateId): Try[Option[SnapshotReadResult[String]]] =
        awaitTry(asyncStore.getLatestSnapshotById(id))
      override def getEventsByIdSinceSeqNr(id: AggregateId, start: Long): Try[Seq[EventEnvelope[String]]] =
        awaitTry(asyncStore.getEventsByIdSinceSeqNr(id, start))
    }

  private def withMemorySync[T](f: EventStore[String, String] => T): T =
    f(EventStore.ofMemory(MemoryStorage.create(), storeConfig).get)

  private def withMemoryAsync[T](f: EventStore[String, String] => T): T = {
    val asyncStore = Await.result(EventStoreAsync.ofMemory(MemoryStorage.create(), storeConfig), 30.seconds)
    f(awaitAdapter(asyncStore))
  }

  private def withSqlite[T](f: SqliteStorage => T): T = {
    val dir = Files.createTempDirectory("scala-quint-mbt-sqlite-")
    try {
      val db = dir.resolve("store.db")
      SqliteStorage.initialize(db, sqliteSettings)
      val storage = SqliteStorage.open(db, sqliteSettings)
      try {
        f(storage)
      } finally {
        storage.close()
      }
    } finally {
      QuintRunner.deleteDirectoryRecursively(dir)
    }
  }

  private def withSqliteSync[T](f: EventStore[String, String] => T): T =
    withSqlite(storage => f(SqliteEventStores.of(storage, storeConfig).get))

  private def withSqliteAsync[T](f: EventStore[String, String] => T): T =
    withSqlite { storage =>
      val asyncStore = Await.result(SqliteEventStores.ofAsync(storage, storeConfig), 30.seconds)
      f(awaitAdapter(asyncStore))
    }

  private def replaySuite(
    label: String,
    config: QuintRunConfig,
    traces: Vector[ItfTrace],
    withStore: (EventStore[String, String] => ReplayStats) => ReplayStats,
  ): ReplayStats = {
    val t0 = System.nanoTime()
    val total = traces.foldLeft(ReplayStats()) { (acc, trace) =>
      acc + withStore(store => OccReplayDriver.replayTrace(trace, store, config.reproductionHint))
    }
    val elapsedMs = (System.nanoTime() - t0) / 1000000L
    info(
      s"$label: traces=${total.traces} steps=${total.steps} commits=${total.commits} " +
        s"conflicts=${total.conflicts} retries=${total.retries} retrySuccessTraces=${total.retrySuccessTraces} " +
        s"w6=${total.w6Rejects} w8=${total.w8Rejects} w9=${total.w9Rejects} elapsedMs=$elapsedMs",
    )
    assert(total.traces == config.nTraces)
    assert(total.commits > 0)
    assert(total.conflicts > 0, s"$label must exercise OCC conflicts")
    assert(total.retries > 0, s"$label must exercise retryReadLatestSnapshot")
    assert(total.retrySuccessTraces > 0, s"$label must exercise retry success")
    assert(total.w6Rejects > 0 && total.w8Rejects > 0 && total.w9Rejects > 0)
    total
  }

  private def assertNegativeControlDetected(
    name: String,
    traces: Vector[ItfTrace],
    wrap: EventStore[String, String] => EventStore[String, String],
  ): Unit = {
    val detected = traces.view.flatMap { trace =>
      withMemorySync { base =>
        try {
          val _ = OccReplayDriver.replayTrace(trace, wrap(base))
          None
        } catch {
          case err: AssertionError => Some(err.getMessage)
        }
      }
    }.headOption
    assert(detected.isDefined, s"Negative control '$name' was not detected across ${traces.size} traces")
    info(s"negative control '$name' detected: ${detected.get}")
  }

  "Quint ITF MBT replay" - {
    "reproduces identical vars and states for the same seed" taggedAs QuintMbtTag in {
      val secondStd = QuintRunner.generateTraces(stdConfig)
      assert(stdTraces.map(t => (t.fileName, t.vars, t.states)) == secondStd.map(t => (t.fileName, t.vars, t.states)))
      val secondHc = QuintRunner.generateTraces(hcConfig)
      assert(hcTraces.map(t => (t.fileName, t.vars, t.states)) == secondHc.map(t => (t.fileName, t.vars, t.states)))
    }

    "EventStore.ofMemory (sync) matches dynamodbOccMbt" taggedAs QuintMbtTag in {
      val _ = replaySuite("memory_sync/std", stdConfig, stdTraces, withMemorySync)
    }

    "EventStore.ofMemory (sync) matches dynamodbOccMbtHighContention" taggedAs QuintMbtTag in {
      val _ = replaySuite("memory_sync/hc", hcConfig, hcTraces, withMemorySync)
    }

    "EventStoreAsync.ofMemory (async) matches dynamodbOccMbt" taggedAs QuintMbtTag in {
      val _ = replaySuite("memory_async/std", stdConfig, stdTraces, withMemoryAsync)
    }

    "EventStoreAsync.ofMemory (async) matches dynamodbOccMbtHighContention" taggedAs QuintMbtTag in {
      val _ = replaySuite("memory_async/hc", hcConfig, hcTraces, withMemoryAsync)
    }

    "SqliteEventStores.of (sync) matches dynamodbOccMbt" taggedAs QuintMbtTag in {
      val _ = replaySuite("sqlite_sync/std", stdConfig, stdTraces, withSqliteSync)
    }

    "SqliteEventStores.of (sync) matches dynamodbOccMbtHighContention" taggedAs QuintMbtTag in {
      val _ = replaySuite("sqlite_sync/hc", hcConfig, hcTraces, withSqliteSync)
    }

    "SqliteEventStores.ofAsync (async) matches dynamodbOccMbt" taggedAs QuintMbtTag in {
      val _ = replaySuite("sqlite_async/std", stdConfig, stdTraces, withSqliteAsync)
    }

    "SqliteEventStores.ofAsync (async) matches dynamodbOccMbtHighContention" taggedAs QuintMbtTag in {
      val _ = replaySuite("sqlite_async/hc", hcConfig, hcTraces, withSqliteAsync)
    }
  }

  "Quint ITF MBT negative controls" - {
    "NC-1 detects swallowed OptimisticLockException" taggedAs QuintMbtTag in {
      assertNegativeControlDetected(
        "NC-1 swallow OCC",
        hcTraces,
        base =>
          new EventStore[String, String] {
            override def persistEvent(event: EventEnvelope[String]): Try[Unit] =
              base.persistEvent(event).recover { case _: OptimisticLockException => () }
            override def persistEventAndSnapshot(
              event: EventEnvelope[String],
              snapshot: SnapshotEnvelope[String],
            ): Try[Unit] =
              base.persistEventAndSnapshot(event, snapshot).recover { case _: OptimisticLockException => () }
            override def getLatestSnapshotById(id: AggregateId): Try[Option[SnapshotReadResult[String]]] =
              base.getLatestSnapshotById(id)
            override def getEventsByIdSinceSeqNr(id: AggregateId, start: Long): Try[Seq[EventEnvelope[String]]] =
              base.getEventsByIdSinceSeqNr(id, start)
          },
      )
    }

    "NC-2 detects dropped snapshot in persistEventAndSnapshot" taggedAs QuintMbtTag in {
      assertNegativeControlDetected(
        "NC-2 drop snapshot",
        stdTraces,
        base =>
          new EventStore[String, String] {
            override def persistEvent(event: EventEnvelope[String]): Try[Unit] = base.persistEvent(event)
            override def persistEventAndSnapshot(
              event: EventEnvelope[String],
              snapshot: SnapshotEnvelope[String],
            ): Try[Unit] =
              base.persistEvent(event)
            override def getLatestSnapshotById(id: AggregateId): Try[Option[SnapshotReadResult[String]]] =
              base.getLatestSnapshotById(id)
            override def getEventsByIdSinceSeqNr(id: AggregateId, start: Long): Try[Seq[EventEnvelope[String]]] =
              base.getEventsByIdSinceSeqNr(id, start)
          },
      )
    }

    "NC-3 detects W-8 ContractViolationException misclassified as OptimisticLockException" taggedAs QuintMbtTag in {
      assertNegativeControlDetected(
        "NC-3 misclassify W-8",
        stdTraces,
        base =>
          new EventStore[String, String] {
            override def persistEvent(event: EventEnvelope[String]): Try[Unit] =
              base.persistEvent(event).recoverWith {
                case err: ContractViolationException if err.rule() == "W-8" =>
                  Failure(new OptimisticLockException(event.aggregateId(), event.seqNr(), OptionalLong.empty(), err))
              }
            override def persistEventAndSnapshot(
              event: EventEnvelope[String],
              snapshot: SnapshotEnvelope[String],
            ): Try[Unit] =
              base.persistEventAndSnapshot(event, snapshot)
            override def getLatestSnapshotById(id: AggregateId): Try[Option[SnapshotReadResult[String]]] =
              base.getLatestSnapshotById(id)
            override def getEventsByIdSinceSeqNr(id: AggregateId, start: Long): Try[Seq[EventEnvelope[String]]] =
              base.getEventsByIdSinceSeqNr(id, start)
          },
      )
    }
  }
}
