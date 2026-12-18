"""GitHub pull-request review and CI check-run connector."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

from pepsicode.service.connectors.base import Connector, ConnectorError, ExternalEvent

API_BASE, REQUEST_TIMEOUT, MAX_PRS_PER_POLL = "https://api.github.com", 20, 10


def http_get_json(url: str, *, token: str | None) -> tuple[int, Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "pepsicode-service",
        "X-GitHub-Api-Version": "2022-11-28",
        **({"Authorization": f"Bearer {token}"} if token else {}),
    }
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers=headers, method="GET"), timeout=REQUEST_TIMEOUT
        ) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return error.code, {}
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        raise ConnectorError(f"github request failed: {error}") from error


class GitHubConnector(Connector):
    name = "github"

    def __init__(
        self, *, repository: str, token: str | None, api_base: str = API_BASE, max_prs: int = MAX_PRS_PER_POLL
    ) -> None:
        if not repository or "/" not in repository:
            raise ValueError("repository must be 'owner/name'")
        self.repository, self._token, self._api_base, self._max_prs = repository, token, api_base.rstrip("/"), max_prs

    def health(self) -> dict:
        return {"name": self.name, "enabled": self._token is not None, "repository": self.repository}

    def _get(self, path: str) -> tuple[int, Any]:
        return http_get_json(f"{self._api_base}{path}", token=self._token)

    def poll(self) -> list[ExternalEvent]:
        if self._token is None:
            return []
        status, pulls = self._get(
            f"/repos/{self.repository}/pulls?state=all&sort=updated&direction=desc&per_page={self._max_prs}"
        )
        if status != 200:
            raise ConnectorError(f"github pull list returned HTTP {status}")
        events: list[ExternalEvent] = []
        for pull in pulls[: self._max_prs]:
            if isinstance(pull, dict) and isinstance(number := pull.get("number"), int):
                events.extend(
                    self._poll_pr(
                        number,
                        str(pull.get("title", f"PR #{number}")),
                        pull.get("head", {}),
                        str(pull.get("updated_at", "")),
                    )
                )
        return events

    def _poll_pr(self, number: int, title: str, head: Any, updated_at: str) -> list[ExternalEvent]:
        events: list[ExternalEvent] = []
        head_sha = head.get("sha") if isinstance(head, dict) else None
        status, reviews = self._get(f"/repos/{self.repository}/pulls/{number}/reviews?per_page=20")
        if status == 200 and isinstance(reviews, list):
            for r in reviews:
                if (
                    not isinstance(r, dict)
                    or (rid := r.get("id")) is None
                    or not (state := str(r.get("state", "")))
                    or r.get("commit_id", head_sha) != head_sha
                ):
                    continue
                events.append(
                    ExternalEvent(
                        f"{self.repository}#review-{rid}",
                        "github.review",
                        self.repository,
                        f"PR #{number} {title}: review {state}",
                        str(r.get("body", "") or "")[:2000],
                        str(head_sha) if head_sha else None,
                        {"pr": number, "review_state": state, "head_sha": head_sha, "pr_updated_at": updated_at},
                    )
                )
        if head_sha:
            status, checks = self._get(f"/repos/{self.repository}/commits/{head_sha}/check-runs?per_page=50")
            if status == 200 and isinstance(checks, dict):
                for c in checks.get("check_runs", []) or []:
                    if not isinstance(c, dict) or (cid := c.get("id")) is None or (conc := c.get("conclusion")) is None:
                        continue
                    events.append(
                        ExternalEvent(
                            f"{self.repository}#check-{cid}",
                            "github.check",
                            self.repository,
                            f"PR #{number} check {c.get('name', 'unknown')}: {conc}",
                            f"head {head_sha} run {c.get('html_url', '')}",
                            str(head_sha),
                            {
                                "pr": number,
                                "check_name": c.get("name"),
                                "conclusion": conc,
                                "run_id": c.get("run_id"),
                                "head_sha": head_sha,
                                "pr_updated_at": updated_at,
                            },
                        )
                    )
        return events


def build_github_connector(settings: dict) -> GitHubConnector | None:
    if not isinstance(settings, dict) or not settings.get("enabled"):
        return None
    return GitHubConnector(
        repository=str(settings.get("repository", "")),
        token=os.environ.get(str(settings.get("token_env", "GITHUB_TOKEN"))),
    )
