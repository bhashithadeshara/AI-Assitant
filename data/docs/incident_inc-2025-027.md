---
id: INC-2025-027
title: "HR portal unavailable during payroll run"
department: hr
document_type: incident
access_level: internal
created_date: 2025-06-30
tags: [outage, hr]
---

## Summary
The HR self-service portal was unavailable for 3 hours during the monthly payroll run.

## Root Cause
Root cause category: Capacity planning.
Report generation jobs ran on the same nodes as the web tier and starved it of CPU.

## Corrective Actions
- Moved batch reporting to a dedicated worker pool.
