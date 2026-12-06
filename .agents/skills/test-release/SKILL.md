---
name: test-release
description: Test BN-Scout locally and on hardware, then build and verify desktop releases.
---

# Testing and releases

Use the setup, test and packaging commands in the [README](../../../README.md). Update them there if they change.

## Test what changed

- Use a temporary project and test data. Exercise the feature through its usual UI or service. For BACnet changes, check slow replies, partial reads and timeouts as relevant. For edits, check mixed values, readbacks and that unchanged values are skipped.
- For saved data, check save and reopen, an older file and an interrupted save. For UI changes, check keyboard use, narrow windows and visible errors.
- On an authorised bench, record equipment, OS, adapter, connection and results in the PR. Check discovery, cancellation, reconnect and readback where relevant. For a write test, use an approved setting, record its original value and verify it was restored. [Equipment reporting](../contribute/SKILL.md)

## Publish a desktop release

1. Run the manual GitHub workflow when authorised. It tests the extracted Windows x64 and Apple Silicon macOS packages before publishing. Record signing, checksums and actual hardware coverage separately from the launch checks.
2. For desktop release validation, try the package on a clean machine. Check launch, save and reopen, network and serial selection, and upgrades using a project copy. Document driver needs and what uninstall leaves behind. Keep signing secrets outside the repository.
3. Use GitHub Releases as the changelog. Write a short **What changed** section and use GitHub’s generated PR list and contributor credits since the previous published tag. Include install notes and known limits.
4. After publication, verify both ZIP links and update the README’s version and downloads through a PR. Keep **View all releases** underneath. Check the links on the default branch after merging.
