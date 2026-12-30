---
id: INC-2025-003
title: "Card payment authorisations failing at peak"
department: payments
document_type: incident
access_level: internal
created_date: 2025-01-14
tags: [outage, payments, card-auth-service, database-connection-pool-exhaustion]
---

## Summary
On 2025-01-14 the card-auth-service experienced a SEV1 incident lasting 47 minutes. Approximately 18,400 card transactions declined; merchants reported failures at point of sale.

## Timeline
- Detection: automated alert on error rate for card-auth-service.
- Response: on-call engineer engaged the incident commander within 10 minutes.
- Resolution: service restored after 47 minutes.

## Root Cause
Root cause category: Database connection pool exhaustion.
The card-auth-service connection pool (max 50) to the payments ledger database was exhausted during the lunchtime peak. A slow query introduced in release 4.12 held connections for up to 9 seconds, so new authorisation requests queued and timed out.

## Impact
Severity: SEV1. Approximately 18,400 card transactions declined; merchants reported failures at point of sale.

## Corrective Actions
- Rolled back release 4.12
- Raised pool size to 120 and added pool saturation alerting
- Added query timeout of 2s on ledger reads
