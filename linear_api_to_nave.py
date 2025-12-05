#!/usr/bin/env python3
"""
Linear API to Nave CSV Converter
Fetches issues from Linear GraphQL API with status history for accurate workflow progression.
"""

import argparse
import csv
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Any
import yaml
import requests
from collections import defaultdict


class LinearAPIToNaveConverter:
    """Converts Linear API data to Nave format using GraphQL."""

    def __init__(self, config_path: str):
        """Initialize converter with configuration file."""
        self.config = self._load_config(config_path)
        self.api_key = self.config.get('linear_api_key')
        if not self.api_key:
            print("Error: linear_api_key not found in config")
            sys.exit(1)

        self.api_url = "https://api.linear.app/graphql"
        self.headers = {
            "Authorization": self.api_key,
            "Content-Type": "application/json"
        }

        self.stats = {
            'total': 0,
            'converted': 0,
            'errors': []
        }

    def _load_config(self, config_path: str) -> Dict:
        """Load and validate configuration file."""
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                config = yaml.safe_load(f)
            return config
        except FileNotFoundError:
            print(f"Error: Config file not found: {config_path}")
            sys.exit(1)
        except yaml.YAMLError as e:
            print(f"Error: Invalid YAML in config file: {e}")
            sys.exit(1)

    def _graphql_query(self, query: str, variables: Dict = None) -> Dict:
        """Execute a GraphQL query against Linear API."""
        payload = {"query": query}
        if variables:
            payload["variables"] = variables

        try:
            response = requests.post(
                self.api_url,
                headers=self.headers,
                json=payload,
                timeout=30
            )
            response.raise_for_status()
            data = response.json()

            if 'errors' in data:
                print(f"GraphQL errors: {data['errors']}")
                return {}

            return data.get('data', {})
        except requests.exceptions.RequestException as e:
            print(f"API request failed: {e}")
            return {}

    def fetch_issues(self, team_filter: Optional[str] = None) -> List[Dict]:
        """Fetch all issues from Linear with status history."""
        print("🔍 Fetching issues from Linear API...")

        query = """
        query($cursor: String) {
            issues(first: 100, after: $cursor) {
                pageInfo {
                    hasNextPage
                    endCursor
                }
                nodes {
                    id
                    identifier
                    title
                    description
                    state {
                        name
                        type
                    }
                    createdAt
                    startedAt
                    completedAt
                    canceledAt
                    archivedAt
                    dueDate
                    url
                    team {
                        name
                    }
                    assignee {
                        name
                        email
                    }
                    labels {
                        nodes {
                            name
                        }
                    }
                    priority
                    estimate
                    history(first: 100) {
                        nodes {
                            createdAt
                            fromState {
                                name
                            }
                            toState {
                                name
                            }
                        }
                    }
                }
            }
        }
        """

        all_issues = []
        cursor = None
        page = 0

        while True:
            page += 1
            print(f"  Fetching page {page}...")

            variables = {"cursor": cursor} if cursor else {}
            data = self._graphql_query(query, variables)

            if not data or 'issues' not in data:
                break

            issues = data['issues']
            all_issues.extend(issues['nodes'])

            page_info = issues.get('pageInfo', {})
            if not page_info.get('hasNextPage'):
                break

            cursor = page_info.get('endCursor')

        print(f"✓ Fetched {len(all_issues)} issues from Linear API\n")
        return all_issues

    def _parse_date(self, date_str: Optional[str]) -> Optional[datetime]:
        """Parse ISO 8601 date string to datetime."""
        if not date_str:
            return None
        try:
            # Linear uses ISO 8601 format
            return datetime.fromisoformat(date_str.replace('Z', '+00:00'))
        except Exception:
            return None

    def _format_nave_date(self, dt: Optional[datetime]) -> str:
        """Format datetime to Nave's required format (dd/MM/yyyy)."""
        if dt is None:
            return ""
        return dt.strftime("%d/%m/%Y")

    def _extract_status_timeline(self, issue: Dict) -> Dict[str, str]:
        """Extract status timeline from issue history.

        Returns a dict mapping status name to the date it was entered.
        """
        timeline = {}

        # Start with creation
        created_at = self._parse_date(issue.get('createdAt'))
        current_state = issue.get('state', {}).get('name', '')

        # Parse history to build timeline
        history = issue.get('history', {}).get('nodes', [])

        for entry in history:
            to_state = entry.get('toState')
            if to_state:
                state_name = to_state.get('name')
                entered_at = self._parse_date(entry.get('createdAt'))

                # Only record the FIRST time we entered this state
                if state_name and entered_at and state_name not in timeline:
                    timeline[state_name] = self._format_nave_date(entered_at)

        # Ensure current state is in timeline (if not already from history)
        if current_state and current_state not in timeline:
            # Use the most appropriate date
            if issue.get('completedAt'):
                timeline[current_state] = self._format_nave_date(
                    self._parse_date(issue.get('completedAt'))
                )
            elif issue.get('startedAt'):
                timeline[current_state] = self._format_nave_date(
                    self._parse_date(issue.get('startedAt'))
                )
            else:
                timeline[current_state] = self._format_nave_date(created_at)

        return timeline

    def _discover_all_statuses(self, issues: List[Dict]) -> List[str]:
        """Discover all unique statuses from issues.

        Returns statuses in WORKFLOW ORDER (not alphabetical) so Nave
        can properly interpret progression left-to-right.
        """
        statuses = set()

        for issue in issues:
            # Current state
            current_state = issue.get('state', {}).get('name')
            if current_state:
                statuses.add(current_state)

            # Historical states
            history = issue.get('history', {}).get('nodes', [])
            for entry in history:
                if entry.get('fromState'):
                    statuses.add(entry['fromState']['name'])
                if entry.get('toState'):
                    statuses.add(entry['toState']['name'])

        # Return in WORKFLOW order, not alphabetical
        # This ensures Nave interprets progression correctly (left to right)
        workflow_order = [
            'Backlog',
            'Todo',
            'Ready to Groom',
            'Selected for Development',
            'Selected For Dev',
            'In Progress',
            'In Progress - Done',
            'In Review',
            'Verification',
            'Blocked',  # Can happen at any point
            'Done',
            'Canceled',
            'Removed',
            'Duplicate'
        ]

        # Return statuses in workflow order
        ordered_statuses = []
        for status in workflow_order:
            if status in statuses:
                ordered_statuses.append(status)

        # Add any statuses not in our predefined order
        for status in sorted(statuses):
            if status not in ordered_statuses:
                ordered_statuses.append(status)

        return ordered_statuses

    def convert(self, output_file: str, team_filter: Optional[str] = None) -> None:
        """Fetch data from Linear API and convert to Nave CSV."""
        print(f"Converting Linear issues to Nave format...")

        # Fetch issues from API
        issues = self.fetch_issues(team_filter)
        self.stats['total'] = len(issues)

        if not issues:
            print("Warning: No issues fetched from API")
            return

        # Discover all statuses
        all_statuses = self._discover_all_statuses(issues)
        print(f"📊 Discovered {len(all_statuses)} unique statuses:")
        for status in all_statuses:
            print(f"  - {status}")
        print()

        # Convert issues to Nave format
        nave_rows = []

        for issue in issues:
            # Extract status timeline
            status_timeline = self._extract_status_timeline(issue)

            # Build Nave row
            nave_row = {
                'Id': issue.get('identifier', ''),
                'Name': issue.get('title', ''),
            }

            # Add workflow columns (one per status)
            for status in all_statuses:
                nave_row[status] = status_timeline.get(status, '')

            # Add standard fields
            nave_row['Blocked Date Range'] = ''
            nave_row['Due Date'] = self._format_nave_date(
                self._parse_date(issue.get('dueDate'))
            )
            nave_row['Task URL'] = issue.get('url', '')

            # Add custom fields
            nave_row['Team'] = issue.get('team', {}).get('name', '')
            nave_row['Current Status'] = issue.get('state', {}).get('name', '')

            # Labels
            labels = issue.get('labels', {}).get('nodes', [])
            label_names = [label['name'] for label in labels]
            nave_row['Labels'] = f"[{' | '.join(label_names)}]" if label_names else ''

            # Priority
            priority_map = {0: 'No priority', 1: 'Urgent', 2: 'High', 3: 'Medium', 4: 'Low'}
            nave_row['Priority'] = priority_map.get(issue.get('priority', 0), '')

            # Assignee
            assignee = issue.get('assignee')
            nave_row['Assignee'] = assignee.get('name', '') if assignee else ''

            nave_rows.append(nave_row)
            self.stats['converted'] += 1

        # Write to CSV
        if nave_rows:
            fieldnames = list(nave_rows[0].keys())

            with open(output_file, 'w', encoding='utf-8', newline='') as outfile:
                writer = csv.DictWriter(outfile, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(nave_rows)

            self._print_stats(all_statuses, nave_rows)
            print(f"\n✓ Conversion complete! Output written to: {output_file}")
        else:
            print("Warning: No rows to write")

    def _print_stats(self, all_statuses: List[str], nave_rows: List[Dict]) -> None:
        """Print conversion statistics."""
        print("\n" + "="*70)
        print("CONVERSION STATISTICS")
        print("="*70)
        print(f"Total issues fetched: {self.stats['total']}")
        print(f"Successfully converted: {self.stats['converted']}")

        print("\n" + "="*70)
        print("WORKFLOW STAGES POPULATION")
        print("="*70)
        print(f"{'Status':<40} {'Issues':>8}")
        print("-"*70)

        for status in all_statuses:
            count = sum(1 for row in nave_rows if row.get(status, ''))
            print(f"{status:<40} {count:>8}")

        print("="*70)


def main():
    """Main CLI entry point."""
    parser = argparse.ArgumentParser(
        description='Fetch issues from Linear API and convert to Nave format',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Fetch from API and convert
  python linear_api_to_nave.py nave.output.csv

  # Use custom config file
  python linear_api_to_nave.py nave.output.csv --config my-config.yaml

  # Filter by team (future feature)
  python linear_api_to_nave.py nave.output.csv --team "Client Applications"
        """
    )

    parser.add_argument(
        'output',
        help='Output Nave CSV file'
    )

    parser.add_argument(
        '-c', '--config',
        default='config.yaml',
        help='Configuration file path (default: config.yaml)'
    )

    parser.add_argument(
        '-t', '--team',
        help='Filter by team name (optional)'
    )

    args = parser.parse_args()

    # Create converter and run
    converter = LinearAPIToNaveConverter(args.config)
    converter.convert(args.output, args.team)


if __name__ == '__main__':
    main()
