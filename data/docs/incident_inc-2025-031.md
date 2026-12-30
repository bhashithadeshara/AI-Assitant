---
id: INC-2025-031
title: "Bill payments failing after database failover"
department: payments
document_type: incident
access_level: internal
created_date: 2025-07-02
tags: [outage, payments, bill-payment-service, database-connection-pool-exhaustion]
---

## Summary
On 2025-07-02 the bill-payment-service experienced a SEV2 incident lasting 52 minutes. Bill payments failed for 52 minutes; 2,700 customers affected.

## Timeline
- Detection: automated alert on error rate for bill-payment-service.
- Response: on-call engineer engaged the incident commander within 10 minutes.
- Resolution: service restored after 52 minutes.

## Root Cause
Root cause category: Database connection pool exhaustion.
After a planned database failover, bill-payment-service kept stale connections in its pool. Each request waited for a dead connection to time out, so the pool was exhausted and healthy connections could not be acquired.

## Impact
Severity: SEV2. Bill payments failed for 52 minutes; 2,700 customers affected.

## Corrective Actions
- Enabled connection validation on borrow
- Reduced max connection lifetime to 10 minutes
- Added failover to the quarterly game-day exercise
