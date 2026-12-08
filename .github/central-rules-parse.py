#! /usr/bin/env python3
"""central-rules.py が使う型・定数と、応答や入力の構文解釈。"""

import importlib.util
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent


def _load(name, filename):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


gate = _load("release_gate", "release-gate.py")
bundle = _load("central_bundle", "central-bundle.py")

RECORD_PREFIX = "central-"
RECORD = re.compile(
    r"central-deployment-([1-9][0-9]*)-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
)
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PROCESSING = frozenset({"PENDING", "VALIDATING", "VALIDATED", "PUBLISHING"})
STATES = PROCESSING | {"PUBLISHED", "FAILED"}
ABSENT = "ABSENT"  # 照会が「無い」（404・400）と返った
QUERY_FAILED = "QUERY_FAILED"
NONE = "none"

SBT_HEADER = re.compile(r"(?:([A-Za-z][A-Za-z0-9_-]*) / )?version")
# 端末の制御列（CSI と、ESC と1文字の列：ESC 7 なども）。sbt は -batch でも supershell の消去（ESC[0J）を出すことがある
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[0-~])")


class Stop(Exception):
    """公開せずに止める。文には、人が入れる変数の行の形を含める。"""


@dataclass(frozen=True)
class Status:
    state: str  # STATES、ABSENT、QUERY_FAILED のどれか
    name: Optional[str] = None
    errors: Optional[str] = None


@dataclass(frozen=True)
class Overrides:
    attempts: dict  # (run_id, attempt) -> 'none' か ID
    checked_tags: frozenset


def parse_overrides(text):
    """CENTRAL_DEPLOYMENTS を読む。行は `<run_id>/<試み>=<ID|none>` か `tag/<vX.Y.Z>=checked`。"""
    attempts, tags = {}, set()
    for number, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        match = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)=(\S+)", line)
        if match:
            key = (int(match.group(1)), int(match.group(2)))
            value = match.group(3)
            if value != NONE and not UUID.fullmatch(value):
                raise Stop(
                    f"CENTRAL_DEPLOYMENTS line {number}: {value!r} is neither a deployment ID nor none"
                )
            if key in attempts:
                raise Stop(
                    f"CENTRAL_DEPLOYMENTS has two lines for run {key[0]} attempt {key[1]}"
                )
            attempts[key] = value
            continue
        match = re.fullmatch(r"tag/(v\S+)=checked", line)
        if match and gate.parse(match.group(1)[1:]) is not None:
            if match.group(1) in tags:
                raise Stop(f"CENTRAL_DEPLOYMENTS has two lines for {match.group(1)}")
            tags.add(match.group(1))
            continue
        raise Stop(
            f"CENTRAL_DEPLOYMENTS line {number} is not <run_id>/<attempt>=<deployment ID|none> "
            f"or tag/vX.Y.Z=checked: {line!r}"
        )
    return Overrides(attempts, frozenset(tags))


def parse_record(name):
    """artifact の名前を (試み, ID) にする。central- で始まらなければ None。形が違えば止める。"""
    if not name.startswith(RECORD_PREFIX):
        return None
    match = RECORD.fullmatch(name)
    if not match:
        raise Stop(
            f"artifact {name!r} starts with {RECORD_PREFIX} but is not central-deployment-<attempt>-<ID>"
        )
    return int(match.group(1)), match.group(2)


def record_name(attempt, deployment):
    return f"central-deployment-{attempt}-{deployment}"


def deployment_name(version, run_id, attempt):
    return f"event-store-adapter-scala-{version}-run{run_id}-{attempt}"


def required_published(version, codes):
    """公開先に必要な版が repo1 に出ているか。codes は 成果物 -> 状態の番号（照会の失敗は None）。
    12 とも 200 なら True、どれも 200 か 404 なら False。ほかの応答があれば止める（「読めない」を「無い」と見ない）。"""
    unreadable = {
        artifact: codes.get(artifact)
        for artifact in bundle.ARTIFACTS
        if codes.get(artifact) not in (200, 404)
    }
    if unreadable:
        raise Stop(
            f"could not read {version} from repo1: "
            + ", ".join(f"{artifact} ({code})" for artifact, code in unreadable.items())
        )
    return all(codes[artifact] == 200 for artifact in bundle.ARTIFACTS)


def check_build_version(output, tag):
    """`sbt -batch --error '+print version'` の標準出力を読み、すべての値がタグの版かを確かめる（設計 design-r5.md §1・§12）。

    出力は「`<project> / version`（根は `version`）の見出しの行」と、その次の「タブで始まる値の行」の組で、集約する
    すべてのプロジェクトと、両方の Scala の版が出る。端末の制御列と空行は除いて読む。公開するプロジェクト
    （bundle.PROJECTS）は、Scala の版の数（bundle.SCALA_BINARY_VERSIONS）だけちょうど出なければならない（漏れを見つける）。
    値の行の無い見出し、見出しの無い値の行、ほかの形の行、版が1つでも違う、は止める。"""
    lines = [line for line in ANSI.sub("", output).split("\n") if line != ""]
    counts = {}
    values = []
    index = 0
    while index < len(lines):
        header = SBT_HEADER.fullmatch(lines[index])
        if not header:
            raise Stop(
                f'sbt printed {lines[index]!r} where "<project> / version" was expected'
            )
        if index + 1 >= len(lines) or not lines[index + 1].startswith("\t"):
            raise Stop(f"sbt printed no version after {lines[index]!r}")
        project = header.group(1) or ""
        counts[project] = counts.get(project, 0) + 1
        values.append(lines[index + 1][1:])
        index += 2
    wrong = sorted({value for value in values if f"v{value}" != tag})
    if wrong:
        raise Stop(f"sbt builds {wrong}, but the tag is {tag}")
    expected = len(bundle.SCALA_BINARY_VERSIONS)
    missing = {
        project or "<root>": counts.get(project, 0)
        for project in bundle.PROJECTS
        if counts.get(project, 0) != expected
    }
    if missing:
        raise Stop(
            f"sbt printed the version of these published projects {missing} times, expected {expected} "
            f"(one per Scala version)"
        )
    return values[0]


def parse_status(code, body):
    """Portal の status の応答を Status にする。"""
    if code in (400, 404):
        return Status(ABSENT)
    if code != 200:
        return Status(QUERY_FAILED)
    try:
        data = json.loads(body)
    except ValueError:
        return Status(QUERY_FAILED)
    if not isinstance(data, dict):
        return Status(QUERY_FAILED)
    state = data.get("deploymentState")
    if not isinstance(state, str) or state not in STATES:
        return Status(QUERY_FAILED)
    errors = data.get("errors")
    return Status(
        state,
        data.get("deploymentName"),
        json.dumps(errors, ensure_ascii=False) if errors else None,
    )
