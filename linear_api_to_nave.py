#!/usr/bin/env python3
"""Export Linear issues and their complete status history to Nave CSV."""

from __future__ import annotations

import argparse
import csv
import heapq
import os
import sys
import tempfile
from collections import defaultdict
from datetime import date, datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
import yaml
from requests.adapters import HTTPAdapter
from urllib3.util import Retry


LINEAR_API_URL = "https://api.linear.app/graphql"
NAVE_DATE_FORMAT = "%d/%m/%Y"
NAVE_MAX_FILE_SIZE = 32 * 1024 * 1024
ISSUE_PAGE_SIZE = 10
NESTED_PAGE_SIZE = 50
DETAIL_PAGE_SIZE = 100

STATE_TYPE_ORDER = {
    "triage": 0,
    "backlog": 1,
    "unstarted": 2,
    "started": 3,
    "completed": 4,
    "canceled": 5,
}

RESERVED_NAVE_COLUMNS = {
    "Id",
    "Name",
    "Blocked Date Range",
    "Due Date",
    "Task URL",
    "Team",
    "Current Status",
    "Labels",
    "Priority",
    "Assignee",
}


class ConversionError(RuntimeError):
    """Raised when a complete and valid Nave export cannot be produced."""


class LinearAPIError(ConversionError):
    """Raised when Linear does not return a complete successful response."""


