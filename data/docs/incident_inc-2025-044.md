---
id: INC-2025-044
title: "Mobile wallet payments failing - certificate chain error"
department: payments
document_type: incident
access_level: internal
created_date: 2025-10-03
tags: [outage, payments, wallet-tokenization, expired-tls-certificate]
---

## Summary
On 2025-10-03 the wallet-tokenization experienced a SEV2 incident lasting 1 hour 10 minutes. Mobile wallet (tap-to-pay) transactions failed for 1h10m; 9,800 transactions declined.

## Timeline
- Detection: automated alert on error rate for wallet-tokenization.
- Response: on-call engineer engaged the incident commander within 10 minutes.
- Resolution: service restored after 1 hour 10 minutes.

## Root Cause
Root cause category: Expired TLS certificate.
An intermediate certificate in the tokenisation service's chain expired. The certificate inventory tracked leaf certificates only.

## Impact
Severity: SEV2. Mobile wallet (tap-to-pay) transactions failed for 1h10m; 9,800 transactions declined.

## Corrective Actions
- Inventory now tracks full certificate chains
- Automated renewal through the internal ACME service
