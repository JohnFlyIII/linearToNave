# Linear to Nave Conversion Log

**Output file:** `nave_output.csv`
**Log file:** `nave_output_log.md`
**Timestamp:** 2025-12-12 08:29:42

---

Converting Linear issues to Nave format...
🔍 Fetching issues from Linear API...
  Fetching page 1...
  Fetching page 2...
  Fetching page 3...
  Fetching page 4...
  Fetching page 5...
  Fetching page 6...
  Fetching page 7...
  Fetching page 8...
  Fetching page 9...
  Fetching page 10...
  Fetching page 11...
  Fetching page 12...
  Fetching page 13...
  Fetching page 14...
  Fetching page 15...
  Fetching page 16...
  Fetching page 17...
  Fetching page 18...
  Fetching page 19...
  Fetching page 20...
  Fetching page 21...
✓ Fetched 2011 issues from Linear API

📊 Discovered 14 unique statuses:
  - Backlog
  - Todo
  - Ready to Groom
  - Selected For Dev
  - Selected for Development
  - In Progress
  - In Progress - Done
  - Verification
  - In Review
  - Blocked
  - Done
  - Removed
  - Canceled
  - Duplicate


🔧 Remediating date inconsistencies...
  Fixed: 0 issues
  Removed: 16 issues (couldn't establish valid workflow)

  Removed issues:
    - CA-1545: Research and Setup for GBP report
      (had 3 dates, 1 valid after cleanup)
    - DEV-162: deploy toggle for api repo
      (had 2 dates, 1 valid after cleanup)
    - CA-1423: [API] - Create GoogleBusinessProfileService & GraphQL layer
      (had 2 dates, 1 valid after cleanup)
    - CA-1421: [Setup] - Google Cloud Console Project Adjustments
      (had 3 dates, 1 valid after cleanup)
    - CA-1380: [GA4 / Metabase] - New Client Id, Client Name, and Page Type
      (had 3 dates, 1 valid after cleanup)
    - CA-1358: [FP2.0] Competitor page - new fields
      (had 3 dates, 1 valid after cleanup)
    - CA-1214: [Research] - Research Frase & AHREFs Ai Content Helper
      (had 2 dates, 1 valid after cleanup)
    - AGE-519: Add Client Setting for Default Blog Post Author
      (had 6 dates, 1 valid after cleanup)
    - PRO-39: v2 blogs - should we allow other actions that could indicate
      (had 2 dates, 1 valid after cleanup)
    - PRO-33: client detail should be completely different and better
      (had 2 dates, 1 valid after cleanup)
    - DEV-51: research versioning tool for mono repo
      (had 3 dates, 1 valid after cleanup)
    - DEV-48: Docker images - check api pr
      (had 2 dates, 1 valid after cleanup)
    - AGE-302: SEO Optimized Anchor Text
      (had 2 dates, 1 valid after cleanup)
    - PRO-7: Implement New Client Research Workflow
      (had 2 dates, 1 valid after cleanup)
    - CA-703: [API & Scheduler] Users should be allowed to add contract en
      (had 6 dates, 1 valid after cleanup)
    - PRO-1: keyword research agent
      (had 2 dates, 1 valid after cleanup)
  Already clean: 1995 issues

======================================================================
CONVERSION STATISTICS
======================================================================
Total issues fetched: 2011
Successfully converted: 2011

======================================================================
WORKFLOW STAGES POPULATION
======================================================================
Status                                     Issues
----------------------------------------------------------------------
Backlog                                        51
Todo                                           20
Ready to Groom                                104
Selected For Dev                                3
Selected for Development                      361
In Progress                                   871
In Progress - Done                            325
Verification                                  580
In Review                                      64
Blocked                                         7
Done                                         1697
Removed                                       137
Canceled                                       67
Duplicate                                       3
======================================================================

======================================================================
DATE CHRONOLOGY VERIFICATION
======================================================================
✓ All dates are in chronological order
======================================================================

✓ Conversion complete! Output written to: nave_output.csv

---
**Log saved to:** `nave_output_log.md`
