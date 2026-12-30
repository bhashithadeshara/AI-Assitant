---
id: ARCH-PAY-001
title: "Payments Platform Architecture"
department: payments
document_type: architecture
access_level: internal
created_date: 2024-11-02
tags: [architecture, payments]
---

## Overview
The payments platform processes card authorisations, instant transfers, bill payments and merchant settlement.
It is composed of independently deployable services running on Kubernetes in two regions (active-active).

## Components
- **payment-gateway**: edge service that connects to the national clearing switch over mutual TLS.
- **card-auth-service**: authorises card transactions against the payments ledger; integrates with card networks (Visa, Mastercard).
- **instant-transfer-service**: real-time account-to-account transfers through the core banking adapter.
- **bill-payment-service**: scheduled and ad-hoc biller payments.
- **settlement-batch**: nightly merchant settlement file generation.
- **wallet-tokenization**: device tokens for mobile wallets.

## Data Stores
The payments ledger runs on PostgreSQL 15 with synchronous replication. Services connect through PgBouncer
(introduced after INC-2025-052). Kafka is used for payment events.

## Resilience
Every external dependency uses circuit breakers, timeouts and retry budgets. Configuration changes follow the
canary pipeline (5% -> 25% -> 100%) with automated rollback on error-rate regression.

## Security
All service-to-service traffic uses mTLS issued by the internal ACME service. Card data is tokenised;
PAN never leaves the PCI zone.
