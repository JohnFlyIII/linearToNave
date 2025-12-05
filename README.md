# Linear to Nave Converter

Convert Linear.app issues to Nave.com format using the Linear GraphQL API. Fetches complete status history for accurate workflow progression and cycle time analysis.

## Features

- **True Status History** - Uses Linear API to get actual dates when issues entered each status
- **Auto-Discovery** - Automatically discovers all workflow statuses from your Linear workspace
- **Workflow Progression** - Shows real progression through stages for cycle time analysis
- **Flow Efficiency** - Each status becomes a column for true bottleneck identification
- **No CSV Export Needed** - Fetches data directly from Linear API

## Why API vs CSV Export?

| CSV Export | API Approach |
|------------|--------------|
| Only 3 dates (Created, Started, Completed) | Complete status transition history |
| No status history | Real dates for each status |
| Must infer progression | Actual workflow progression |
| Limited data | 63-104x more workflow data |

## Installation

1. Clone this repository:
```bash
git clone <repo-url>
cd linearToNave
```

2. Install Python dependencies:
```bash
pip install -r requirements.txt
```

3. Get your Linear API key:
   - Go to https://linear.app/settings/api
   - Create a new API key
   - Copy the key (starts with `lin_api_`)

4. Configure your API key:
```bash
cp config.example.yaml config.yaml
# Edit config.yaml and add your API key
```

## Usage

### Basic Usage

```bash
python linear_api_to_nave.py output.csv
```

This will:
1. Fetch all issues from Linear using the API
2. Extract complete status history for each issue
3. Auto-discover all unique statuses in your workspace
4. Create workflow columns in proper order
5. Generate a Nave-compatible CSV with true progression data

### Examples

```bash
# Fetch all issues and convert
python linear_api_to_nave.py nave_output.csv

# Use custom config file
python linear_api_to_nave.py nave_output.csv --config my-config.yaml

# Filter by team (future feature)
python linear_api_to_nave.py nave_output.csv --team "Client Applications"
```

## Output Format

The converter creates a Nave-compatible CSV with:

### Required Columns
- **Id** - Issue identifier (e.g., "AGE-123")
- **Name** - Issue title

### Workflow Columns (Auto-Discovered)
One column per status in your Linear workspace, ordered by workflow progression:
- Backlog, Todo, Ready to Groom
- Selected for Development
- In Progress, In Progress - Done
- In Review, Verification
- Done, Canceled, Removed

Each column contains the date (dd/MM/yyyy) when the issue entered that status.

### Additional Columns
- **Blocked Date Range** - Date ranges when blocked (if configured)
- **Due Date** - Issue due date
- **Task URL** - Link to Linear issue
- **Team** - Linear team name
- **Current Status** - Current Linear status
- **Labels** - Issue labels
- **Priority** - Priority level
- **Assignee** - Assigned person

## Example Output

```csv
Id,Name,In Progress,In Review,Verification,Done,...
AGE-855,Fix bug,03/12/2025,,,04/12/2025,...
CA-1603,New feature,21/11/2025,01/12/2025,,,...
```

Shows progression:
- AGE-855: In Progress (03/12) → Done (04/12)
- CA-1603: In Progress (21/11) → In Review (01/12) → still in review

## Workflow Data Statistics

From a real conversion:
- **1,975 issues** fetched from Linear API
- **1,306 issues (66%)** show progression through 2+ stages
- **Average**: 2.6 workflow stages per completed issue

Status population (vs CSV export):
- In Progress: 885 issues (vs 14 from CSV - **63x more data**)
- Verification: 579 issues (vs 6 from CSV - **96x more data**)
- In Review: 71 issues (vs 4 from CSV - **17x more data**)

## For Nave Analysis

This data enables:
- ✅ **Cycle Time Histograms** - Time between each status
- ✅ **Flow Efficiency** - Identify where work gets stuck
- ✅ **Bottleneck Analysis** - See slow stages
- ✅ **True Timelines** - Real dates, not inferred

## Configuration

Edit `config.yaml` to customize:

```yaml
# Linear API Key (required)
linear_api_key: "lin_api_YOUR_KEY_HERE"

# Date format
date_format:
  output: "%d/%m/%Y"  # Nave requires dd/MM/yyyy

# Filters
filters:
  exclude_statuses: ["Duplicate"]
  include_teams: []
  created_after: ""  # YYYY-MM-DD
```

## Troubleshooting

### API Rate Limits
Linear API has rate limits. The converter fetches 100 issues per page with pagination. Large workspaces may take several minutes.

### Missing Status History
Some older issues may not have complete status history. The converter will use the best available dates (Created, Started, Completed).

### Column Order
Columns are automatically ordered by workflow progression (left to right). This ensures Nave interprets the current status correctly.

## Technical Details

### GraphQL Query
The converter uses Linear's GraphQL API to fetch:
- Issue metadata (title, team, assignee, etc.)
- Current state
- Complete status transition history
- Timestamps for each transition

### Status Timeline Extraction
For each issue, the converter:
1. Parses the history to find all status transitions
2. Records the date when each status was first entered
3. Handles same-day transitions correctly
4. Orders columns by workflow progression

### Workflow Order
Statuses are automatically ordered to match workflow progression:
1. Early stages (Backlog, Todo)
2. Selected for Development
3. Active work (In Progress, In Review, Verification)
4. Terminal states (Done, Canceled, Removed)

## Sample Data

A sample Nave-compatible CSV (`getnave.sample.csv`) is included showing the expected format.

## License

MIT

## Contributing

Issues and pull requests welcome!
