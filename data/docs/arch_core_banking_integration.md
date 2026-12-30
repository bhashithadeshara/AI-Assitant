---
id: ARCH-CBS-002
title: "Core Banking Integration Architecture"
department: platform
document_type: architecture
access_level: confidential
created_date: 2024-09-15
tags: [architecture, core-banking]
---

## Overview
The core banking system (CBS) is a vendor mainframe platform. Digital channels never call it directly; all access
goes through the core banking adapter, which exposes REST APIs and enforces rate limits of 1,500 TPS.

## Adapter Design
The adapter translates REST calls into ISO 20022 messages over IBM MQ. Responses are correlated by message ID.
A local cache of account metadata (TTL 60s) reduces mainframe load by 40%.

## Failure Modes
- MQ queue depth above 10,000 triggers load shedding of non-critical traffic (balance enquiries first).
- Mainframe batch window (01:00-03:00) puts the CBS in read-only mode; transfers are queued.

## Network
The adapter sits in the restricted zone 10.40.0.0/16. Firewall rule change requests require CAB approval.
