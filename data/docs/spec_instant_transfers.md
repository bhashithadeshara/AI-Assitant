---
id: SPEC-PAY-020
title: "Product Specification: Instant Transfers v2"
department: payments
document_type: product_spec
access_level: internal
created_date: 2025-06-12
tags: [spec, payments, instant-transfer-service]
---

## Goal
Deliver account-to-account transfers in under 10 seconds, 24x7.

## Requirements
- Per-transaction limit LKR 1,000,000; daily limit LKR 5,000,000 (configurable per segment).
- Confirmation of payee name before submission.
- Idempotency keys on every request to prevent duplicate debits (see INC-2025-019).

## Non-Functional
Availability 99.95%; p95 latency under 2 seconds.
