---
id: P12
goal: G3
title: macOS and Python version support
priority: 80
---

Review section 5.3. Today CI runs Windows and Ubuntu on Python 3.12 only, so macOS support is a claim and the Python 3.11 minimum is untested. Add both to CI, fix what they find, test the platform-specific behaviour (paths, processes, terminal take-over, locking, notifications, the sandbox) and publish a support matrix.
