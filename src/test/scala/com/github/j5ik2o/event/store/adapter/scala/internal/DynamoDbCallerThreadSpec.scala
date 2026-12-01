package com.github.j5ik2o.event.store.adapter.scala.internal

import com.github.j5ik2o.event.store.adapter.java.core.{
  AggregateId,
  EventEnvelope,
  EventStoreConfig,
  JsonPayloadSerializer,
  SnapshotEnvelope,
}
import com.github.j5ik2o.event.store.adapter.scala.{DynamoDbEventStores, EventStoreAsync}
import org.scalatest.freespec.AnyFreeSpec
import software.amazon.awssdk.services.dynamodb.DynamoDbAsyncClient

import java.lang.reflect.{InvocationHandler, InvocationTargetException, Method, Proxy}
import java.time.Instant
import java.util.concurrent.{CompletableFuture, CountDownLatch, Executors, TimeUnit}
import scala.concurrent.duration._
import scala.concurrent.{Await, ExecutionContext, Future}

final class DynamoDbCallerThreadSpec extends AnyFreeSpec {
  private val id = AggregateId.of("Account", "caller-thread")
  private val time = Instant.parse("2026-10-10T00:00:00.123456789Z")
  private val config: EventStoreConfig[String, String] = EventStoreConfig
    .builder[String, String]()
    .payloadSerializer(JsonPayloadSerializer.of(classOf[String]))
    .snapshotSerializer(JsonPayloadSerializer.of(classOf[String]))
    .build()

  private def event(seq: Long): EventEnvelope[String] = EventEnvelope
    .builder[String]()
    .aggregateId(id)
    .seqNr(seq)
    .occurredAt(time)
    .manifest(s"event-$seq")
    .payload(s"payload-$seq")
    .build()

  private def snapshot(seq: Long): SnapshotEnvelope[String] = SnapshotEnvelope
    .builder[String]()
    .seqNr(seq)
    .manifest(s"state-$seq")
    .aggregate(s"aggregate-$seq")
    .build()

  /** Holds every SDK response after `hold()` until `release()`, without blocking any thread. */
  private final class HeldResponses(underlying: DynamoDbAsyncClient) {
    @volatile private var holding = false
    val entered = new CountDownLatch(1)
    private val released = new CompletableFuture[AnyRef]()

    def hold(): Unit = holding = true
    def release(): Unit = released.complete(null)

    val client: DynamoDbAsyncClient = Proxy
      .newProxyInstance(
        classOf[DynamoDbAsyncClient].getClassLoader,
        Array[Class[_]](classOf[DynamoDbAsyncClient]),
        new InvocationHandler {
          override def invoke(proxy: AnyRef, method: Method, args: Array[AnyRef]): AnyRef = {
            val result =
              try method.invoke(underlying, (if (args == null) Array.empty[AnyRef] else args): _*)
              catch { case e: InvocationTargetException => throw e.getCause }
            result match {
              case response: CompletableFuture[_] if holding =>
                entered.countDown()
                response
                  .asInstanceOf[CompletableFuture[AnyRef]]
                  .thenCombine(released, (value: AnyRef, _: AnyRef) => value)
              case other => other
            }
          }
        },
      )
      .asInstanceOf[DynamoDbAsyncClient]
  }

  private def callerStaysFree(name: String)(action: (EventStoreAsync[String, String], ExecutionContext) => Future[_]) =
    DynamoDBUtils.withTables { (_, async, tables) =>
      val executor = Executors.newSingleThreadExecutor()
      val caller = ExecutionContext.fromExecutor(executor)
      val held = new HeldResponses(async)
      try {
        val store = Await.result(DynamoDbEventStores.ofAsync(held.client, tables, config)(caller), 30.seconds)
        Await.result(store.persistEvent(event(1))(caller), 30.seconds)
        held.hold()
        val pending = Future(action(store, caller))(caller).flatten
        assert(held.entered.await(10, TimeUnit.SECONDS), s"$name never reached DynamoDB")
        val probed = new CountDownLatch(1)
        executor.execute(() => probed.countDown())
        assert(probed.await(5, TimeUnit.SECONDS), s"$name blocked the caller thread while DynamoDB had not answered")
        assert(!pending.isCompleted, s"$name completed before DynamoDB answered")
        held.release()
        Await.result(pending, 30.seconds)
      } finally {
        held.release()
        executor.shutdown()
        executor.awaitTermination(30, TimeUnit.SECONDS)
      }
    }

  "DynamoDB asynchronous operations leave the single caller thread free while the SDK response is held" - {
    "persistEvent" in callerStaysFree("persistEvent")((store, ec) => store.persistEvent(event(2))(ec))
    "persistEventAndSnapshot" in callerStaysFree("persistEventAndSnapshot") { (store, ec) =>
      store.persistEventAndSnapshot(event(2), snapshot(2))(ec)
    }
    "getLatestSnapshotById" in callerStaysFree("getLatestSnapshotById")((store, ec) =>
      store.getLatestSnapshotById(id)(ec))
    "getEventsByIdSinceSeqNr" in callerStaysFree("getEventsByIdSinceSeqNr") { (store, ec) =>
      store.getEventsByIdSinceSeqNr(id, 1L)(ec)
    }
  }
}
