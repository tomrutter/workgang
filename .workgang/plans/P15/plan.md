---
id: P15
goal: G3
title: Backup, restore and data retention
priority: 40
---

Review sections 5.1 and 5.2. Losing `state.db` loses the inbox, ledger and event history, and there is no way to delete runtime data. Design first (what is included, what is sensitive), then backup and restore, then inspect, export, purge and reset, then retention settings.
