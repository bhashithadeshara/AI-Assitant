---
id: ARCH-MOB-003
title: "Mobile Banking App Architecture"
department: retail-banking
document_type: architecture
access_level: public
created_date: 2025-01-20
tags: [architecture, mobile]
---

## Overview
The mobile banking app (iOS and Android) uses a backend-for-frontend (BFF) service per platform.
Authentication uses OAuth 2.1 with PKCE and device binding.

## Features
Balance view, transfers, bill payments, card controls (freeze/unfreeze, limits) and mobile wallet provisioning.

## Observability
Client crash reporting and real-user monitoring feed the digital channels dashboard.
