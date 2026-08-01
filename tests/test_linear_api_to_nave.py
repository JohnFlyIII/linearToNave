import csv
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from itertools import product
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from linear_api_to_nave import (
    ConversionError,
    LinearAPIError,
    LinearAPIToNaveConverter,
    build_parser,
)


def connection(nodes, has_next=False, cursor=None):
    return {
        "nodes": nodes,
        "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
    }


def state(name, state_type, position):
    return {
        "id": f"state-{name}",
        "name": name,
        "type": state_type,
        "position": position,
    }


def issue_fixture(
    *,
    identifier="ENG-1",
    current_state=None,
    history=None,
    labels=None,
    team_id="team-1",
    team_name="Engineering",
):
    return {
        "id": f"issue-{identifier}",
        "identifier": identifier,
        "title": "Ship the change",
        "createdAt": "2026-01-01T15:00:00Z",
        "updatedAt": "2026-01-05T15:00:00Z",
        "startedAt": "2026-01-02T15:00:00Z",
        "completedAt": "2026-01-05T15:00:00Z",
        "canceledAt": None,
        "dueDate": "2026-01-10",
        "url": "https://linear.app/example/issue/ENG-1",
        "priority": 2,
        "state": current_state or state("Done", "completed", 1),
        "team": {"id": team_id, "name": team_name},
        "assignee": {"name": "Ada"},
        "labels": connection(labels or [{"name": "Product"}, {"name": "Bug"}]),
        "history": connection(history or []),
    }


def history_entry(changed_at, from_state, to_state):
    return {
        "createdAt": changed_at,
        "fromState": from_state,
        "toState": to_state,
    }


def bare_converter():
    converter = object.__new__(LinearAPIToNaveConverter)
    converter.output_timezone = ZoneInfo("America/Chicago")
    converter.workflow_config = {
        "blocked_statuses": ["Blocked"],
        "state_order": [],
        "status_mappings": {},
    }
    converter.filters = {
        "include_statuses": [],
        "exclude_statuses": [],
        "include_teams": [],
        "created_after": None,
        "include_archived": False,
    }
    converter.stats = {
        "fetched": 0,
        "written": 0,
        "history_pages": 0,
        "label_pages": 0,
    }
    converter.log_file = None
    return converter


class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.converter = bare_converter()
        self.todo = state("Todo", "unstarted", 1)
        self.progress = state("In Progress", "started", 1)
        self.blocked = state("Blocked", "started", 2)
        self.done = state("Done", "completed", 1)

    def test_initial_from_state_receives_created_date(self):
        issue = issue_fixture(
            current_state=self.progress,
            history=[history_entry("2026-01-02T15:00:00Z", self.todo, self.progress)],
        )

        events = self.converter._status_events(issue)

        self.assertEqual([event[0] for event in events], ["Todo", "In Progress"])
        self.assertEqual(events[0][1].isoformat(), "2026-01-01T15:00:00+00:00")

    def test_reopen_keeps_item_and_ends_in_current_state(self):
        events = [
            ("Todo", datetime.fromisoformat("2026-01-01T15:00:00+00:00")),
            (
                "In Progress",
                datetime.fromisoformat("2026-01-02T15:00:00+00:00"),
            ),
            ("Done", datetime.fromisoformat("2026-01-03T15:00:00+00:00")),
            (
                "In Progress",
                datetime.fromisoformat("2026-01-04T15:00:00+00:00"),
            ),
        ]

        timeline, blocked_ranges = self.converter._flatten_status_events(
            events, ["Todo", "In Progress", "Done"]
        )

        self.assertEqual(set(timeline), {"Todo", "In Progress"})
        self.assertEqual(
            timeline["In Progress"].isoformat(), "2026-01-04T15:00:00+00:00"
        )
        self.assertEqual(blocked_ranges, [])

    def test_blocked_state_becomes_range_without_resetting_active_state(self):
        events = [
            (
                "In Progress",
                datetime.fromisoformat("2026-01-01T15:00:00+00:00"),
            ),
            ("Blocked", datetime.fromisoformat("2026-01-02T15:00:00+00:00")),
            (
                "In Progress",
                datetime.fromisoformat("2026-01-03T15:00:00+00:00"),
            ),
            ("Done", datetime.fromisoformat("2026-01-04T15:00:00+00:00")),
        ]

        timeline, blocked_ranges = self.converter._flatten_status_events(
            events, ["In Progress", "Done"]
        )

        self.assertEqual(
            timeline["In Progress"].isoformat(), "2026-01-01T15:00:00+00:00"
        )
        self.assertEqual(
            self.converter._format_blocked_ranges(blocked_ranges),
            "[02/01/2026-03/01/2026]",
        )

    def test_open_block_uses_single_date_sample_form(self):
        events = [
            (
                "In Progress",
                datetime.fromisoformat("2026-01-01T15:00:00+00:00"),
            ),
            ("Blocked", datetime.fromisoformat("2026-01-02T15:00:00+00:00")),
        ]
        _, blocked_ranges = self.converter._flatten_status_events(
            events, ["In Progress", "Done"]
        )
        self.assertEqual(
            self.converter._format_blocked_ranges(blocked_ranges), "[02/01/2026]"
        )

    def test_canceled_state_uses_canceled_at(self):
        canceled = state("Canceled", "canceled", 1)
        issue = issue_fixture(current_state=canceled)
        issue["history"] = connection([])
        issue["completedAt"] = "2026-01-03T15:00:00Z"
        issue["canceledAt"] = "2026-01-06T15:00:00Z"

        events = self.converter._status_events(issue)

        self.assertEqual(
            events, [("Canceled", datetime.fromisoformat("2026-01-06T15:00:00+00:00"))]
        )

    def test_unstarted_state_without_history_uses_created_at(self):
        issue = issue_fixture(current_state=self.todo)
        issue["history"] = connection([])

        events = self.converter._status_events(issue)

        self.assertEqual(
            events,
            [("Todo", datetime.fromisoformat("2026-01-01T15:00:00+00:00"))],
        )

    def test_timestamp_is_converted_to_business_timezone(self):
        value = datetime.fromisoformat("2026-01-02T02:00:00+00:00")
        self.assertEqual(self.converter._format_nave_date(value), "01/01/2026")

    def test_all_short_transition_sequences_end_in_the_latest_nonblocked_state(self):
        workflow = ["Todo", "In Progress", "In Review", "Done"]
        possible_states = [*workflow, "Blocked"]
        start = datetime.fromisoformat("2026-01-01T15:00:00+00:00")

        for length in range(1, 6):
            for names in product(possible_states, repeat=length):
                events = [
                    (name, start + timedelta(days=offset))
                    for offset, name in enumerate(names)
                ]
                timeline, _ = self.converter._flatten_status_events(events, workflow)
                populated = [name for name in workflow if name in timeline]
                expected = next(
                    (name for name in reversed(names) if name != "Blocked"), None
                )

                self.assertEqual(populated[-1] if populated else None, expected)
                dates = [timeline[name] for name in populated]
                self.assertEqual(dates, sorted(dates))


