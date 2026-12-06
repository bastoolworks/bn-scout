---
name: development
description: Work on BN-Scout code, BACnet operations and the desktop interface.
---

# Development

Use Python 3.13 and PySide6 Essentials with the versions pinned in `pyproject.toml`. Keep BACnet communication off the UI thread.

| Where | What belongs there |
|---|---|
| `src/bn_scout/bacnet/` | BACpypes3 for BACnet/IP and Rusty BACnet for direct MS/TP |
| `explorer.py` and `changes.py` | Device inventory and shared preview, write and readback |
| `project.py` and `templates.py` | Saved projects and templates |
| `src/bn_scout/ui/` and `tests/` | Shared desktop controls and test cases |

## BACnet and data

- Use standard BACnet types, properties and replies to decide what devices support. Flag device-specific workarounds to the maintainer before implementing them, and test that standard devices still work when feasible.
- Share one client for parallel reads across independent IP devices or networks. Send requests one at a time on each MS/TP trunk. Pause background checks and let the old client finish closing before starting foreground work.
- Read Device properties during discovery and cache them on the device row. Read points when users expand a device or request a refresh.
- Keep the device ID, name and address separate. Before reading or writing through an MS/TP router, verify the device’s BACnet network and address through that router.
- Keep observed values separate from proposed edits. Use the same preview and verified write path for edits, templates and plugins. Store typed IDs and schema versions, and save changes atomically.

Reuse shared controls and the two-pane explorer. Keep keyboard focus visible, labels short and mixed values clear. Put fixes in the shared control when they apply across screens.
