#! /usr/bin/env python3
"""central-portal.py が使う GitHub API 照会・事実収集・出力書き込み。"""

import json
import os
import uuid
from datetime import datetime
from pathlib import Path


class GitHub:
    def __init__(self, http_fn, rules):
        self.http_fn = http_fn
        self.rules = rules
        self.base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip(
            "/"
        )
        self.repository = os.environ["GITHUB_REPOSITORY"]
        self.headers = {
            "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def get(self, path):
        code, body = self.http_fn(
            "GET", f"{self.base}/repos/{self.repository}/{path}", self.headers
        )
        if code != 200:
            raise self.rules.Stop(f"GitHub returned {code} for {path}; re-run the job")
        try:
            return json.loads(body)
        except ValueError as error:
            raise self.rules.Stop(
                f"GitHub returned a body that is not JSON for {path}"
            ) from error

    def pages(self, path, key):
        """ページを送って全件を返す。(全件の数, 項目)。"""
        items, page, total = [], 1, None
        while True:
            separator = "&" if "?" in path else "?"
            data = self.get(f"{path}{separator}per_page=100&page={page}")
            total = data.get("total_count", 0)
            batch = data.get(key) or []
            items += batch
            if not batch or len(items) >= total or len(items) >= self.rules.MAX_RUNS:
                return total, items
            page += 1


def timestamp(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None


def run_attempts(item, stop_cls):
    value = item.get("run_attempt")
    if not isinstance(value, int) or value < 1:
        raise stop_cls(
            f"GitHub returned no run_attempt for run {item.get('id')}; re-run the job"
        )
    return value


def _build_run_details(run, github, rules):
    _, jobs = github.pages(f"actions/runs/{run.id}/jobs?filter=all", "jobs")
    _, artifacts = github.pages(f"actions/runs/{run.id}/artifacts", "artifacts")
    return rules.Run(
        run.id,
        run.created_at,
        run.head_branch,
        run.event,
        jobs=tuple(
            rules.Job(
                name=job.get("name", ""),
                run_attempt=int(job.get("run_attempt") or 1),
                started_at=job.get("started_at"),
                completed_at=job.get("completed_at"),
                runner_id=job.get("runner_id"),
                runner_name=job.get("runner_name"),
                steps=tuple(
                    rules.Step(
                        step.get("name", ""),
                        step.get("status"),
                        step.get("conclusion"),
                    )
                    for step in job.get("steps") or ()
                ),
            )
            for job in jobs
        ),
        artifacts=tuple(
            rules.Artifact(
                artifact["name"],
                bool(artifact.get("expired")),
                timestamp(artifact.get("expires_at")),
            )
            for artifact in artifacts
            if artifact.get("name", "").startswith(rules.RECORD_PREFIX)
        ),
        attempts=run.attempts,
    )


def gather(version, remote, github, now, rules, remote_tags_fn):
    total, raw_runs = github.pages(
        f"actions/workflows/{rules.WORKFLOW_FILE}/runs", "workflow_runs"
    )
    runs = []
    for item in raw_runs:
        run = rules.Run(
            id=int(item["id"]),
            created_at=timestamp(item["created_at"]),
            head_branch=item.get("head_branch"),
            event=item.get("event", ""),
            attempts=run_attempts(item, rules.Stop),
        )
        if rules.counted(run, now):
            run = _build_run_details(run, github, rules)
        runs.append(run)
    try:
        tags = tuple(
            rules.gate.stable_tags(
                rules.gate.remote_tags(remote_tags_fn(remote))
            ).keys()
        )
    except ValueError as error:
        raise rules.Stop(
            f"could not read the tags of {remote}: {error}; re-run the job"
        ) from error
    return rules.Facts(
        version=version,
        current_run=int(os.environ.get("GITHUB_RUN_ID", "0")),
        current_attempt=int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
        now=now,
        total_runs=total,
        runs=tuple(runs),
        overrides_text=os.environ.get("CENTRAL_DEPLOYMENTS", ""),
        remote_tags=tags,
    )


def write_output(**values):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as output:
            for key, value in values.items():
                output.write(f"{key}={value}\n")


def summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as output:
            output.write(text + "\n")


def multipart(path, filename):
    boundary = uuid.uuid4().hex
    data = Path(path).read_bytes()
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="bundle"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    )
    body = head.encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return f"multipart/form-data; boundary={boundary}", body
