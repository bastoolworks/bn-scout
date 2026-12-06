---
name: contribute
description: Prepare and review BN-Scout pull requests, including equipment tests.
---

# Contributing

1. For a new contribution, clone the contributor’s fork and follow the [local setup instructions](../../../README.md#local-development).
2. Start a new branch from the latest `main` of the original repository. Confirm the expected result, use test data, and run the relevant checks locally. Review the diff and explain what changed and what still needs testing. [Testing skill](../test-release/SKILL.md)
3. When asked, commit and push the branch to the contributor’s fork. When asked to submit it, open a PR from that branch to `bastoolworks/bn-scout:main` for maintainer review.

In the PR, say what changed, what you tested and what still needs checking. Add before-and-after screenshots for visible changes. For changes users will notice, include one sentence for the release notes. Git and PR history track authorship. [Release guidance](../test-release/SKILL.md)

## Equipment and BACnet

For changes that interact with BMS equipment, record these details in the PR.

- **What you tested.** Make, model, firmware or software version, OS, and adapter or driver if used. Name the simulator or test data if that was all you used.
- **How you connected and what happened.** For example, “Point discovery passed through a BACnet/IP router. Direct USB MS/TP needed a retry in all three tests.”
- **What BACnet behaviour you rely on.** Say whether it is standard or device-specific. Link the standard or vendor documentation when available. Flag workarounds and uncertain behaviour for review. [Development guidance](../development/SKILL.md)

Keep site addresses, credentials, serial numbers, customer details and live captures out of PRs and tests.

For new profiles or diagnostics, list the supported equipment and give a test case. Reuse an existing plugin interface when available. Use BN-Scout’s preview and verification for writes. Keep personal skills in your user-level skill folder.
