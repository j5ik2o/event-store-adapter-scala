package com.github.j5ik2o.event.store.adapter.scala.quintmbt

import org.scalatest.freespec.AnyFreeSpec

import java.nio.file.Files

final class QuintMbtUnitSpec extends AnyFreeSpec {
  private val minimalValidItf: String =
    """{
      |  "vars": [
      |    "custom_mod::occ::headSeq",
      |    "custom_mod::occ::snapSeq",
      |    "custom_mod::occ::writers",
      |    "custom_mod::occ::flags",
      |    "mbt::actionTaken",
      |    "mbt::nondetPicks",
      |    "mbt::actionTaken",
      |    "mbt::nondetPicks"
      |  ],
      |  "states": [
      |    {
      |      "mbt::actionTaken": "init",
      |      "mbt::nondetPicks": {
      |        "w": { "tag": "None", "value": { "#tup": [] } },
      |        "a": { "tag": "None", "value": { "#tup": [] } }
      |      },
      |      "custom_mod::occ::headSeq": { "#map": [[{ "#bigint": "1" }, { "#bigint": "0" }]] },
      |      "custom_mod::occ::snapSeq": { "#map": [[{ "#bigint": "1" }, { "#bigint": "0" }]] },
      |      "custom_mod::occ::writers": {
      |        "#map": [[
      |          { "#bigint": "1" },
      |          {
      |            "phase": { "tag": "Idle", "value": { "#tup": [] } },
      |            "aid": { "#bigint": "0" },
      |            "observedHeadSeq": { "#bigint": "0" },
      |            "observedHasSnap": false,
      |            "observedSnapSeq": { "#bigint": "0" },
      |            "loadedSeqNr": { "#bigint": "0" },
      |            "loadedBits": { "s1": false, "s2": false, "s3": false, "s4": false, "s5": false },
      |            "hadConflict": false,
      |            "lastError": { "tag": "NoError", "value": { "#tup": [] } }
      |          }
      |        ]]
      |      },
      |      "custom_mod::occ::flags": {
      |        "hasConflict": false,
      |        "hasRetrySuccess": false
      |      }
      |    }
      |  ]
      |}""".stripMargin

  "ItfParser" - {
    "resolves arbitrary state variable prefixes and accepts duplicated mbt metadata vars" in {
      val trace = ItfParser.parseString("valid.itf.json", minimalValidItf)
      assert(trace.states.size == 1)
      assert(trace.states.head.actionTaken == "init")
      assert(trace.states.head.pickW.isEmpty && trace.states.head.pickA.isEmpty)
      assert(trace.states.head.writers(1).phase == WriterPhase.Idle)
      assert(trace.states.head.writers(1).lastError == WriteError.NoError)
    }

    "rejects nullary None without value {\"#tup\":[]}" in {
      val broken = minimalValidItf.replace(
        """{ "tag": "None", "value": { "#tup": [] } }""",
        """{ "tag": "None" }""",
      )
      assertThrows[IllegalArgumentException](ItfParser.parseString("broken-none.itf.json", broken))
    }

    "rejects unsupported WriterPhase ReadHeadOnly" in {
      val broken = minimalValidItf.replace(""""tag": "Idle"""", """"tag": "ReadHeadOnly"""")
      assertThrows[IllegalArgumentException](ItfParser.parseString("broken-phase.itf.json", broken))
    }

    "rejects empty mbt::actionTaken" in {
      val broken = minimalValidItf.replace(""""mbt::actionTaken": "init"""", """"mbt::actionTaken": """"")
      assertThrows[IllegalArgumentException](ItfParser.parseString("broken-action.itf.json", broken))
    }

    "rejects missing or duplicate state variable suffix" in {
      val missing = minimalValidItf.replace(""""custom_mod::occ::headSeq",""", "")
      assertThrows[IllegalArgumentException](ItfParser.parseString("missing-var.itf.json", missing))

      val duplicated = minimalValidItf.replace(
        """"custom_mod::occ::headSeq",""",
        """"custom_mod::occ::headSeq", "other_mod::occ::headSeq",""",
      )
      assertThrows[IllegalArgumentException](ItfParser.parseString("dup-var.itf.json", duplicated))
    }
  }

  "QuintRunner" - {
    "resolves default, JSON array, whitespace-split, and existing path with spaces" in {
      assert(QuintRunner.resolveCommand(None) == Vector("quint"))
      assert(
        QuintRunner.resolveCommand(Some("""["npx","--yes","@informalsystems/quint@0.32.0"]""")) ==
          Vector("npx", "--yes", "@informalsystems/quint@0.32.0"),
      )
      assert(
        QuintRunner.resolveCommand(Some("npx --yes @informalsystems/quint@0.32.0")) ==
          Vector("npx", "--yes", "@informalsystems/quint@0.32.0"),
      )
      val dirWithSpace = Files.createTempDirectory("quint path test ")
      try {
        val fakeBin = dirWithSpace.resolve("quint")
        Files.writeString(fakeBin, "#!/bin/sh\necho 0.32.0\n")
        assert(QuintRunner.resolveCommand(Some(fakeBin.toAbsolutePath.toString)) == Vector(fakeBin.toAbsolutePath.toString))
      } finally {
        QuintRunner.deleteDirectoryRecursively(dirWithSpace)
      }
    }

    "matches exact version line 0.32.0 even with npm notice noise" in {
      val noisy = "npm notice New minor version of npm available!\n0.32.0\nnpm notice To update run: npm install"
      assert(QuintRunner.hasExactVersionLine(noisy))
      assert(!QuintRunner.hasExactVersionLine("0.32.0-rc1\n"))
      assert(!QuintRunner.hasExactVersionLine("quint 0.32.0\n"))
    }

    "terminates timed-out process tree without blocking" in {
      val t0 = System.nanoTime()
      val err = intercept[IllegalStateException] {
        val _ = QuintRunner.runProcess(Vector("sleep", "30"), timeoutMillis = 300L)
      }
      val elapsedMs = (System.nanoTime() - t0) / 1000000L
      assert(err.getMessage.contains("timed out"))
      assert(elapsedMs < 5000L, s"Timeout took too long: ${elapsedMs}ms")
    }
  }
}
