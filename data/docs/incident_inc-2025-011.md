---
id: INC-2025-011
title: "Payment gateway TLS handshake failures"
department: payments
document_type: incident
access_level: internal
created_date: 2025-02-27
tags: [outage, payments, payment-gateway, expired-tls-certificate]
---

## Summary
On 2025-02-27 the payment-gateway experienced a SEV1 incident lasting 2 hours 5 minutes. All outbound payments to the national clearing switch failed; 6,200 transfers delayed.

## Timeline
- Detection: automated alert on error rate for payment-gateway.
- Response: on-call engineer engaged the incident commander within 10 minutes.
- Resolution: service restored after 2 hours 5 minutes.

## Root Cause
Root cause category: Expired TLS certificate.
The mutual-TLS client certificate used by payment-gateway to connect to the clearing switch expired at 09:00. The renewal reminder was sent to a distribution list that no longer existed. Certificate inventory did not cover client certificates.

## Impact
Severity: SEV1. All outbound payments to the national clearing switch failed; 6,200 transfers delayed.

## Corrective Actions
- Emergency certificate renewal
- Added client certificates to the certificate inventory
- 30/14/7-day expiry alerts routed to PagerDuty
