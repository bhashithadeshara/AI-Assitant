---
id: INC-2025-019
title: "Instant transfers stuck in pending state"
department: payments
document_type: incident
access_level: internal
created_date: 2025-04-08
tags: [outage, payments, instant-transfer-service, unsafe-configuration-rollout]
---

## Summary
On 2025-04-08 the instant-transfer-service experienced a SEV2 incident lasting 1 hour 20 minutes. 3,100 instant transfers remained pending; customers saw duplicate debit notifications.

## Timeline
- Detection: automated alert on error rate for instant-transfer-service.
- Response: on-call engineer engaged the incident commander within 10 minutes.
- Resolution: service restored after 1 hour 20 minutes.

## Root Cause
Root cause category: Unsafe configuration rollout.
A configuration change to the transfer retry policy was pushed to all regions at once without a canary stage. The new retry interval of 0ms created a retry storm against the core banking adapter.

## Impact
Severity: SEV2. 3,100 instant transfers remained pending; customers saw duplicate debit notifications.

## Corrective Actions
- Reverted configuration
- Configuration changes now go through the same canary pipeline as code
- Added retry-budget limits in the client library