class WorkflowOrderTests(unittest.TestCase):
    def setUp(self):
        self.converter = bare_converter()

    def test_uses_team_state_type_and_position_and_excludes_blocked(self):
        workflow_states = []
        for team_id in ("one", "two"):
            for item in (
                state("Todo", "unstarted", 1),
                state("In Progress", "started", 1),
                state("Blocked", "started", 2),
                state("Done", "completed", 1),
            ):
                record = dict(item)
                record["team_id"] = team_id
                record["team_name"] = team_id
                workflow_states.append(record)

        issue = issue_fixture(
            current_state=state("Done", "completed", 1),
            history=[
                history_entry(
                    "2026-01-02T15:00:00Z",
                    state("Todo", "unstarted", 1),
                    state("In Progress", "started", 1),
                ),
                history_entry(
                    "2026-01-03T15:00:00Z",
                    state("In Progress", "started", 1),
                    state("Blocked", "started", 2),
                ),
                history_entry(
                    "2026-01-04T15:00:00Z",
                    state("Blocked", "started", 2),
                    state("Done", "completed", 1),
                ),
            ],
        )
        order = self.converter._discover_workflow_order([issue], workflow_states)

        self.assertEqual(order, ["Todo", "In Progress", "Done"])

    def test_conflicting_team_orders_fail_closed(self):
        workflow_states = [
            {**state("A", "started", 1), "team_id": "one"},
            {**state("B", "started", 2), "team_id": "one"},
            {**state("B", "started", 1), "team_id": "two"},
            {**state("A", "started", 2), "team_id": "two"},
        ]

        issue = issue_fixture(
            current_state=state("B", "started", 2),
            history=[
                history_entry(
                    "2026-01-02T15:00:00Z",
                    state("A", "started", 1),
                    state("B", "started", 2),
                )
            ],
        )

        with self.assertRaisesRegex(ConversionError, "conflicting status orders"):
            self.converter._discover_workflow_order([issue], workflow_states)

    def test_omits_defined_but_unobserved_statuses(self):
        workflow_states = [
            {**state("Todo", "unstarted", 1), "team_id": "one"},
            {**state("Never Used", "started", 1), "team_id": "one"},
            {**state("Done", "completed", 1), "team_id": "one"},
        ]
        issue = issue_fixture(
            current_state=state("Done", "completed", 1),
            history=[
                history_entry(
                    "2026-01-02T15:00:00Z",
                    state("Todo", "unstarted", 1),
                    state("Done", "completed", 1),
                )
            ],
        )

        order = self.converter._discover_workflow_order([issue], workflow_states)

        self.assertEqual(order, ["Todo", "Done"])

    def test_normalizes_statuses_before_ordering_and_timeline_reconstruction(self):
        self.converter.workflow_config["status_mappings"] = {
            "Selected For Dev": "Selected for Development"
        }
        workflow_states = [
            {**state("Todo", "unstarted", 1), "team_id": "one"},
            {**state("Selected For Dev", "unstarted", 2), "team_id": "one"},
            {
                **state("Selected for Development", "unstarted", 2),
                "team_id": "one",
            },
            {**state("Done", "completed", 1), "team_id": "one"},
        ]
        issue = issue_fixture(
            current_state=state("Done", "completed", 1),
            history=[
                history_entry(
                    "2026-01-02T15:00:00Z",
                    state("Todo", "unstarted", 1),
                    state("Selected For Dev", "unstarted", 2),
                ),
                history_entry(
                    "2026-01-03T15:00:00Z",
                    state("Selected for Development", "unstarted", 2),
                    state("Done", "completed", 1),
                ),
            ],
        )

        order = self.converter._discover_workflow_order([issue], workflow_states)
        row = self.converter._issue_to_row(issue, order)

        self.assertEqual(order, ["Todo", "Selected for Development", "Done"])
        self.assertEqual(row["Selected for Development"], "02/01/2026")
        self.assertEqual(row["Current Status"], "Done")


