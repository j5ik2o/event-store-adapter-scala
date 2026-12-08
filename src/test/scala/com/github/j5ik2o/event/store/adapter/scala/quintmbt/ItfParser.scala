package com.github.j5ik2o.event.store.adapter.scala.quintmbt

import com.fasterxml.jackson.core.StreamReadFeature
import com.fasterxml.jackson.databind.JsonNode
import com.fasterxml.jackson.databind.json.JsonMapper

import java.nio.file.{Files, Path}
import scala.jdk.CollectionConverters._

object ItfParser {
  private val mapper: JsonMapper =
    JsonMapper.builder().enable(StreamReadFeature.STRICT_DUPLICATE_DETECTION).build()

  def parseFile(path: Path): ItfTrace =
    parseBytes(path.getFileName.toString, Files.readAllBytes(path))

  def parseString(fileName: String, content: String): ItfTrace =
    parseBytes(fileName, content.getBytes(java.nio.charset.StandardCharsets.UTF_8))

  private def parseBytes(fileName: String, bytes: Array[Byte]): ItfTrace = {
    val root = mapper.readTree(bytes)
    if (!root.isObject) {
      throw new IllegalArgumentException(s"$fileName: ITF root must be a JSON object")
    }
    val varsNode = requireField(root, "vars", fileName)
    if (!varsNode.isArray) {
      throw new IllegalArgumentException(s"$fileName: ITF vars must be an array")
    }
    val vars = varsNode.elements().asScala.map(_.asText()).toVector
    val headSeqKey = resolveUniqueVar(vars, "::headSeq", fileName)
    val snapSeqKey = resolveUniqueVar(vars, "::snapSeq", fileName)
    val writersKey = resolveUniqueVar(vars, "::writers", fileName)
    val flagsKey = resolveUniqueVar(vars, "::flags", fileName)

    val statesNode = requireField(root, "states", fileName)
    if (!statesNode.isArray || statesNode.isEmpty) {
      throw new IllegalArgumentException(s"$fileName: ITF states must be a non-empty array")
    }

    val states = statesNode
      .elements()
      .asScala
      .zipWithIndex
      .map { case (st, idx) =>
        val ctx = s"$fileName[state=$idx]"
        val actionNode = requireField(st, "mbt::actionTaken", ctx)
        if (!actionNode.isTextual || actionNode.asText().trim.isEmpty) {
          throw new IllegalArgumentException(s"$ctx: mbt::actionTaken must be a non-empty string")
        }
        val actionTaken = actionNode.asText()
        val picks = requireField(st, "mbt::nondetPicks", ctx)
        val pickW = parseOptionInt(requireField(picks, "w", s"$ctx.nondetPicks"), s"$ctx.nondetPicks.w")
        val pickA = parseOptionInt(requireField(picks, "a", s"$ctx.nondetPicks"), s"$ctx.nondetPicks.a")
        if (idx == 0) {
          if (actionTaken != "init") {
            throw new IllegalArgumentException(s"$ctx: state 0 must have mbt::actionTaken == init, got $actionTaken")
          }
          if (pickW.nonEmpty || pickA.nonEmpty) {
            throw new IllegalArgumentException(s"$ctx: state 0 must have w=None and a=None, got w=$pickW a=$pickA")
          }
        }
        val headSeq = parseIntMap(requireField(st, headSeqKey, ctx), s"$ctx.headSeq")(parseLong(_, s"$ctx.headSeq.val"))
        val snapSeq = parseIntMap(requireField(st, snapSeqKey, ctx), s"$ctx.snapSeq")(parseLong(_, s"$ctx.snapSeq.val"))
        val writers = parseIntMap(requireField(st, writersKey, ctx), s"$ctx.writers") { wNode =>
          parseWriterState(wNode, s"$ctx.writer")
        }
        val flags = requireField(st, flagsKey, ctx)
        ItfState(
          actionTaken = actionTaken,
          pickW = pickW,
          pickA = pickA,
          headSeq = headSeq,
          snapSeq = snapSeq,
          writers = writers,
          hasConflict = requireBoolean(flags, "hasConflict", s"$ctx.flags"),
          hasRetrySuccess = requireBoolean(flags, "hasRetrySuccess", s"$ctx.flags"),
        )
      }
      .toVector

    ItfTrace(fileName = fileName, vars = vars, states = states)
  }

  private def resolveUniqueVar(vars: Vector[String], suffix: String, fileName: String): String = {
    val matches = vars.filter(_.endsWith(suffix))
    if (matches.isEmpty) {
      throw new IllegalArgumentException(s"$fileName: ITF vars missing required suffix $suffix")
    }
    if (matches.size > 1) {
      throw new IllegalArgumentException(
        s"$fileName: ITF vars has duplicate or ambiguous suffix $suffix: ${matches.mkString(", ")}",
      )
    }
    matches.head
  }

  private def requireField(node: JsonNode, field: String, ctx: String): JsonNode =
    if (node.isObject && node.has(field)) {
      node.get(field)
    } else {
      throw new IllegalArgumentException(s"$ctx: missing required field '$field'")
    }

  private def requireBoolean(node: JsonNode, field: String, ctx: String): Boolean = {
    val value = requireField(node, field, ctx)
    if (!value.isBoolean) {
      throw new IllegalArgumentException(s"$ctx.$field: expected boolean, got $value")
    }
    value.asBoolean()
  }

