package com.github.j5ik2o.event.store.adapter.scala.quintmbt

import com.fasterxml.jackson.databind.json.JsonMapper

import java.nio.charset.StandardCharsets
import java.nio.file.{Files, Path, Paths}
import java.util.Comparator
import java.util.concurrent.TimeUnit
import scala.jdk.CollectionConverters._
import scala.util.Try

final case class QuintRunConfig(
  specPath: Path,
  mainModule: String,
  invariant: String = "safety",
  nTraces: Int = 30,
  maxSamples: Int = 500,
  maxSteps: Int = 30,
  seed: Long = 7L,
  timeoutMillis: Long = 120000L,
) {
  def reproductionHint: String =
    s"mkdir -p /tmp/quint-repro && quint run $specPath --main=$mainModule --invariant=$invariant " +
      s"--mbt --out-itf=/tmp/quint-repro/trace_.itf.json --n-traces=$nTraces --max-samples=$maxSamples " +
      s"--max-steps=$maxSteps --seed=$seed (quint ${QuintRunner.RequiredVersion})"
}

final case class ProcessResult(exitCode: Int, output: String)

object QuintRunner {
  val RequiredVersion: String = "0.32.0"

  private val mapper: JsonMapper = JsonMapper.builder().build()
  private val traceSeqPattern = """^trace_(\d+)\.itf\.json$""".r

  def resolveCommand(rawEnv: Option[String]): Vector[String] =
    rawEnv.map(_.trim).filter(_.nonEmpty) match {
      case None => Vector("quint")
      case Some(raw) if raw.startsWith("[") =>
        val node = mapper.readTree(raw)
        if (!node.isArray || node.isEmpty) {
          throw new IllegalArgumentException(s"QUINT_CMD JSON array must be non-empty: $raw")
        }
        val items = node
          .elements()
          .asScala
          .map { elem =>
            if (!elem.isTextual || elem.asText().trim.isEmpty) {
              throw new IllegalArgumentException(s"QUINT_CMD JSON array elements must be non-empty strings: $raw")
            }
            elem.asText()
          }
          .toVector
        items
      case Some(raw) =>
        val asPath = Try(Paths.get(raw)).toOption
        if (asPath.exists(Files.isRegularFile(_))) {
          Vector(raw)
        } else {
          val parts = raw.split("\\s+").toVector.filter(_.nonEmpty)
          if (parts.isEmpty) Vector("quint") else parts
        }
    }

  def hasExactVersionLine(output: String, expectedVersion: String = RequiredVersion): Boolean =
    output.linesIterator.map(_.trim).exists(_ == expectedVersion)

  def verifyVersion(command: Vector[String], timeoutMillis: Long = 60000L): Unit = {
    val result = runProcess(command :+ "--version", timeoutMillis)
    if (result.exitCode != 0) {
      throw new IllegalStateException(
        s"Failed to check quint version (exit=${result.exitCode}): ${result.output.trim}",
      )
    }
    if (!hasExactVersionLine(result.output, RequiredVersion)) {
      throw new IllegalStateException(
        s"Expected quint version line '$RequiredVersion', got:\n${result.output.trim}",
      )
    }
  }

  def runProcess(command: Vector[String], timeoutMillis: Long, workingDir: Option[Path] = None): ProcessResult = {
    val logFile = Files.createTempFile("quint-runner-", ".log")
    try {
      val pb = new ProcessBuilder(command.asJava)
      workingDir.foreach(dir => pb.directory(dir.toFile))
      pb.redirectErrorStream(true)
      pb.redirectOutput(logFile.toFile)
      pb.environment().put("FORCE_COLOR", "0")
      pb.environment().put("NO_COLOR", "1")
      val process = pb.start()
      try {
        val finished = process.waitFor(timeoutMillis, TimeUnit.MILLISECONDS)
        if (!finished) {
          destroyProcessTree(process)
          val partial = readFileQuietly(logFile)
          throw new IllegalStateException(
            s"Process timed out after ${timeoutMillis}ms: ${command.mkString(" ")}\n$partial",
          )
        }
        val output = readFileQuietly(logFile)
        ProcessResult(process.exitValue(), output)
      } catch {
        case ie: InterruptedException =>
          destroyProcessTree(process)
          Thread.currentThread().interrupt()
          throw ie
      }
    } finally {
      val _ = Try(Files.deleteIfExists(logFile))
    }
  }

  def generateTraces(
    config: QuintRunConfig,
    command: Vector[String] = resolveCommand(sys.env.get("QUINT_CMD")),
  ): Vector[ItfTrace] = {
    verifyVersion(command, config.timeoutMillis)
    val outDir = Files.createTempDirectory("quint-mbt-itf-")
    try {
      val outItf = outDir.resolve("trace_.itf.json")
      val args = command ++ Vector(
        "run",
        config.specPath.toAbsolutePath.toString,
        s"--main=${config.mainModule}",
        s"--invariant=${config.invariant}",
        "--mbt",
        s"--out-itf=${outItf.toAbsolutePath}",
        s"--n-traces=${config.nTraces}",
        s"--max-samples=${config.maxSamples}",
        s"--max-steps=${config.maxSteps}",
        s"--seed=${config.seed}",
        "--verbosity=0",
      )
      val result = runProcess(args, config.timeoutMillis)
      if (result.exitCode != 0) {
        throw new IllegalStateException(
          s"Quint trace generation failed (exit=${result.exitCode}) for ${config.mainModule}:\n${result.output.trim}",
        )
      }
      val stream = Files.list(outDir)
      val files =
        try
          stream
            .iterator()
            .asScala
            .toVector
            .flatMap { path =>
              path.getFileName.toString match {
                case traceSeqPattern(seqStr) => Some((seqStr.toInt, path))
                case _ => None
              }
            }
            .sortBy(_._1)
            .map(_._2)
        finally
          stream.close()
      if (files.size != config.nTraces) {
        throw new IllegalStateException(
          s"Expected ${config.nTraces} ITF traces for ${config.mainModule}, found ${files.size}",
        )
      }
      files.map(ItfParser.parseFile)
    } finally deleteDirectoryRecursively(outDir)
  }

  def deleteDirectoryRecursively(dir: Path): Unit = {
    val _ = Try {
      if (Files.exists(dir)) {
        val walk = Files.walk(dir)
        try
          walk.sorted(Comparator.reverseOrder()).forEach { path =>
            val _ = Try(Files.deleteIfExists(path))
          }
        finally
          walk.close()
      }
    }
  }

  private def destroyProcessTree(process: Process): Unit = {
    val _ = Try {
      process.toHandle.descendants().forEach { child =>
        val _ = Try(child.destroyForcibly())
      }
    }
    val _ = Try(process.destroyForcibly())
    val _ = Try(process.waitFor(5L, TimeUnit.SECONDS))
  }

  private def readFileQuietly(path: Path): String =
    Try(new String(Files.readAllBytes(path), StandardCharsets.UTF_8)).getOrElse("")
}
