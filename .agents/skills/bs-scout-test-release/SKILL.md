---
name: bs-scout-test-release
description: Set up local BS-Scout tests, validate hardware transports and verify desktop packages for deployment.
---

# Test Release

Use the install, launch, offline demo, test and packaging commands in the [README](../../../README.md). Exercise the packaged app on each target OS. Update the README when commands or requirements change.

1. For local development start in an isolated environment with a temporary project/library and synthetic devices. Exercise the changed workflow through its normal UI or service entry point. Simulate a slow device, partial reads, mixed values and a timeout after a write. Verify the recorded writes and readbacks, including zero writes to unchanged cells.
2. For persistence changes, round-trip a project and template, reopen a previous-format fixture and simulate an interrupted save. For UI changes, check keyboard selection, narrow window, horizontal comparison scrolling and inline failures.
3. On an authorised bench, record OS, adapter/driver, controller, firmware and baud. Exercise discovery, cancellation, disconnect/reconnect and readback on both links. Use a designated reversible test setting, record its initial value and verify restoration. Keep synthetic checks available to contributors without hardware.
4. For a desktop release, build from the reviewed revision on the supported operating systems. Install on clean machines without developer tools, launch offline, save/reopen a project and exercise interface/port selection. Record adapter driver prerequisites, signing/notarisation status, package hashes, test coverage and known limits. Test upgrading an existing project with a recoverable copy. Document uninstall behaviour for user data.
5. Distinguish local packaging from publication. Publish installers or a release tag only under the maintainer’s authorised release workflow. Keep signing secrets outside the repository. Record which checks ran on which OS and what remains unverified.

For an authorised GitHub preview, use the manual workflow documented in the README. It builds on Windows x64 and Apple Silicon macOS, tests the extracted packages and publishes the assets only after both jobs pass. Treat these automated smoke tests as offline coverage and record any physical bench checks separately.

After publishing a new desktop release, refresh the README’s **Downloads** section on the default branch. Use the published release’s asset list to verify the direct ZIP links for macOS (Apple Silicon) and Windows (x64), then update both links and the displayed version together through a pull request. Keep **View all releases** directly below the two downloads. Confirm that the merged README points to both published assets.
