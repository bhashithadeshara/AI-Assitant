---
id: INC-2025-024
title: "Card network timeouts during Visa maintenance window"
department: payments
document_type: incident
access_level: internal
created_date: 2025-05-19
tags: [outage, payments, card-auth-service, third-party-card-network-timeout]
---

## Summary
On 2025-05-19 the card-auth-service experienced a SEV2 incident lasting 35 minutes. Around 4,000 international card transactions timed out.

## Timeline
- Detection: automated alert on error rate for card-auth-service.
- Response: on-call engineer engaged the incident commander within 10 minutes.
- Resolution: service restored after 35 minutes.

## Root Cause
Root cause category: Third-party card network timeout.
The card network performed unannounced maintenance on one of its endpoints. Our client did not fail over to the secondary endpoint because the health check only verified TCP connectivity, not successful authorisation responses.

## Impact
Severity: SEV2. Around 4,000 international card transactions timed out.

## Corrective Actions
- Implemented application-level health checks
- Automatic failover to the secondary network endpoint
- Agreed maintenance notification SLA with the network
