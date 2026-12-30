---
id: INC-2025-052
title: "Card authorisation latency spike during Black Friday"
department: payments
document_type: incident
access_level: internal
created_date: 2025-11-18
tags: [outage, payments, card-auth-service, database-connection-pool-exhaustion]
---

## Summary
On 2025-11-18 the card-auth-service experienced a SEV2 incident lasting 28 minutes. p99 authorisation latency rose to 4.2s; 2.5% of transactions declined.

## Timeline
- Detection: automated alert on error rate for card-auth-service.
- Response: on-call engineer engaged the incident commander within 10 minutes.
- Resolution: service restored after 28 minutes.

## Root Cause
Root cause category: Database connection pool exhaustion.
Traffic reached 3.4x normal. Horizontal autoscaling added pods, and each new pod opened 120 connections, exceeding the database max_connections limit, so new pods could not obtain connections.

## Impact
Severity: SEV2. p99 authorisation latency rose to 4.2s; 2.5% of transactions declined.

## Corrective Actions
- Introduced PgBouncer connection pooling
- Capacity test at 4x peak before seasonal events
- Pool size now derived from database limits / pod count