class FetchingTests(unittest.TestCase):
    def setUp(self):
        self.converter = bare_converter()
        self.converter._log = lambda message: None

    def test_graphql_errors_are_rejected_even_with_partial_data(self):
        response = Mock(status_code=200)
        response.json.return_value = {
            "data": {"issues": {"nodes": []}},
            "errors": [{"message": "partial failure"}],
        }
        response.raise_for_status.return_value = None
        session = Mock()
        session.post.return_value = response
        self.converter.session = session
        self.converter.api_url = "https://api.linear.app/graphql"
        self.converter.request_timeout = (5, 60)

        with self.assertRaisesRegex(LinearAPIError, "partial failure"):
            self.converter._graphql_query("query { issues { nodes { id } } }")

    def test_later_page_failure_is_not_accepted_as_partial_success(self):
        issue = issue_fixture()
        responses = iter(
            [
                {"issues": connection([issue], has_next=True, cursor="next")},
                LinearAPIError("page failed"),
            ]
        )

        def query(*args, **kwargs):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result

        self.converter._graphql_query = query

        with self.assertRaisesRegex(LinearAPIError, "page failed"):
            self.converter.fetch_issues()

    def test_team_filter_is_sent_to_linear(self):
        self.assertEqual(
            self.converter._api_filter("Engineering"),
            {"team": {"name": {"in": ["Engineering"]}}},
        )

    def test_nested_history_pages_are_fetched_to_completion(self):
        additional = history_entry(
            "2026-01-03T15:00:00Z",
            state("In Progress", "started", 1),
            state("Done", "completed", 1),
        )
        self.converter._graphql_query = Mock(
            return_value={"issue": {"history": connection([additional])}}
        )

        nodes = self.converter._fetch_remaining_history(
            "issue-1", {"hasNextPage": True, "endCursor": "history-1"}
        )

        self.assertEqual(nodes, [additional])
        self.assertEqual(self.converter.stats["history_pages"], 1)

    def test_connection_check_requires_a_viewer(self):
        self.converter._graphql_query = Mock(return_value={"viewer": {"id": "me"}})

        self.converter.check_connection()

        self.converter._graphql_query.assert_called_once()

    def test_team_listing_is_paginated_and_sorted(self):
        self.converter._graphql_query = Mock(
            side_effect=[
                {
                    "teams": connection(
                        [{"id": "2", "name": "Zulu", "key": "ZUL"}],
                        has_next=True,
                        cursor="page-2",
                    )
                },
                {"teams": connection([{"id": "1", "name": "Alpha", "key": "ALP"}])},
            ]
        )

        teams = self.converter.list_teams()

        self.assertEqual([team["key"] for team in teams], ["ALP", "ZUL"])
        self.assertEqual(self.converter._graphql_query.call_count, 2)


