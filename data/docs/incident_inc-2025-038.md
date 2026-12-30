---
id: INC-2025-038
title: "Merchant settlement file rejected by clearing house"
department: payments
document_type: incident
access_level: internal
created_date: 2025-08-21
tags: [outage, payments, settlement-batch, unsafe-configuration-rollout]
---

## Summary
On 2025-08-21 the settlement-batch experienced a SEV3 incident lasting 6 hours. Merchant settlements delayed by one business day for 340 merchants.

## Timeline
- Detection: automated alert on error rate for settlement-batch.
- Response: on-call engineer engaged the incident commander within 10 minutes.
- Resolution: service restored after 6 hours.

## Root Cause
Root cause category: Unsafe configuration rollout.
A change to the settlement file format template was deployed directly to production without validation against the clearing house schema.

## Impact
Severity: SEV3. Merchant settlements delayed by one business day for 340 merchants.

## Corrective Actions
- Added schema validation to the deployment pipeline
- Settlement template changes require a second approver
