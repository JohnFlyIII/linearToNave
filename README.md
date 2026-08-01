# Linear to Nave Converter

Export Linear issues and their complete status history to the CSV format used by
Nave's manual data upload.

The converter follows Nave's documented column contract and sample file:

1. `Id` and `Name`
2. Sequential workflow-state columns containing `dd/MM/yyyy` entry dates
3. The mandatory `Blocked Date Range` column
4. Optional `Due Date` and `Task URL` columns
5. Custom filter columns (`Team`, `Current Status`, `Labels`, `Priority`, and
   `Assignee`)

See [Nave's data-loading guide](https://getnave.com/blog/loading-data-to-nave/)
and the checked-in [`getnave.sample.csv`](getnave.sample.csv).

## What the converter guarantees

- Fetches all matching Linear issue pages.
- Cursor-paginates issue history and labels instead of silently truncating them.
- Keeps GraphQL queries below Linear's complexity ceiling by using small issue
  pages.
- Rejects GraphQL partial responses, HTTP failures, repeated cursors, incomplete
  records, duplicate IDs, and invalid dates.
- Uses each Linear team's workflow-state type and position to derive Nave's
  left-to-right workflow order.
- Merges configured status aliases before reconstructing timelines and omits
  workflow states that do not occur in the exported issues.
- Detects incompatible team workflows and requires an explicit order instead of
  guessing.
- Preserves the initial state date using the earliest transition's `fromState`.
- Represents reopened issues using the latest coherent path ending in their
  current Linear state; source rows are never deleted to make chronology pass.
- Converts configured blocked states to Nave blocked date ranges.
- Converts timestamps to a configured business timezone before reducing them to
  day-level Nave dates.
- Writes the CSV atomically, so a failed conversion does not replace the previous
  successful export.
- Reports new, removed, changed, and unchanged issues relative to the previous
  CSV at the output path.
- Enforces Nave's 32 MB manual-upload limit.

## Requirements

- Python 3.9 or newer
- A Linear personal API key with access to the issues being exported

Install the pinned dependencies:

```bash
python -m pip install -r requirements.txt
```

## Configuration

Copy the example:

```bash
cp config.example.yaml config.yaml
```

Set the API key in the environment (recommended):

```bash
export LINEAR_API_KEY="lin_api_REPLACE_ME"
```

Alternatively, put `linear_api_key` in `config.yaml`. The file is ignored by
Git.

The full configuration is:

```yaml
linear_api_key: "lin_api_YOUR_KEY_HERE"
timezone: "America/Chicago"

filters:
  include_statuses: []
  exclude_statuses: ["Duplicate"]
  include_teams: []
  created_after: "" # YYYY-MM-DD
  include_archived: false

workflow:
  blocked_statuses: ["Blocked"]
  status_mappings:
    "Selected For Dev": "Selected for Development"
    "In Verification": "Verification"
  state_order: []

network:
  connect_timeout_seconds: 5
  read_timeout_seconds: 60
  retries: 4
  backoff_factor: 0.5
```

### Filters

Filters are sent to Linear and checked again locally before export:

- `include_statuses`: include only issues whose current state has one of these
  exact names.
- `exclude_statuses`: exclude issues whose current state has one of these exact
  names.
- `include_teams`: include only these exact Linear team names.
- `created_after`: include issues created after this `YYYY-MM-DD` date.
- `include_archived`: request archived Linear issues as well.

The `--team` option overrides `filters.include_teams` for one run.

### Workflow ordering

By default, ordering is derived from Linear's team-specific state `type` and
`position`. When multiple included teams impose contradictory orders, conversion
stops because Nave accepts only one sequential workflow per CSV.

Only statuses observed as a current or historical state on the matched issues
become Nave columns. Use `workflow.status_mappings` to merge spelling or naming
variants into one canonical column. Normalization also applies to `Current Status`
and the reconstructed timeline; filters continue to use exact Linear names.

In that case, either export each team separately or set `workflow.state_order` to
the known non-blocked statuses in the desired Nave order:

```yaml
workflow:
  blocked_statuses: ["Blocked"]
  status_mappings:
    "Selected For Dev": "Selected for Development"
    "In Verification": "Verification"
  state_order:
    - Backlog
    - Todo
    - Selected for Development
    - In Progress
    - In Review
    - Verification
    - Done
    - Canceled
```

The explicit list must include every observed status and cannot contain unknown
names. Known but unused entries are ignored. This makes new or renamed Linear
states fail visibly without retaining empty columns.

### Blocked states

Statuses in `workflow.blocked_statuses` are not sequential Nave workflow columns.
They are converted to `Blocked Date Range` values:

- Closed block: `[03/07/2026-04/07/2026]`
- Open block: `[03/07/2026]`
- Multiple blocks: `[03/07/2026-04/07/2026 | 06/07/2026-07/07/2026]`

Returning from Blocked to the same active state does not reset that state's
original entry date.

### Reopened issues

Nave's CSV has one date per workflow step, so it cannot represent a loop directly.
For a transition such as:

```text
Todo -> In Progress -> Done -> In Progress
```

the converter removes `Done` from that row, keeps the earlier valid prefix, and
sets `In Progress` to its latest entry date. The rightmost populated workflow
column therefore matches the issue's current Linear state.

## Usage

Export all issues allowed by `config.yaml`:

```bash
python linear_api_to_nave.py nave_output.csv
```

Use another configuration:

```bash
python linear_api_to_nave.py nave_output.csv --config client.yaml
```

Export one team:

```bash
python linear_api_to_nave.py engineering.csv --team "Engineering"
```

Validate the local configuration without making a network request:

```bash
python linear_api_to_nave.py --validate-config
```

Check credentials or list the accessible teams:

```bash
python linear_api_to_nave.py --check-connection
python linear_api_to_nave.py --list-teams
```

Fetch, transform, validate, and compare against an existing export without
writing either the CSV or log:

```bash
python linear_api_to_nave.py nave_output.csv --dry-run
```

The output filename must end in `.csv`. A Markdown log is created beside it using
the same stem, such as `nave_output_log.md`. Each export and dry run reports a
change summary against the CSV already at that path.

## Failure behavior

The command exits nonzero if it cannot prove that the export is complete and
Nave-compatible. This includes API/rate-limit errors, partial GraphQL responses,
pagination failures, incompatible team workflows, invalid configuration, invalid
dates, duplicate IDs, and files larger than Nave's limit.

CSV output is written to a temporary file and atomically replaces the requested
path only after all validation succeeds. The log is still written on failure.

## Tests

Run the standard-library regression suite:

```bash
python -m unittest discover -s tests -v
```

The suite covers pagination failure handling, GraphQL partial errors, filtering,
initial status recovery, reopened issues, blocked ranges, workflow conflicts,
timezone conversion, Nave column order, label formatting, safe output paths, and
atomic failure behavior.

## Notes on Linear history

Linear may omit status changes made during the issue-creation window from the
activity log. When no status transition exists, the converter uses Linear's
state-specific timestamps (`completedAt`, `canceledAt`, or `startedAt`) and then
`updatedAt`/`createdAt` as documented fallbacks. These are the best dates available
from Linear, but they cannot reconstruct events that Linear never recorded.

## License

MIT