class LinearAPIToNaveConverter:
    """Fetch Linear data and convert it to Nave's manual-upload CSV format."""

    def __init__(
        self,
        config_path: str,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.config = self._load_config(config_path)
        self.api_key = os.environ.get("LINEAR_API_KEY") or self.config.get(
            "linear_api_key"
        )
        if (
            not isinstance(self.api_key, str)
            or not self.api_key
            or self.api_key == "lin_api_YOUR_KEY_HERE"
        ):
            raise ConversionError(
                "Set LINEAR_API_KEY or linear_api_key in the configuration file"
            )

        self.filters = self._load_filters()
        self.workflow_config = self._load_workflow_config()
        self.network_config = self._load_network_config()
        self.output_timezone = self._load_timezone()

        self.api_url = LINEAR_API_URL
        self.headers = {
            "Authorization": str(self.api_key),
            "Content-Type": "application/json",
        }
        self.session = session or self._build_session()
        self.session.headers.update(self.headers)
        self.request_timeout = (
            self.network_config["connect_timeout_seconds"],
            self.network_config["read_timeout_seconds"],
        )

        self.stats: Dict[str, Any] = {
            "fetched": 0,
            "written": 0,
            "history_pages": 0,
            "label_pages": 0,
        }
        self.log_file: Optional[Any] = None

    @staticmethod
    def _load_config(config_path: str) -> Dict[str, Any]:
        try:
            with open(config_path, "r", encoding="utf-8") as config_file:
                config = yaml.safe_load(config_file)
        except FileNotFoundError as exc:
            raise ConversionError(f"Config file not found: {config_path}") from exc
        except OSError as exc:
            raise ConversionError(f"Unable to read config file: {exc}") from exc
        except yaml.YAMLError as exc:
            raise ConversionError(f"Invalid YAML in config file: {exc}") from exc

        if config is None:
            return {}
        if not isinstance(config, dict):
            raise ConversionError("The configuration root must be a YAML mapping")
        LinearAPIToNaveConverter._reject_unknown_keys(
            config,
            {"linear_api_key", "timezone", "filters", "workflow", "network"},
            "configuration",
        )
        return config

    def _load_filters(self) -> Dict[str, Any]:
        raw = self.config.get("filters", {})
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ConversionError("filters must be a YAML mapping")
        self._reject_unknown_keys(
            raw,
            {
                "include_statuses",
                "exclude_statuses",
                "include_teams",
                "created_after",
                "include_archived",
            },
            "filters",
        )

        filters = {
            "include_statuses": self._string_list(
                raw.get("include_statuses", []), "filters.include_statuses"
            ),
            "exclude_statuses": self._string_list(
                raw.get("exclude_statuses", []), "filters.exclude_statuses"
            ),
            "include_teams": self._string_list(
                raw.get("include_teams", []), "filters.include_teams"
            ),
            "created_after": raw.get("created_after") or None,
            "include_archived": raw.get("include_archived", False),
        }

        overlap = set(filters["include_statuses"]) & set(filters["exclude_statuses"])
        if overlap:
            raise ConversionError(
                "Statuses cannot be both included and excluded: "
                + ", ".join(sorted(overlap))
            )
        if filters["created_after"]:
            try:
                date.fromisoformat(str(filters["created_after"]))
            except ValueError as exc:
                raise ConversionError(
                    "filters.created_after must use YYYY-MM-DD"
                ) from exc
            filters["created_after"] = str(filters["created_after"])
        if not isinstance(filters["include_archived"], bool):
            raise ConversionError("filters.include_archived must be true or false")
        return filters

    def _load_workflow_config(self) -> Dict[str, Any]:
        raw = self.config.get("workflow", {})
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ConversionError("workflow must be a YAML mapping")
        self._reject_unknown_keys(
            raw,
            {"blocked_statuses", "state_order", "status_mappings"},
            "workflow",
        )

        status_mappings = raw.get("status_mappings", {})
        if status_mappings is None:
            status_mappings = {}
        if not isinstance(status_mappings, dict) or not all(
            isinstance(source, str) and source and isinstance(target, str) and target
            for source, target in status_mappings.items()
        ):
            raise ConversionError(
                "workflow.status_mappings must map non-empty strings to "
                "non-empty strings"
            )

        resolved_mappings: Dict[str, str] = {}
        for source in status_mappings:
            target = source
            path = set()
            while target in status_mappings:
                if target in path:
                    raise ConversionError(
                        "workflow.status_mappings contains a cycle involving "
                        f"{target!r}"
                    )
                path.add(target)
                target = status_mappings[target]
            resolved_mappings[source] = target

        def normalize(name: str) -> str:
            return resolved_mappings.get(name, name)

        blocked_statuses = [
            normalize(name)
            for name in self._string_list(
                raw.get("blocked_statuses", ["Blocked"]),
                "workflow.blocked_statuses",
            )
        ]
        state_order = [
            normalize(name)
            for name in self._string_list(
                raw.get("state_order", []), "workflow.state_order"
            )
        ]
        if len(set(blocked_statuses)) != len(blocked_statuses):
            raise ConversionError(
                "workflow.blocked_statuses contains duplicate statuses after "
                "normalization"
            )
        if len(set(state_order)) != len(state_order):
            raise ConversionError(
                "workflow.state_order contains duplicate statuses after normalization"
            )
        if set(blocked_statuses) & set(state_order):
            raise ConversionError(
                "Blocked statuses must not also appear in workflow.state_order"
            )
        return {
            "blocked_statuses": blocked_statuses,
            "state_order": state_order,
            "status_mappings": resolved_mappings,
        }

    def _normalize_status(self, name: Any) -> str:
        if not name:
            return ""
        value = str(name)
        return self.workflow_config["status_mappings"].get(value, value)

    def _load_network_config(self) -> Dict[str, float]:
        raw = self.config.get("network", {})
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ConversionError("network must be a YAML mapping")
        self._reject_unknown_keys(
            raw,
            {
                "connect_timeout_seconds",
                "read_timeout_seconds",
                "retries",
                "backoff_factor",
            },
            "network",
        )

        values: Dict[str, float] = {
            "connect_timeout_seconds": raw.get("connect_timeout_seconds", 5),
            "read_timeout_seconds": raw.get("read_timeout_seconds", 60),
            "retries": raw.get("retries", 4),
            "backoff_factor": raw.get("backoff_factor", 0.5),
        }
        for key, value in values.items():
            if not isinstance(value, (int, float)) or value < 0:
                raise ConversionError(f"network.{key} must be a non-negative number")
        if values["connect_timeout_seconds"] == 0:
            raise ConversionError(
                "network.connect_timeout_seconds must be greater than 0"
            )
        if values["read_timeout_seconds"] == 0:
            raise ConversionError("network.read_timeout_seconds must be greater than 0")
        values["retries"] = int(values["retries"])
        return values

    def _load_timezone(self) -> ZoneInfo:
        timezone_name = self.config.get("timezone", "UTC")
        if not isinstance(timezone_name, str) or not timezone_name:
            raise ConversionError("timezone must be an IANA timezone name")
        try:
            return ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ConversionError(f"Unknown timezone: {timezone_name}") from exc

    @staticmethod
    def _string_list(value: Any, field_name: str) -> List[str]:
        if value is None:
            return []
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item for item in value
        ):
            raise ConversionError(f"{field_name} must be a list of non-empty strings")
        return list(value)

    @staticmethod
    def _reject_unknown_keys(
        mapping: Mapping[str, Any], allowed: set, field_name: str
    ) -> None:
        unknown = set(mapping) - allowed
        if unknown:
            raise ConversionError(
                f"Unsupported {field_name} keys: {', '.join(sorted(unknown))}"
            )

    def _build_session(self) -> requests.Session:
        retry = Retry(
            total=int(self.network_config["retries"]),
            connect=int(self.network_config["retries"]),
            read=int(self.network_config["retries"]),
            status=int(self.network_config["retries"]),
            backoff_factor=self.network_config["backoff_factor"],
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"POST"}),
            respect_retry_after_header=True,
        )
        session = requests.Session()
        session.mount("https://", HTTPAdapter(max_retries=retry))
        return session

    def close(self) -> None:
        self.session.close()

    def _log(self, message: str) -> None:
        print(message)
        if self.log_file:
            self.log_file.write(message + "\n")
            self.log_file.flush()

    def _graphql_query(
        self, query: str, variables: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"query": query}
        if variables is not None:
            payload["variables"] = variables

        try:
            response = self.session.post(
                self.api_url,
                json=payload,
                timeout=self.request_timeout,
            )
        except requests.exceptions.RequestException as exc:
            raise LinearAPIError(f"Linear API request failed: {exc}") from exc

        try:
            response_payload = response.json()
        except (requests.exceptions.JSONDecodeError, ValueError) as exc:
            try:
                response.raise_for_status()
            except requests.exceptions.RequestException as status_exc:
                raise LinearAPIError(
                    f"Linear API returned HTTP {response.status_code}"
                ) from status_exc
            raise LinearAPIError("Linear API returned invalid JSON") from exc

        if isinstance(response_payload, dict) and response_payload.get("errors"):
            messages = []
            for error in response_payload["errors"]:
                if isinstance(error, dict):
                    message = str(error.get("message", "Unknown GraphQL error"))
                    extensions = error.get("extensions")
                    code = (
                        extensions.get("code") if isinstance(extensions, dict) else None
                    )
                    messages.append(f"{code}: {message}" if code else message)
                else:
                    messages.append(str(error))
            raise LinearAPIError("Linear GraphQL error: " + "; ".join(messages))

        try:
            response.raise_for_status()
        except requests.exceptions.RequestException as exc:
            raise LinearAPIError(
                f"Linear API returned HTTP {response.status_code}"
            ) from exc

        if not isinstance(response_payload, dict):
            raise LinearAPIError("Linear API response must be a JSON object")
        data = response_payload.get("data")
        if not isinstance(data, dict):
            raise LinearAPIError("Linear API response did not contain data")
        return data

    def check_connection(self) -> None:
        """Verify that the configured credentials can identify a Linear viewer."""
        data = self._graphql_query("query ConnectionCheck { viewer { id } }")
        viewer = data.get("viewer")
        if not isinstance(viewer, dict) or not viewer.get("id"):
            raise LinearAPIError("Linear API response did not identify the viewer")

    def list_teams(self) -> List[Dict[str, str]]:
        """Return every accessible Linear team using cursor pagination."""
        query = """
        query Teams($cursor: String) {
            teams(first: 50, after: $cursor, includeArchived: true) {
                pageInfo { hasNextPage endCursor }
                nodes { id name key }
            }
        }
        """
        teams: List[Dict[str, str]] = []
        cursor: Optional[str] = None
        seen_cursors = set()
        while True:
            data = self._graphql_query(query, {"cursor": cursor})
            connection = self._required_connection(data, "teams")
            for team in connection["nodes"]:
                if not isinstance(team, dict) or not all(
                    team.get(field) for field in ("id", "name", "key")
                ):
                    raise LinearAPIError("Linear returned an invalid team")
                teams.append(
                    {
                        "id": str(team["id"]),
                        "name": str(team["name"]),
                        "key": str(team["key"]),
                    }
                )
            page_info = connection["pageInfo"]
            if not page_info.get("hasNextPage"):
                break
            cursor = self._next_cursor(page_info, seen_cursors, "teams")
        return sorted(teams, key=lambda team: (team["name"].casefold(), team["key"]))

    def _api_filter(self, team_filter: Optional[str]) -> Dict[str, Any]:
        team_names = [team_filter] if team_filter else self.filters["include_teams"]
        issue_filter: Dict[str, Any] = {}
        if team_names:
            issue_filter["team"] = {"name": {"in": team_names}}

        status_comparator: Dict[str, Any] = {}
        if self.filters["include_statuses"]:
            status_comparator["in"] = self.filters["include_statuses"]
        if self.filters["exclude_statuses"]:
            status_comparator["nin"] = self.filters["exclude_statuses"]
        if status_comparator:
            issue_filter["state"] = {"name": status_comparator}

        if self.filters["created_after"]:
            issue_filter["createdAt"] = {"gt": self.filters["created_after"]}
        return issue_filter

    def _matches_local_filters(
        self, issue: Mapping[str, Any], team_filter: Optional[str]
    ) -> bool:
        team = issue.get("team") or {}
        state = issue.get("state") or {}
        team_name = team.get("name")
        state_name = state.get("name")
        team_names = [team_filter] if team_filter else self.filters["include_teams"]

        if team_names and team_name not in team_names:
            return False
        if (
            self.filters["include_statuses"]
            and state_name not in self.filters["include_statuses"]
        ):
            return False
        if state_name in self.filters["exclude_statuses"]:
            return False
        if self.filters["created_after"]:
            created_at = self._parse_datetime(issue.get("createdAt"), "createdAt")
            if created_at is None:
                return False
            if created_at.date() <= date.fromisoformat(self.filters["created_after"]):
                return False
        return True

    def fetch_issues(self, team_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch every matching issue, label, and history page from Linear."""
        self._log("Fetching issues from Linear API...")
        query = f"""
        query Issues($cursor: String, $filter: IssueFilter, $includeArchived: Boolean!) {{
            issues(
                first: {ISSUE_PAGE_SIZE}
                after: $cursor
                filter: $filter
                includeArchived: $includeArchived
            ) {{
                pageInfo {{ hasNextPage endCursor }}
                nodes {{
                    id
                    identifier
                    title
                    createdAt
                    updatedAt
                    startedAt
                    completedAt
                    canceledAt
                    dueDate
                    url
                    priority
                    state {{ id name type position }}
                    team {{ id name }}
                    assignee {{ name }}
                    labels(first: {NESTED_PAGE_SIZE}) {{
                        pageInfo {{ hasNextPage endCursor }}
                        nodes {{ name }}
                    }}
                    history(first: {NESTED_PAGE_SIZE}) {{
                        pageInfo {{ hasNextPage endCursor }}
                        nodes {{
                            createdAt
                            fromState {{ id name type position }}
                            toState {{ id name type position }}
                        }}
                    }}
                }}
            }}
        }}
        """

        all_issues: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        seen_cursors = set()
        page = 0
        issue_filter = self._api_filter(team_filter)

        while True:
            page += 1
            self._log(f"  Fetching issue page {page}...")
            data = self._graphql_query(
                query,
                {
                    "cursor": cursor,
                    "filter": issue_filter or None,
                    "includeArchived": self.filters["include_archived"],
                },
            )
            connection = self._required_connection(data, "issues")
            nodes = connection["nodes"]
            for issue in nodes:
                if not isinstance(issue, dict):
                    raise LinearAPIError("Linear returned an invalid issue node")
                if not issue.get("id") or not issue.get("identifier"):
                    raise LinearAPIError("Linear returned an issue without an ID")
                if self._matches_local_filters(issue, team_filter):
                    self._complete_issue_connections(issue)
                    all_issues.append(issue)

            page_info = connection["pageInfo"]
            if not page_info.get("hasNextPage"):
                break
            cursor = self._next_cursor(page_info, seen_cursors, "issues")

        identifiers = [issue.get("identifier") for issue in all_issues]
        if any(not identifier for identifier in identifiers):
            raise LinearAPIError("Linear returned an issue without an identifier")
        if len(set(identifiers)) != len(identifiers):
            raise LinearAPIError("Linear returned duplicate issue identifiers")

        self.stats["fetched"] = len(all_issues)
        self._log(f"Fetched {len(all_issues)} complete issues from Linear API")
        return all_issues

    def _complete_issue_connections(self, issue: Dict[str, Any]) -> None:
        history = self._required_connection(issue, "history")
        if history["pageInfo"].get("hasNextPage"):
            history["nodes"].extend(
                self._fetch_remaining_history(str(issue.get("id")), history["pageInfo"])
            )

        labels = self._required_connection(issue, "labels")
        if labels["pageInfo"].get("hasNextPage"):
            labels["nodes"].extend(
                self._fetch_remaining_labels(str(issue.get("id")), labels["pageInfo"])
            )

    def _fetch_remaining_history(
        self, issue_id: str, page_info: Mapping[str, Any]
    ) -> List[Dict[str, Any]]:
        query = f"""
        query IssueHistory($issueId: String!, $cursor: String) {{
            issue(id: $issueId) {{
                history(first: {DETAIL_PAGE_SIZE}, after: $cursor) {{
                    pageInfo {{ hasNextPage endCursor }}
                    nodes {{
                        createdAt
                        fromState {{ id name type position }}
                        toState {{ id name type position }}
                    }}
                }}
            }}
        }}
        """
        return self._fetch_remaining_issue_connection(
            issue_id, "history", query, page_info, "history_pages"
        )

    def _fetch_remaining_labels(
        self, issue_id: str, page_info: Mapping[str, Any]
    ) -> List[Dict[str, Any]]:
        query = f"""
        query IssueLabels($issueId: String!, $cursor: String) {{
            issue(id: $issueId) {{
                labels(first: {DETAIL_PAGE_SIZE}, after: $cursor) {{
                    pageInfo {{ hasNextPage endCursor }}
                    nodes {{ name }}
                }}
            }}
        }}
        """
        return self._fetch_remaining_issue_connection(
            issue_id, "labels", query, page_info, "label_pages"
        )

    def _fetch_remaining_issue_connection(
        self,
        issue_id: str,
        connection_name: str,
        query: str,
        initial_page_info: Mapping[str, Any],
        stats_key: str,
    ) -> List[Dict[str, Any]]:
        nodes: List[Dict[str, Any]] = []
        page_info = dict(initial_page_info)
        cursor: Optional[str] = None
        seen_cursors = set()

        while page_info.get("hasNextPage"):
            cursor = self._next_cursor(
                page_info, seen_cursors, f"issue {issue_id} {connection_name}"
            )
            data = self._graphql_query(query, {"issueId": issue_id, "cursor": cursor})
            issue = data.get("issue")
            if not isinstance(issue, dict):
                raise LinearAPIError(f"Linear issue not found: {issue_id}")
            connection = self._required_connection(issue, connection_name)
            nodes.extend(connection["nodes"])
            page_info = connection["pageInfo"]
            self.stats[stats_key] += 1
        return nodes

    def fetch_workflow_states(
        self, issues: Sequence[Mapping[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Fetch complete, team-specific workflow definitions for matched issues."""
        teams: Dict[str, str] = {}
        for issue in issues:
            team = issue.get("team") or {}
            team_id = team.get("id")
            if not team_id:
                raise LinearAPIError(
                    f"Issue {issue.get('identifier')} does not have a team"
                )
            teams[str(team_id)] = str(team.get("name") or team_id)

        query = """
        query TeamWorkflowStates($teamId: String!, $cursor: String) {
            team(id: $teamId) {
                states(first: 100, after: $cursor) {
                    pageInfo { hasNextPage endCursor }
                    nodes { id name type position }
                }
            }
        }
        """
        workflow_states: List[Dict[str, Any]] = []
        for team_id, team_name in sorted(teams.items(), key=lambda item: item[1]):
            cursor: Optional[str] = None
            seen_cursors = set()
            while True:
                data = self._graphql_query(query, {"teamId": team_id, "cursor": cursor})
                team = data.get("team")
                if not isinstance(team, dict):
                    raise LinearAPIError(f"Linear team not found: {team_name}")
                connection = self._required_connection(team, "states")
                for state in connection["nodes"]:
                    if not isinstance(state, dict):
                        raise LinearAPIError(
                            f"Linear returned an invalid state for {team_name}"
                        )
                    state_copy = dict(state)
                    state_copy["team_id"] = team_id
                    state_copy["team_name"] = team_name
                    workflow_states.append(state_copy)
                page_info = connection["pageInfo"]
                if not page_info.get("hasNextPage"):
                    break
                cursor = self._next_cursor(
                    page_info, seen_cursors, f"team {team_name} states"
                )
        return workflow_states

    @staticmethod
    def _required_connection(parent: Mapping[str, Any], name: str) -> Dict[str, Any]:
        connection = parent.get(name)
        if not isinstance(connection, dict):
            raise LinearAPIError(f"Linear response omitted {name}")
        if not isinstance(connection.get("nodes"), list):
            raise LinearAPIError(f"Linear response omitted {name}.nodes")
        if not isinstance(connection.get("pageInfo"), dict):
            raise LinearAPIError(f"Linear response omitted {name}.pageInfo")
        return connection

    @staticmethod
    def _next_cursor(
        page_info: Mapping[str, Any], seen_cursors: set, context: str
    ) -> str:
        cursor = page_info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            raise LinearAPIError(
                f"Linear reported another {context} page without a cursor"
            )
        if cursor in seen_cursors:
            raise LinearAPIError(f"Linear repeated the {context} cursor")
        seen_cursors.add(cursor)
        return cursor

    def _parse_datetime(self, value: Any, field_name: str) -> Optional[datetime]:
        if value in (None, ""):
            return None
        if isinstance(value, datetime):
            return value
        if not isinstance(value, str):
            raise ConversionError(f"{field_name} must be an ISO-8601 string")
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ConversionError(
                f"Invalid Linear date in {field_name}: {value}"
            ) from exc

    @staticmethod
    def _sort_datetime(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _format_nave_date(self, value: Optional[datetime]) -> str:
        if value is None:
            return ""
        if value.tzinfo is not None:
            value = value.astimezone(self.output_timezone)
        return value.strftime(NAVE_DATE_FORMAT)

    def _status_events(self, issue: Mapping[str, Any]) -> List[Tuple[str, datetime]]:
        created_at = self._parse_datetime(issue.get("createdAt"), "createdAt")
        if created_at is None:
            raise ConversionError(
                f"Issue {issue.get('identifier')} is missing createdAt"
            )

        history = self._required_connection(issue, "history")["nodes"]
        transitions: List[Tuple[datetime, str, str]] = []
        for entry in history:
            if not isinstance(entry, dict):
                raise LinearAPIError("Linear returned an invalid history entry")
            from_state = entry.get("fromState") or {}
            to_state = entry.get("toState") or {}
            if not to_state.get("name"):
                continue
            from_name = self._normalize_status(from_state.get("name"))
            to_name = self._normalize_status(to_state.get("name"))
            if from_name == to_name:
                continue
            changed_at = self._parse_datetime(
                entry.get("createdAt"), "history.createdAt"
            )
            if changed_at is None:
                raise ConversionError("A Linear status transition is missing createdAt")
            transitions.append((changed_at, from_name, to_name))
        transitions.sort(key=lambda item: self._sort_datetime(item[0]))

        current_state = issue.get("state") or {}
        current_name = self._normalize_status(current_state.get("name"))
        events: List[Tuple[str, datetime]] = []

        initial_state = next(
            (from_name for _, from_name, _ in transitions if from_name),
            None,
        )
        if initial_state:
            events.append((initial_state, created_at))
        elif current_name:
            events.append(
                (
                    current_name,
                    self._fallback_current_state_date(issue, current_state, False),
                )
            )

        for changed_at, _, to_name in transitions:
            events.append((to_name, changed_at))

        if current_name and (not events or events[-1][0] != current_name):
            fallback = self._fallback_current_state_date(issue, current_state, True)
            if events and self._sort_datetime(fallback) < self._sort_datetime(
                events[-1][1]
            ):
                fallback = events[-1][1]
            events.append((current_name, fallback))

        deduplicated: List[Tuple[str, datetime]] = []
        for event in events:
            if deduplicated and deduplicated[-1][0] == event[0]:
                continue
            deduplicated.append(event)
        return deduplicated

    def _fallback_current_state_date(
        self,
        issue: Mapping[str, Any],
        state: Mapping[str, Any],
        prefer_updated: bool,
    ) -> datetime:
        state_type = state.get("type")
        candidates: List[Tuple[str, Any]] = []
        if state_type == "completed":
            candidates.append(("completedAt", issue.get("completedAt")))
        elif state_type == "canceled":
            candidates.append(("canceledAt", issue.get("canceledAt")))
        elif prefer_updated:
            candidates.append(("updatedAt", issue.get("updatedAt")))
        elif state_type == "started":
            candidates.append(("startedAt", issue.get("startedAt")))
        else:
            candidates.append(("createdAt", issue.get("createdAt")))

        candidates.extend(
            [
                ("updatedAt", issue.get("updatedAt")),
                ("startedAt", issue.get("startedAt")),
                ("createdAt", issue.get("createdAt")),
            ]
        )
        for field_name, raw_value in candidates:
            parsed = self._parse_datetime(raw_value, field_name)
            if parsed is not None:
                return parsed
        raise ConversionError(
            f"Issue {issue.get('identifier')} has no usable status date"
        )

    def _discover_workflow_order(
        self,
        issues: Sequence[Mapping[str, Any]],
        workflow_states: Sequence[Mapping[str, Any]],
    ) -> List[str]:
        blocked = set(self.workflow_config["blocked_statuses"])
        metadata: List[Dict[str, Any]] = []
        observed_names = set()

        for state in workflow_states:
            if not isinstance(state, dict) or not state.get("name"):
                continue
            record = dict(state)
            record["name"] = self._normalize_status(record["name"])
            metadata.append(record)

        for issue in issues:
            team = issue.get("team") or {}
            team_id = str(team.get("id") or "")
            team_name = str(team.get("name") or team_id)
            states: List[Mapping[str, Any]] = []
            current_state = issue.get("state")
            if isinstance(current_state, dict):
                states.append(current_state)
            for entry in self._required_connection(issue, "history")["nodes"]:
                if not isinstance(entry, dict):
                    continue
                for key in ("fromState", "toState"):
                    state = entry.get(key)
                    if isinstance(state, dict):
                        states.append(state)
            for state in states:
                if state.get("name"):
                    record = dict(state)
                    record["name"] = self._normalize_status(record["name"])
                    record["team_id"] = team_id
                    record["team_name"] = team_name
                    metadata.append(record)
                    if record["name"] not in blocked:
                        observed_names.add(record["name"])

        metadata = [
            state
            for state in metadata
            if state.get("name") and state.get("name") not in blocked
        ]
        known_names = {str(state["name"]) for state in metadata}
        if not observed_names:
            raise ConversionError(
                "No workflow statuses were observed in matched issues"
            )
        for name in observed_names:
            self._validate_workflow_header(name)

        configured_order = self.workflow_config["state_order"]
        if configured_order:
            configured = set(configured_order)
            missing = observed_names - configured
            unknown = configured - known_names
            if missing or unknown:
                details = []
                if missing:
                    details.append("missing " + ", ".join(sorted(missing)))
                if unknown:
                    details.append("unknown " + ", ".join(sorted(unknown)))
                raise ConversionError(
                    "workflow.state_order must include every observed status and only "
                    "known statuses (" + "; ".join(details) + ")"
                )
            return [name for name in configured_order if name in observed_names]

        metadata = [state for state in metadata if str(state["name"]) in observed_names]
        names = set(observed_names)

        types_by_name: Dict[str, set] = defaultdict(set)
        per_team: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
        sort_values: Dict[str, List[Tuple[int, float]]] = defaultdict(list)
        for state in metadata:
            name = str(state["name"])
            state_type = str(state.get("type") or "unknown")
            team_id = str(state.get("team_id") or state.get("team_name") or "unknown")
            types_by_name[name].add(state_type)
            position = self._state_position(state.get("position"))
            rank = STATE_TYPE_ORDER.get(state_type, 99)
            sort_values[name].append((rank, position))
            existing = per_team[team_id].get(name)
            candidate = {
                "name": name,
                "type": state_type,
                "position": position,
            }
            if existing is None or (rank, position, name) < (
                STATE_TYPE_ORDER.get(str(existing.get("type")), 99),
                self._state_position(existing.get("position")),
                name,
            ):
                per_team[team_id][name] = candidate

        conflicts = {
            name: state_types
            for name, state_types in types_by_name.items()
            if len(state_types) > 1
        }
        if conflicts:
            formatted = "; ".join(
                f"{name}: {', '.join(sorted(state_types))}"
                for name, state_types in sorted(conflicts.items())
            )
            raise ConversionError(
                "Teams assign different workflow types to the same status name. "
                f"Set workflow.state_order explicitly. Conflicts: {formatted}"
            )

        graph: Dict[str, set] = {name: set() for name in names}
        indegree = {name: 0 for name in names}
        for team_states in per_team.values():
            ordered = sorted(
                team_states.values(),
                key=lambda state: (
                    STATE_TYPE_ORDER.get(str(state.get("type")), 99),
                    self._state_position(state.get("position")),
                    str(state.get("name")),
                ),
            )
            for previous, following in zip(ordered, ordered[1:]):
                source = str(previous["name"])
                target = str(following["name"])
                if source != target and target not in graph[source]:
                    graph[source].add(target)
                    indegree[target] += 1

        def base_key(name: str) -> Tuple[float, float, str]:
            values = sort_values[name]
            return (
                sum(rank for rank, _ in values) / len(values),
                sum(position for _, position in values) / len(values),
                name.casefold(),
            )

        ready = [
            (base_key(name), name) for name, degree in indegree.items() if degree == 0
        ]
        heapq.heapify(ready)
        ordered_names: List[str] = []
        while ready:
            _, name = heapq.heappop(ready)
            ordered_names.append(name)
            for following in sorted(graph[name], key=base_key):
                indegree[following] -= 1
                if indegree[following] == 0:
                    heapq.heappush(ready, (base_key(following), following))

        if len(ordered_names) != len(names):
            cyclic = sorted(name for name, degree in indegree.items() if degree > 0)
            raise ConversionError(
                "Team workflows have conflicting status orders. Filter to one team or "
                "set workflow.state_order explicitly. Conflicts: " + ", ".join(cyclic)
            )
        return ordered_names

    @staticmethod
    def _state_position(value: Any) -> float:
        if isinstance(value, (int, float)):
            return float(value)
        return float("inf")

    @staticmethod
    def _validate_workflow_header(name: str) -> None:
        if name in RESERVED_NAVE_COLUMNS:
            raise ConversionError(
                f"Linear status conflicts with a reserved Nave column: {name}"
            )
        if any(character in name for character in ("\r", "\n", "\x00")):
            raise ConversionError(
                f"Linear status contains characters Nave cannot import: {name!r}"
            )

    def _flatten_status_events(
        self,
        events: Sequence[Tuple[str, datetime]],
        workflow_order: Sequence[str],
    ) -> Tuple[Dict[str, datetime], List[Tuple[datetime, Optional[datetime]]]]:
        index = {status: position for position, status in enumerate(workflow_order)}
        blocked = set(self.workflow_config["blocked_statuses"])
        timeline: Dict[str, datetime] = {}
        blocked_ranges: List[Tuple[datetime, Optional[datetime]]] = []
        open_block: Optional[datetime] = None
        logical_state: Optional[str] = None

        for state_name, entered_at in events:
            if state_name in blocked:
                if open_block is None:
                    open_block = entered_at
                continue

            if state_name not in index:
                raise ConversionError(
                    f"Status {state_name!r} is missing from the Nave workflow"
                )

            resumed_same_state = False
            if open_block is not None:
                blocked_ranges.append((open_block, entered_at))
                open_block = None
                resumed_same_state = state_name == logical_state
            if resumed_same_state:
                continue

            state_index = index[state_name]
            for existing in list(timeline):
                if index[existing] >= state_index:
                    del timeline[existing]
            timeline[state_name] = entered_at
            logical_state = state_name

        if open_block is not None:
            blocked_ranges.append((open_block, None))
        return timeline, blocked_ranges

    def _format_blocked_ranges(
        self, ranges: Sequence[Tuple[datetime, Optional[datetime]]]
    ) -> str:
        formatted = []
        for start, end in ranges:
            start_date = self._format_nave_date(start)
            if end is None:
                formatted.append(start_date)
            else:
                formatted.append(f"{start_date}-{self._format_nave_date(end)}")
        return f"[{' | '.join(formatted)}]" if formatted else ""

    def _issue_to_row(
        self, issue: Mapping[str, Any], workflow_order: Sequence[str]
    ) -> Dict[str, str]:
        events = self._status_events(issue)
        timeline, blocked_ranges = self._flatten_status_events(events, workflow_order)
        row: Dict[str, str] = {
            "Id": str(issue.get("identifier") or ""),
            "Name": str(issue.get("title") or ""),
        }
        for status in workflow_order:
            row[status] = self._format_nave_date(timeline.get(status))

        due_date = self._parse_datetime(issue.get("dueDate"), "dueDate")
        row["Blocked Date Range"] = self._format_blocked_ranges(blocked_ranges)
        row["Due Date"] = self._format_nave_date(due_date)
        row["Task URL"] = str(issue.get("url") or "")

        team = issue.get("team") or {}
        state = issue.get("state") or {}
        assignee = issue.get("assignee") or {}
        row["Team"] = str(team.get("name") or "")
        row["Current Status"] = self._normalize_status(state.get("name"))

        labels = self._required_connection(issue, "labels")["nodes"]
        label_names = []
        for label in labels:
            if not isinstance(label, dict) or not label.get("name"):
                raise ConversionError(f"Issue {row['Id']} contains an invalid label")
            label_name = str(label["name"])
            if any(character in label_name for character in "[]|"):
                raise ConversionError(
                    f"Label {label_name!r} contains a Nave multi-value delimiter"
                )
            label_names.append(label_name)
        row["Labels"] = f"[{'|'.join(label_names)}]" if label_names else ""

        priority_map = {
            0: "No priority",
            1: "Urgent",
            2: "High",
            3: "Medium",
            4: "Low",
        }
        row["Priority"] = priority_map.get(issue.get("priority"), "")
        row["Assignee"] = str(assignee.get("name") or "")
        return row

    def _validate_rows(
        self, rows: Sequence[Mapping[str, str]], workflow_order: Sequence[str]
    ) -> None:
        if not rows:
            raise ConversionError("No issues matched the configured filters")

        identifiers = [row.get("Id", "") for row in rows]
        if any(not identifier for identifier in identifiers):
            raise ConversionError("Nave requires a non-empty Id for every row")
        if len(set(identifiers)) != len(identifiers):
            raise ConversionError("Nave requires every Id to be unique")

        for row in rows:
            previous_date: Optional[datetime] = None
            rightmost_status: Optional[str] = None
            for status in workflow_order:
                raw_date = row.get(status, "")
                if not raw_date:
                    continue
                try:
                    parsed = datetime.strptime(raw_date, NAVE_DATE_FORMAT)
                except ValueError as exc:
                    raise ConversionError(
                        f"Issue {row['Id']} has an invalid {status} date: {raw_date}"
                    ) from exc
                if previous_date and parsed < previous_date:
                    raise ConversionError(
                        f"Issue {row['Id']} has non-chronological workflow dates"
                    )
                previous_date = parsed
                rightmost_status = status

            current_status = row.get("Current Status")
            if current_status in workflow_order and rightmost_status != current_status:
                raise ConversionError(
                    f"Issue {row['Id']} ends in {rightmost_status}, not its current "
                    f"Linear status {current_status}"
                )
            due_date = row.get("Due Date")
            if due_date:
                try:
                    datetime.strptime(due_date, NAVE_DATE_FORMAT)
                except ValueError as exc:
                    raise ConversionError(
                        f"Issue {row['Id']} has an invalid due date: {due_date}"
                    ) from exc

    def _output_paths(self, output_file: str) -> Tuple[Path, Path]:
        output_path = Path(output_file).expanduser().resolve()
        if output_path.suffix.lower() != ".csv":
            raise ConversionError("The output filename must end in .csv")
        if not output_path.parent.exists():
            raise ConversionError(
                f"Output directory does not exist: {output_path.parent}"
            )
        log_path = output_path.with_name(f"{output_path.stem}_log.md")
        if output_path == log_path:
            raise ConversionError("Output and log paths must be different")
        return output_path, log_path

    def _write_csv_atomically(
        self,
        output_path: Path,
        rows: Sequence[Mapping[str, str]],
        fieldnames: Sequence[str],
    ) -> None:
        temporary_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="",
                dir=output_path.parent,
                prefix=f".{output_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as output:
                temporary_path = Path(output.name)
                writer = csv.DictWriter(output, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(rows)
                output.flush()
                os.fsync(output.fileno())

            if temporary_path.stat().st_size > NAVE_MAX_FILE_SIZE:
                raise ConversionError("Generated CSV exceeds Nave's 32 MB upload limit")
            os.replace(temporary_path, output_path)
            temporary_path = None
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    @staticmethod
    def _csv_size(rows: Sequence[Mapping[str, str]], fieldnames: Sequence[str]) -> int:
        output = StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
        return len(output.getvalue().encode("utf-8"))

    def _compare_existing_output(
        self, output_path: Path, rows: Sequence[Mapping[str, str]]
    ) -> Dict[str, Any]:
        summary: Dict[str, Any] = {
            "baseline": False,
            "new": len(rows),
            "removed": 0,
            "changed": 0,
            "unchanged": 0,
        }
        if not output_path.exists():
            return summary

        try:
            with output_path.open(newline="", encoding="utf-8") as source:
                reader = csv.DictReader(source)
                if not reader.fieldnames or "Id" not in reader.fieldnames:
                    self._log(
                        "Previous export comparison skipped: existing CSV has no Id "
                        "column"
                    )
                    return summary
                previous_rows = list(reader)
        except (OSError, csv.Error, UnicodeError) as exc:
            self._log(f"Previous export comparison skipped: {exc}")
            return summary

        previous: Dict[str, Dict[str, str]] = {}
        for row in previous_rows:
            identifier = row.get("Id")
            if not identifier or identifier in previous:
                self._log(
                    "Previous export comparison skipped: existing CSV has blank or "
                    "duplicate IDs"
                )
                return summary
            previous[identifier] = {
                str(key): str(value or "")
                for key, value in row.items()
                if key is not None
            }

        current = {
            str(row["Id"]): {str(key): str(value or "") for key, value in row.items()}
            for row in rows
        }
        previous_ids = set(previous)
        current_ids = set(current)
        common_ids = previous_ids & current_ids
        summary.update(
            {
                "baseline": True,
                "new": len(current_ids - previous_ids),
                "removed": len(previous_ids - current_ids),
                "changed": sum(
                    1
                    for identifier in common_ids
                    if current[identifier] != previous[identifier]
                ),
                "unchanged": sum(
                    1
                    for identifier in common_ids
                    if current[identifier] == previous[identifier]
                ),
            }
        )
        return summary

    def convert(
        self,
        output_file: str,
        team_filter: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Create a complete, validated Nave CSV or fail without replacing it."""
        output_path, log_path = self._output_paths(output_file)
        self.stats.update(
            {"fetched": 0, "written": 0, "history_pages": 0, "label_pages": 0}
        )
        if not dry_run:
            self.log_file = open(log_path, "w", encoding="utf-8")
        try:
            self._log(
                "# Linear to Nave Dry Run\n"
                if dry_run
                else "# Linear to Nave Conversion Log\n"
            )
            self._log(f"**Output file:** `{output_path}`")
            if not dry_run:
                self._log(f"**Log file:** `{log_path}`")
            self._log(f"**Timestamp:** {datetime.now().astimezone().isoformat()}\n")

            issues = self.fetch_issues(team_filter)
            if not issues:
                raise ConversionError("No issues matched the configured filters")
            workflow_states = self.fetch_workflow_states(issues)
            workflow_order = self._discover_workflow_order(issues, workflow_states)
            self._log("Workflow order: " + " -> ".join(workflow_order))

            rows = [self._issue_to_row(issue, workflow_order) for issue in issues]
            self._validate_rows(rows, workflow_order)
            fieldnames = [
                "Id",
                "Name",
                *workflow_order,
                "Blocked Date Range",
                "Due Date",
                "Task URL",
                "Team",
                "Current Status",
                "Labels",
                "Priority",
                "Assignee",
            ]
            csv_size = self._csv_size(rows, fieldnames)
            if csv_size > NAVE_MAX_FILE_SIZE:
                raise ConversionError("Generated CSV exceeds Nave's 32 MB upload limit")

            change_summary = self._compare_existing_output(output_path, rows)
            self._print_change_summary(change_summary)
            if not dry_run:
                self._write_csv_atomically(output_path, rows, fieldnames)
                self.stats["written"] = len(rows)
            self._print_stats(workflow_order, rows, dry_run)
            if dry_run:
                self._log("\nDry run complete; no CSV or log files were written")
            else:
                self._log(f"\nConversion complete: {output_path}")
            return change_summary
        except Exception as exc:
            self._log(f"\nERROR: {exc}")
            raise
        finally:
            if self.log_file is not None:
                self._log(f"\nLog saved to: {log_path}")
                self.log_file.close()
                self.log_file = None

    def _print_change_summary(self, summary: Mapping[str, Any]) -> None:
        self._log("\nChanges from previous export")
        if not summary["baseline"]:
            self._log("  No usable previous export was found")
        self._log(f"  New: {summary['new']}")
        self._log(f"  Removed: {summary['removed']}")
        self._log(f"  Changed: {summary['changed']}")
        self._log(f"  Unchanged: {summary['unchanged']}")

    def _print_stats(
        self,
        workflow_order: Sequence[str],
        rows: Sequence[Mapping[str, str]],
        dry_run: bool = False,
    ) -> None:
        self._log("\nConversion statistics")
        self._log(f"  Complete issues fetched: {self.stats['fetched']}")
        if dry_run:
            self._log(f"  Rows validated: {len(rows)}")
        else:
            self._log(f"  Rows written: {self.stats['written']}")
        self._log(f"  Additional history pages: {self.stats['history_pages']}")
        self._log(f"  Additional label pages: {self.stats['label_pages']}")
        self._log("\nWorkflow stage population")
        for status in workflow_order:
            count = sum(1 for row in rows if row.get(status))
            self._log(f"  {status}: {count}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch Linear issues and create a Nave-compatible CSV",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python linear_api_to_nave.py nave_output.csv
  python linear_api_to_nave.py nave_output.csv --dry-run
  python linear_api_to_nave.py --validate-config
  python linear_api_to_nave.py --check-connection
  python linear_api_to_nave.py --list-teams
  python linear_api_to_nave.py nave_output.csv --config my-config.yaml
  python linear_api_to_nave.py nave_output.csv --team "Client Applications"
        """,
    )
    parser.add_argument(
        "output", nargs="?", help="Output Nave CSV file (must end in .csv)"
    )
    parser.add_argument(
        "-c",
        "--config",
        default="config.yaml",
        help="Configuration file path (default: config.yaml)",
    )
    parser.add_argument(
        "-t", "--team", help="Export only issues from this exact Linear team name"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--validate-config",
        action="store_true",
        help="Validate configuration without contacting Linear",
    )
    mode.add_argument(
        "--check-connection",
        action="store_true",
        help="Verify the configured Linear API credentials",
    )
    mode.add_argument(
        "--list-teams",
        action="store_true",
        help="List all accessible Linear teams",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and validate without writing the CSV or log",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.output and not (
        args.validate_config or args.check_connection or args.list_teams
    ):
        parser.error("output is required unless using an inspection command")
    if args.team and (args.validate_config or args.check_connection or args.list_teams):
        parser.error("--team can only be used for an export or dry run")

    converter: Optional[LinearAPIToNaveConverter] = None
    try:
        converter = LinearAPIToNaveConverter(args.config)
        if args.validate_config:
            print("Configuration is valid")
        elif args.check_connection:
            converter.check_connection()
            print("Linear connection is valid")
        elif args.list_teams:
            teams = converter.list_teams()
            if not teams:
                print("No accessible Linear teams found")
            else:
                for team in teams:
                    print(f"{team['key']}\t{team['name']}")
        else:
            converter.convert(args.output, args.team, dry_run=args.dry_run)
        return 0
    except ConversionError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Error: interrupted", file=sys.stderr)
        return 130
    finally:
        if converter is not None:
            converter.close()


if __name__ == "__main__":
    sys.exit(main())
