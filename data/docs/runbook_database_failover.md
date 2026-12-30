---
id: RB-DB-007
title: "Runbook: PostgreSQL Failover"
department: platform
document_type: runbook
access_level: internal
created_date: 2025-07-15
tags: [runbook, database]
---

## When to use
Primary database unhealthy or planned maintenance.

## Steps
1. Announce in #platform-oncall and freeze deployments.
2. Promote the synchronous replica: `patronictl failover --candidate <replica>`.
3. Restart PgBouncer to drop stale server connections.
4. Confirm application pools validate connections on borrow (see INC-2025-031).
5. Monitor error rates for 30 minutes.