class ConfigurationTests(unittest.TestCase):
    def test_deprecated_or_unknown_keys_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            config.write_text(
                "linear_api_key: lin_api_test\ndate_format: {}\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                ConversionError, "Unsupported configuration keys: date_format"
            ):
                LinearAPIToNaveConverter._load_config(str(config))

    def test_status_mapping_cycles_are_rejected(self):
        converter = object.__new__(LinearAPIToNaveConverter)
        converter.config = {
            "workflow": {"status_mappings": {"First": "Second", "Second": "First"}}
        }

        with self.assertRaisesRegex(ConversionError, "contains a cycle"):
            converter._load_workflow_config()

    def test_chained_status_mappings_are_resolved(self):
        converter = object.__new__(LinearAPIToNaveConverter)
        converter.config = {
            "workflow": {
                "status_mappings": {
                    "Old Name": "New Name",
                    "New Name": "Canonical Name",
                }
            }
        }

        workflow = converter._load_workflow_config()

        self.assertEqual(workflow["status_mappings"]["Old Name"], "Canonical Name")

    def test_parser_accepts_inspection_mode_without_output(self):
        args = build_parser().parse_args(["--validate-config"])

        self.assertTrue(args.validate_config)
        self.assertIsNone(args.output)


class OutputTests(unittest.TestCase):
    def setUp(self):
        self.converter = bare_converter()
        self.todo = state("Todo", "unstarted", 1)
        self.progress = state("In Progress", "started", 1)
        self.blocked = state("Blocked", "started", 2)
        self.done = state("Done", "completed", 1)

    def test_output_requires_csv_extension(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ConversionError, "must end in .csv"):
                self.converter._output_paths(str(Path(directory) / "export"))

    def test_conversion_matches_nave_column_and_multivalue_format(self):
        history = [
            history_entry("2026-01-02T15:00:00Z", self.todo, self.progress),
            history_entry("2026-01-03T15:00:00Z", self.progress, self.blocked),
            history_entry("2026-01-04T15:00:00Z", self.blocked, self.progress),
            history_entry("2026-01-05T15:00:00Z", self.progress, self.done),
        ]
        issue = issue_fixture(current_state=self.done, history=history)
        states = []
        for item in (self.todo, self.progress, self.blocked, self.done):
            states.append({**item, "team_id": "team-1", "team_name": "Engineering"})
        self.converter.fetch_issues = lambda team_filter=None: [issue]
        self.converter.fetch_workflow_states = lambda issues: states

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "nave.csv"
            with redirect_stdout(StringIO()):
                self.converter.convert(str(output))

            with output.open(newline="", encoding="utf-8") as source:
                rows = list(csv.DictReader(source))
                fieldnames = source.seek(0) or next(csv.reader(source))

            self.assertEqual(
                fieldnames[:6],
                [
                    "Id",
                    "Name",
                    "Todo",
                    "In Progress",
                    "Done",
                    "Blocked Date Range",
                ],
            )
            self.assertEqual(rows[0]["Labels"], "[Product|Bug]")
            self.assertEqual(rows[0]["Blocked Date Range"], "[03/01/2026-04/01/2026]")
            self.assertEqual(rows[0]["Current Status"], "Done")
            self.assertTrue((Path(directory) / "nave_log.md").exists())

    def test_failed_conversion_preserves_existing_output(self):
        self.converter.fetch_issues = Mock(side_effect=LinearAPIError("failed"))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "nave.csv"
            output.write_text("existing\n", encoding="utf-8")

            with redirect_stdout(StringIO()), self.assertRaises(LinearAPIError):
                self.converter.convert(str(output))

            self.assertEqual(output.read_text(encoding="utf-8"), "existing\n")

    def test_change_summary_compares_rows_by_id(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "nave.csv"
            output.write_text(
                "Id,Name\nOLD-1,Removed\nSAME-1,Same\nCHANGE-1,Before\n",
                encoding="utf-8",
            )
            rows = [
                {"Id": "SAME-1", "Name": "Same"},
                {"Id": "CHANGE-1", "Name": "After"},
                {"Id": "NEW-1", "Name": "New"},
            ]

            summary = self.converter._compare_existing_output(output, rows)

            self.assertEqual(
                summary,
                {
                    "baseline": True,
                    "new": 1,
                    "removed": 1,
                    "changed": 1,
                    "unchanged": 1,
                },
            )

    def test_dry_run_does_not_write_csv_or_log(self):
        history = [
            history_entry("2026-01-02T15:00:00Z", self.todo, self.progress),
            history_entry("2026-01-05T15:00:00Z", self.progress, self.done),
        ]
        issue = issue_fixture(current_state=self.done, history=history)
        states = [
            {**item, "team_id": "team-1", "team_name": "Engineering"}
            for item in (self.todo, self.progress, self.done)
        ]
        self.converter.fetch_issues = lambda team_filter=None: [issue]
        self.converter.fetch_workflow_states = lambda issues: states

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "nave.csv"
            log = Path(directory) / "nave_log.md"
            output.write_text("existing csv\n", encoding="utf-8")
            log.write_text("existing log\n", encoding="utf-8")

            with redirect_stdout(StringIO()):
                self.converter.convert(str(output), dry_run=True)

            self.assertEqual(output.read_text(encoding="utf-8"), "existing csv\n")
            self.assertEqual(log.read_text(encoding="utf-8"), "existing log\n")


if __name__ == "__main__":
    unittest.main()
