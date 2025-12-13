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

        self.log_file = None

    def _log(self, message: str, to_file_only: bool = False):
        """Print message to console and write to log file if open."""
        if not to_file_only:
            print(message)
        if self.log_file:
            self.log_file.write(message + '\n')
            self.log_file.flush()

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
        self._log("🔍 Fetching issues from Linear API...")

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
            self._log(f"  Fetching page {page}...")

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

        self._log(f"✓ Fetched {len(all_issues)} issues from Linear API\n")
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
        Records the LAST time each status was entered to handle reopened issues correctly.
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

                # Record the LAST time we entered this state (overwrites previous entries)
                # This handles reopened issues correctly (e.g., Done -> In Progress -> Done)
                if state_name and entered_at:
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

        # Return in WORKFLOW order matching actual workflow progression
        # This ensures Nave interprets progression correctly (left to right)
        # Order: TODO → DOING → DONE
        workflow_order = [
            # TODO statuses
            'Backlog',
            'Todo',
            'Ready to Groom',
            'Selected For Dev',
            'Selected for Development',
            # DOING statuses
            'In Progress',
            'In Progress - Done',
            'Verification',
            'In Review',
            'Blocked',  # Can happen at any point during DOING
            # DONE statuses
            'Done',
            'Removed',
            'Canceled',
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

    def _verify_date_chronology(self, nave_rows: List[Dict], workflow_columns: List[str]) -> List[Dict]:
        """Verify that dates progress chronologically across workflow columns.

        Returns a list of issues with date inconsistencies.
        """
        issues_with_problems = []

        for row in nave_rows:
            issue_id = row.get('Id', '')
            issue_name = row.get('Name', '')
            dates_found = []

            # Collect dates from workflow columns
            for col in workflow_columns:
                date_str = row.get(col, '')
                if date_str:
                    try:
                        # Parse dd/MM/yyyy format
                        date_obj = datetime.strptime(date_str, "%d/%m/%Y")
                        dates_found.append({
                            'column': col,
                            'date_str': date_str,
                            'date_obj': date_obj
                        })
                    except ValueError:
                        pass

            # Check if dates are in chronological order
            if len(dates_found) > 1:
                for i in range(len(dates_found) - 1):
                    current = dates_found[i]
                    next_item = dates_found[i + 1]

                    # If a later column has an earlier date, that's a problem
                    if next_item['date_obj'] < current['date_obj']:
                        issues_with_problems.append({
                            'id': issue_id,
                            'name': issue_name,
                            'problem': f"{current['column']} ({current['date_str']}) comes AFTER {next_item['column']} ({next_item['date_str']})"
                        })
                        break  # Only report first problem per issue

        return issues_with_problems

    def _remediate_date_issues(self, nave_rows: List[Dict], workflow_columns: List[str]) -> tuple[List[Dict], Dict]:
        """Remediate issues with date inconsistencies.

        For each issue:
        1. Sort dates chronologically
        2. Keep only dates that maintain both chronological AND column order
        3. Remove rows that can't establish a valid workflow (< 2 dates after cleanup)

        Returns (cleaned_rows, stats)
        """
        cleaned_rows = []
        stats = {
            'total_issues': len(nave_rows),
            'fixed': 0,
            'removed': 0,
            'removed_ids': [],
            'clean': 0
        }

        col_index_map = {col: i for i, col in enumerate(workflow_columns)}

        for row in nave_rows:
            # Collect dates with column positions
            date_entries = []
            for col in workflow_columns:
                date_str = row.get(col, '')
                if date_str:
                    try:
                        date_obj = datetime.strptime(date_str, "%d/%m/%Y")
                        date_entries.append({
                            'column': col,
                            'col_index': col_index_map[col],
                            'date': date_obj,
                            'date_str': date_str
                        })
                    except ValueError:
                        pass

            if len(date_entries) < 2:
                # Single date or no dates - keep as is
                cleaned_rows.append(row)
                stats['clean'] += 1
                continue

            # Sort by date chronologically
            sorted_by_date = sorted(date_entries, key=lambda x: x['date'])

            # Build valid sequence: dates must progress in both time AND column order
            valid_sequence = [sorted_by_date[0]]

            for entry in sorted_by_date[1:]:
                last_entry = valid_sequence[-1]

                # Keep if column index increases (workflow progresses forward)
                # Allow same column index for same-day transitions
                if entry['col_index'] >= last_entry['col_index']:
                    # Also check date doesn't go backwards
                    if entry['date'] >= last_entry['date']:
                        valid_sequence.append(entry)

            # Check if we have a meaningful workflow after cleanup
            if len(valid_sequence) >= 2:
                # Clear all workflow dates and write back only valid ones
                modified = False
                for col in workflow_columns:
                    old_value = row.get(col, '')
                    row[col] = ''  # Clear first

                    # Set valid dates
                    for entry in valid_sequence:
                        if entry['column'] == col:
                            row[col] = entry['date_str']
                            if row[col] != old_value:
                                modified = True

                cleaned_rows.append(row)
                if modified:
                    stats['fixed'] += 1
                else:
                    stats['clean'] += 1
            else:
                # Can't establish valid workflow - remove this row
                stats['removed'] += 1
                stats['removed_ids'].append({
                    'id': row.get('Id', ''),
                    'name': row.get('Name', ''),
                    'dates': len(date_entries),
                    'valid_after_cleanup': len(valid_sequence)
                })

        return cleaned_rows, stats

    def convert(self, output_file: str, team_filter: Optional[str] = None) -> None:
        """Fetch data from Linear API and convert to Nave CSV."""
        # Open log file
        log_file_path = output_file.replace('.csv', '_log.md')
        self.log_file = open(log_file_path, 'w', encoding='utf-8')

        try:
            self._log(f"# Linear to Nave Conversion Log\n")
            self._log(f"**Output file:** `{output_file}`")
            self._log(f"**Log file:** `{log_file_path}`")
            self._log(f"**Timestamp:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            self._log("---\n")
            self._log(f"Converting Linear issues to Nave format...")

            # Fetch issues from API
            issues = self.fetch_issues(team_filter)
            self.stats['total'] = len(issues)

            if not issues:
                self._log("Warning: No issues fetched from API")
                return

        # Discover all statuses
            all_statuses = self._discover_all_statuses(issues)
            self._log(f"📊 Discovered {len(all_statuses)} unique statuses:")
            for status in all_statuses:
                self._log(f"  - {status}")
            self._log("")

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

            # Remediate date inconsistencies
            self._log("\n🔧 Remediating date inconsistencies...")
            nave_rows, remediation_stats = self._remediate_date_issues(nave_rows, all_statuses)
            self._log(f"  Fixed: {remediation_stats['fixed']} issues")
            self._log(f"  Removed: {remediation_stats['removed']} issues (couldn't establish valid workflow)")
            if remediation_stats['removed'] > 0:
                self._log(f"\n  Removed issues:")
                for removed in remediation_stats['removed_ids']:
                    self._log(f"    - {removed['id']}: {removed['name'][:60]}")
                    self._log(f"      (had {removed['dates']} dates, {removed['valid_after_cleanup']} valid after cleanup)")
            self._log(f"  Already clean: {remediation_stats['clean']} issues")

            # Write to CSV
            if nave_rows:
                fieldnames = list(nave_rows[0].keys())

                with open(output_file, 'w', encoding='utf-8', newline='') as outfile:
                    writer = csv.DictWriter(outfile, fieldnames=fieldnames)
                    writer.writeheader()
                    writer.writerows(nave_rows)

                self._print_stats(all_statuses, nave_rows)

                # Verify date chronology
                self._log("\n" + "="*70)
                self._log("DATE CHRONOLOGY VERIFICATION")
                self._log("="*70)
                problems = self._verify_date_chronology(nave_rows, all_statuses)
                if problems:
                    self._log(f"⚠️  Found {len(problems)} issues with date inconsistencies:\n")
                    for problem in problems:
                        self._log(f"  {problem['id']}: {problem['name']}")
                        self._log(f"    └─ {problem['problem']}\n")
                else:
                    self._log("✓ All dates are in chronological order")
                self._log("="*70)

                self._log(f"\n✓ Conversion complete! Output written to: {output_file}")
            else:
                self._log("Warning: No rows to write")

        finally:
            if self.log_file:
                self._log(f"\n---\n**Log saved to:** `{log_file_path}`")
                self.log_file.close()
                print(f"📄 Log saved to: {log_file_path}")

    def _print_stats(self, all_statuses: List[str], nave_rows: List[Dict]) -> None:
        """Print conversion statistics."""
        self._log("\n" + "="*70)
        self._log("CONVERSION STATISTICS")
        self._log("="*70)
        self._log(f"Total issues fetched: {self.stats['total']}")
        self._log(f"Successfully converted: {self.stats['converted']}")

        self._log("\n" + "="*70)
        self._log("WORKFLOW STAGES POPULATION")
        self._log("="*70)
        self._log(f"{'Status':<40} {'Issues':>8}")
        self._log("-"*70)

        for status in all_statuses:
            count = sum(1 for row in nave_rows if row.get(status, ''))
            self._log(f"{status:<40} {count:>8}")

        self._log("="*70)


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
