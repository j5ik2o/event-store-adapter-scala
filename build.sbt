import Dependencies.{j5ik2o, logback, scalatest, testSupport, Versions}
import Dependencies.Versions._

ThisBuild / organization := "io.github.j5ik2o"
ThisBuild / organizationName := "io.github.j5ik2o"
ThisBuild / homepage := Some(url("https://github.com/j5ik2o/event-store-adapter-scala"))
ThisBuild / licenses := List(
  "MIT" -> url("https://opensource.org/license/mit/"),
  "Apache-2.0" -> url("https://www.apache.org/licenses/LICENSE-2.0"),
)
ThisBuild / developers := List(
  Developer(
    id = "j5ik2o",
    name = "Junichi Kato",
    email = "j5ik2o@gmail.com",
    url = url("https://blog.j5ik2o.me"),
  ),
)
ThisBuild / scmInfo := Some(
  ScmInfo(
    url("https://github.com/j5ik2o/event-store-adapter-scala"),
    "scm:git@github.com:j5ik2o/event-store-adapter-scala.git",
  ),
)
ThisBuild / scalaVersion := Versions.scala213Version
ThisBuild / crossScalaVersions := Seq(
  Versions.scala213Version,
  Versions.scala3Version,
)
val commonFlags = Seq(
  "-feature",
  "-deprecation",
  "-unchecked",
  "-encoding",
  "UTF-8",
)
def extraFlags(scalaVer: String): Seq[String] =
  CrossVersion.partialVersion(scalaVer) match {
    case Some((3, _)) =>
      Seq(
        "-source:3.0-migration",
        "-Xignore-scala2-macros",
        "-Xtarget:8",
        "-Wunused:all",
      )
    case Some((2, _)) =>
      Seq(
        "-language:_",
        "-Ydelambdafy:method",
        "-target:jvm-1.8",
        "-Yrangepos",
        "-Ywarn-unused",
      )
    case _ => Nil
  }
ThisBuild / scalacOptions ++= commonFlags ++ extraFlags(scalaVersion.value)
ThisBuild / exportJars := true
ThisBuild / semanticdbEnabled := true
ThisBuild / semanticdbVersion := scalafixSemanticdb.revision
ThisBuild / Test / publishArtifact := false
ThisBuild / Test / fork := true
ThisBuild / Test / parallelExecution := false
ThisBuild / Compile / doc / sources := {
  val old = (Compile / doc / sources).value
  if (scalaVersion.value == scala3Version) {
    Nil
  } else {
    old
  }
}
ThisBuild / envVars := Map(
  "AWS_REGION" -> "ap-northeast-1",
  "AWS_JAVA_V1_DISABLE_DEPRECATION_ANNOUNCEMENT" -> "true",
)
ThisBuild / scalaBinaryVersion := CrossVersion.binaryScalaVersion(scalaVersion.value)
// 版は根の `version`（1行）だけが決める。版上げの PR（Bump Version）だけが書き換える。
// .github/release-gate.py は1行と改行1つだけを受け付けるので、関門が通す中身は trim しても同じ版になる。
ThisBuild / version := IO.read((LocalRootProject / baseDirectory).value / "version").trim
ThisBuild / publishMavenStyle := true
ThisBuild / pomIncludeRepository := (_ => false)
ThisBuild / credentials += Credentials(Path.userHome / ".sbt" / "1.0" / "sonatype_credentials")
ThisBuild / resolvers ++= Resolver.sonatypeOssRepos("staging")
ThisBuild / resolvers ++= Resolver.sonatypeOssRepos("releases")

lazy val core = (project in file("core"))
  .settings(
    name := "event-store-adapter-scala-core",
    libraryDependencies ++= Seq(j5ik2o.driver("core")) ++
      Seq("dynamodb", "spanner", "bigtable", "sqlite").map(j5ik2o.driver(_) % Provided),
  )

def driverProject(backend: String) = Project(backend, file(backend))
  .dependsOn(core)
  .settings(
    name := s"event-store-adapter-scala-$backend",
    libraryDependencies += j5ik2o.driver(backend),
  )

lazy val dynamodb = driverProject("dynamodb")
lazy val spanner = driverProject("spanner")
lazy val bigtable = driverProject("bigtable")
lazy val sqlite = driverProject("sqlite")

lazy val coreOnly = (project in file("core-only"))
  .dependsOn(core)
  .settings(
    publish / skip := true,
    libraryDependencies += scalatest.scalatest % Test,
  )

lazy val dynamodbOnly = (project in file("dynamodb-only"))
  .dependsOn(core, dynamodb)
  .settings(
    publish / skip := true,
    libraryDependencies ++= Seq(
      scalatest.scalatest % Test,
      testSupport.testcontainers % Test,
      testSupport.apacheClient % Test,
      testSupport.nettyClient % Test,
    ),
  )

lazy val root = (project in file("."))
  .aggregate(core, dynamodb, spanner, bigtable, sqlite, coreOnly, dynamodbOnly)
  .dependsOn(core, dynamodb, spanner, bigtable, sqlite)
  .settings(
    name := "event-store-adapter-scala",
    libraryDependencies ++= Seq(
      scalatest.scalatest % Test,
      logback.classic % Test,
      j5ik2o.eventStoreAdapterJava % Test,
      testSupport.junitApi % Test,
      testSupport.junitEngine % Test,
      testSupport.junitLauncher % Test,
      testSupport.testcontainers % Test,
      testSupport.jsonSchema % Test,
      testSupport.apacheClient % Test,
      testSupport.nettyClient % Test,
    ),
    Test / javaOptions ++= Seq(
      s"-Deswa.implementation.version=${version.value}",
      s"-Deswa.scala.version=${scalaVersion.value}",
    ),
    Test / testOptions ++= {
      val runQuintMbt =
        sys.props.get("quint.mbt.run").contains("true") || sys.env.get("QUINT_MBT_RUN").contains("1")
      if (runQuintMbt) Nil
      else
        Seq(
          Tests.Argument(
            TestFrameworks.ScalaTest,
            "-l",
            "com.github.j5ik2o.event.store.adapter.scala.quintmbt.QuintMbt",
          ),
        )
    },
  )

// --- Custom commands
addCommandAlias("lint", ";scalafmtCheck;test:scalafmtCheck;scalafmtSbtCheck;scalafixAll --check")
addCommandAlias("fmt", ";scalafmtAll;scalafmtSbt;scalafix RemoveUnused")
