---
id: MTG-2025-09-04
title: "Payments Reliability Review - Q3 2025"
department: payments
document_type: meeting_notes
access_level: internal
created_date: 2025-09-04
tags: [meeting, payments, reliability]
---

## Attendees
Payments Platform lead, SRE manager, Security engineering, Product owner for instant transfers.

## Discussion
- Two incidents this year were caused by certificate expiry; inventory gaps for client and intermediate certificates.
- Connection pool exhaustion appeared twice; PgBouncer rollout planned before Black Friday.
- Config changes bypassed canary twice; pipeline change agreed.

## Actions
- SRE: finish PgBouncer rollout by 2025-11-01.
- Security: extend certificate inventory to full chains.
- Platform: enforce canary for configuration changes.
