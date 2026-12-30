---
id: RB-PAY-010
title: "Runbook: Payment Gateway Timeouts"
department: payments
document_type: runbook
access_level: internal
created_date: 2025-03-10
tags: [runbook, payments, payment-gateway]
---

## When to use
Alert `payment_gateway_timeout_rate > 2%` for 5 minutes, or reports of failed outbound transfers.

## Diagnosis
1. Check the clearing switch status page and the #payments-oncall channel.
2. Inspect TLS handshake errors in the gateway logs (`kubectl logs -l app=payment-gateway | grep handshake`).
3. Verify the client certificate expiry: `openssl s_client -connect switch:443 -cert client.pem`.
4. Check connection pool saturation on the Grafana "Payments / Pools" dashboard.

## Mitigation
- If certificates have expired, follow RB-SEC-004 (Certificate Rotation).
- If the switch is degraded, enable store-and-forward mode: `paymentsctl gateway mode store-forward`.
- If pools are saturated, scale the gateway and confirm PgBouncer limits.

## Escalation
Escalate to the Payments Platform on-call lead after 15 minutes without mitigation.