  private def parseInt(node: JsonNode, ctx: String): Int =
    if (node.isObject && node.has("#bigint") && node.size() == 1) {
      node.get("#bigint").asText().toInt
    } else if (node.isIntegralNumber) {
      node.asInt()
    } else {
      throw new IllegalArgumentException(s"$ctx: expected integer or #bigint, got $node")
    }

  private def parseLong(node: JsonNode, ctx: String): Long =
    if (node.isObject && node.has("#bigint") && node.size() == 1) {
      node.get("#bigint").asText().toLong
    } else if (node.isIntegralNumber) {
      node.asLong()
    } else {
      throw new IllegalArgumentException(s"$ctx: expected long or #bigint, got $node")
    }

  private def requireEmptyTuple(node: JsonNode, ctx: String): Unit = {
    val isEmptyTup =
      node.isObject && node.size() == 1 && node.has("#tup") && node.get("#tup").isArray && node.get("#tup").isEmpty
    if (!isEmptyTup) {
      throw new IllegalArgumentException(s"$ctx: expected nullary variant value {\"#tup\":[]}, got $node")
    }
  }

  private def parseVariant(node: JsonNode, ctx: String): (String, JsonNode) = {
    if (!node.isObject || !node.has("tag") || !node.has("value") || node.size() != 2) {
      throw new IllegalArgumentException(s"$ctx: expected Variant {\"tag\":...,\"value\":...}, got $node")
    }
    val tagNode = node.get("tag")
    if (!tagNode.isTextual) {
      throw new IllegalArgumentException(s"$ctx: Variant tag must be string, got $tagNode")
    }
    (tagNode.asText(), node.get("value"))
  }

  private def parseOptionInt(node: JsonNode, ctx: String): Option[Int] =
    parseVariant(node, ctx) match {
      case ("None", value) =>
        requireEmptyTuple(value, s"$ctx.None")
        None
      case ("Some", value) =>
        Some(parseInt(value, s"$ctx.Some"))
      case (other, _) =>
        throw new IllegalArgumentException(s"$ctx: unknown Option tag '$other'")
    }

  private def parseNullaryTag(node: JsonNode, ctx: String): String = {
    val (tag, value) = parseVariant(node, ctx)
    requireEmptyTuple(value, s"$ctx.$tag")
    tag
  }

  private def parsePhase(node: JsonNode, ctx: String): WriterPhase =
    parseNullaryTag(node, ctx) match {
      case "Idle" => WriterPhase.Idle
      case "SnapshotReadDone" => WriterPhase.SnapshotReadDone
      case "ReadyToWrite" => WriterPhase.ReadyToWrite
      case "Conflict" => WriterPhase.Conflict
      case other => throw new IllegalArgumentException(s"$ctx: unsupported WriterPhase '$other'")
    }

  private def parseWriteError(node: JsonNode, ctx: String): WriteError =
    parseNullaryTag(node, ctx) match {
      case "NoError" => WriteError.NoError
      case "OptimisticLock" => WriteError.OptimisticLock
      case "ContractViolationGap" => WriteError.ContractViolationGap
      case "ContractViolationZeroSeq" => WriteError.ContractViolationZeroSeq
      case "ContractViolationSnapSeq" => WriteError.ContractViolationSnapSeq
      case other => throw new IllegalArgumentException(s"$ctx: unknown WriteError '$other'")
    }

  private def parseSeqBits(node: JsonNode, ctx: String): SeqBits =
    SeqBits(
      s1 = requireBoolean(node, "s1", ctx),
      s2 = requireBoolean(node, "s2", ctx),
      s3 = requireBoolean(node, "s3", ctx),
      s4 = requireBoolean(node, "s4", ctx),
      s5 = requireBoolean(node, "s5", ctx),
    )

  private def parseWriterState(node: JsonNode, ctx: String): WriterState =
    WriterState(
      phase = parsePhase(requireField(node, "phase", ctx), s"$ctx.phase"),
      aid = parseInt(requireField(node, "aid", ctx), s"$ctx.aid"),
      observedHeadSeq = parseLong(requireField(node, "observedHeadSeq", ctx), s"$ctx.observedHeadSeq"),
      observedHasSnap = requireBoolean(node, "observedHasSnap", ctx),
      observedSnapSeq = parseLong(requireField(node, "observedSnapSeq", ctx), s"$ctx.observedSnapSeq"),
      loadedSeqNr = parseLong(requireField(node, "loadedSeqNr", ctx), s"$ctx.loadedSeqNr"),
      loadedBits = parseSeqBits(requireField(node, "loadedBits", ctx), s"$ctx.loadedBits"),
      hadConflict = requireBoolean(node, "hadConflict", ctx),
      lastError = parseWriteError(requireField(node, "lastError", ctx), s"$ctx.lastError"),
    )

  private def parseIntMap[V](node: JsonNode, ctx: String)(f: JsonNode => V): Map[Int, V] = {
    if (!node.isObject || !node.has("#map") || !node.get("#map").isArray) {
      throw new IllegalArgumentException(s"$ctx: expected #map object, got $node")
    }
    node
      .get("#map")
      .elements()
      .asScala
      .map { entry =>
        if (!entry.isArray || entry.size() != 2) {
          throw new IllegalArgumentException(s"$ctx: malformed #map entry $entry")
        }
        parseInt(entry.get(0), s"$ctx.key") -> f(entry.get(1))
      }
      .toMap
  }
}
