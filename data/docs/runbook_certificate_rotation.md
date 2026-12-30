---
id: RB-SEC-004
title: "Runbook: TLS Certificate Rotation"
department: security
document_type: runbook
access_level: internal
created_date: 2025-03-05
tags: [runbook, security, certificates]
---

## Purpose
Rotate server, client (mTLS) and intermediate certificates without downtime.

## Steps
1. Request a new certificate from the internal ACME service (`acmectl issue --service <name>`).
2. Upload to the secrets manager under `tls/<service>/next`.
3. Roll pods with `kubectl rollout restart deployment/<service>`; both old and new certificates are trusted during overlap.
4. Verify with `openssl s_client` and remove the old certificate after 24 hours.

## Inventory
Every certificate - leaf, intermediate and client - must be registered in the certificate inventory.
Expiry alerts fire at 30, 14 and 7 days and page the owning team.
