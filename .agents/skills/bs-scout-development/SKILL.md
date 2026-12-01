---
name: bs-scout-development
description: Implement BS-Scout features with consistent module boundaries, BACnet behaviour and desktop UI conventions.
---

# Development

Use the agreed issue and its acceptance criteria for interaction details. The offline slice starts in `src/bs_scout/explorer.py` and `src/bs_scout/ui/`. Create additional modules when the first feature needs them.

| Location | Responsibility |
|---|---|
| src/bs_scout/bacnet/ | IP and MS/TP adapters, typed reads/writes, timeouts and cancellation |
| src/bs_scout/explorer.py | Inventory, selection, compatibility and the shared preview/write/readback workflow |
| src/bs_scout/storage/ | SQLite library, project files, migrations and typed template interchange |
| src/bs_scout/ui/ | Desktop views, theme and shared form, status, selection and comparison components |
| tests/ | Mirror the behaviour under test. Keep synthetic devices and protocol responses in fixtures. |

Prefer one primary implementation language. The offline desktop slice uses Python 3.13 and Qt Widgets from PySide6 Essentials. Use BACpypes3 for routed IPv4 and Rusty BACnet for direct MS/TP. Keep the read, write and verification workflow independent of the transport. Use the tools pinned in the repository when present. Document the first selected framework, formatter and test command before making their use a contributor requirement.

Keep protocol I/O off the UI thread and behind replaceable adapters. Route direct edits, templates and future extensions through the same verification path. Model observed values separately from proposed changes. Separate device identity, display name and link address. Store typed identifiers and schema versions. Persist changes transactionally.

Use one shared client for parallel reads of independent BACnet/IP devices and routed networks. Keep requests sequential within each MS/TP trunk. Foreground work cancels background status checks and acquires the transport after the previous client finishes cleanup.

Read Device properties on the discovery connection and cache them on the device's own tree row. Load child point inventories on expansion or an explicit refresh.

Keep the BACnet source network and address for devices discovered through an MS/TP router. Confirm that the native client's instance binding matches the saved route before using it for reads or writes.

Design BS-Scout to work with any device that follows the BACnet standard and object schema. Infer capabilities from BACnet object types, properties, and live responses. Before implementing behavior that could produce wrong or misleading results on other devices, tell the maintainer which devices or implementations could be affected and how the proposed behavior handles the difference. Include a regression check for the difference when feasible.

Reuse the theme and shared controls. Preserve the split explorer, dark-grey primary action, visible focus, concise labels and clear mixed-value state. Make design changes in the shared component when they apply across screens. Keep files named for the workflow or protocol concept they implement. Avoid generic utility folders and speculative extension layers.
