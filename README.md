# BS-Scout

BS-Scout (Building Systems Scout) is a local desktop tool for exploring BACnet networks, diagnosing building systems and commissioning controllers. The current development build focuses on the BACnet explorer, verified edits and reusable device templates. An assistant that connects to external LLMs through configurable APIs is planned.

## Downloads

Current preview · `v0.1.0-preview.3`

- [Download macOS (Apple Silicon)](https://github.com/bastoolworks/bs-scout/releases/download/v0.1.0-preview.3/BS-Scout-v0.1.0-preview.3-macos-arm64.zip)
- [Download Windows (x64)](https://github.com/bastoolworks/bs-scout/releases/download/v0.1.0-preview.3/BS-Scout-v0.1.0-preview.3-windows-x64.zip)

[View all releases](https://github.com/bastoolworks/bs-scout/releases)

Extract the ZIP, then open `BS-Scout.app` on macOS or run `BS-Scout.exe` from the extracted Windows folder.

## What works today

- Discover devices over BACnet/IP, including routed MS/TP networks, or connect directly to an MS/TP trunk using a USB RS-485 adapter.
- Read Device properties during discovery. Expand a device to load its points.
- Browse devices, objects, live properties and values. Track online status and refresh a selected device or the whole tree.
- Edit supported properties on one or more points. BS-Scout reads back each write and reports failures. For commandable values, inspect occupied priorities and write or clear a slot.
- Capture selected settings as a template, import or export templates, and preview the differences before applying a template to compatible devices.
- Save a project and reopen its inventory and cached readings offline.

The macOS development build has been exercised on a BACnet/IP and MS/TP bench. The Windows package has passed automated launch testing. Windows BACnet hardware validation is pending. The explorer runs locally without an account or an LLM API key.

## Quick start

Install Python 3.13, clone this repository and create a virtual environment in the checkout.

```sh
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test,package]"
python -m bs_scout --demo
```

On Windows PowerShell, create and activate the environment with `py -3.13 -m venv .venv` and `& .\.venv\Scripts\Activate.ps1`. Then run the same install and launch commands.

The demo uses synthetic data and requires no BACnet hardware. Run `python -m bs_scout` to start with an empty project.

## Connect to a device

- **BACnet/IP** — Choose **Connect → BACnet/IP** and select the local IPv4 interface. Use UDP port `47808` unless the network uses a different one. Enter a router address to focus discovery on that router and its advertised networks.
- **Direct MS/TP** — Choose **Connect → Direct MS/TP**, select the USB RS-485 adapter’s serial port, match the trunk baud rate and use a free client MAC within the trunk’s Max Master setting.
  The PC MAC defaults to 0 for a new connection. If station 0 is occupied, choose another free MAC.
  Devices reached through a discovered router appear beneath it.

**Connect** starts discovery. Expand a device to load its points or select **Update** to reread the current selection. Double-click a point name to open its properties. Use the eye icon to inspect differing values in a multi-selection. For a commandable value, open **…** to inspect the priority array and choose a slot. The default write priority is 16.

**Create template** previews the settings captured from the selected device. **Templates** previews changes against live targets before applying differing values. **File → Save Project** stores discovery results and connection details in a `.bsscout` file.

## Test and package

Run the automated suite without a BACnet network.

```sh
python -m pytest -q
```

For headless testing, set `QT_QPA_PLATFORM=offscreen` in your shell before running pytest. Build a development bundle on the target OS.

```sh
python -m PyInstaller --noconfirm --windowed --name BS-Scout --paths src src/bs_scout/__main__.py
```

The macOS output is `dist/BS-Scout.app`. On Windows, the expected output is `dist/BS-Scout/BS-Scout.exe`. Keep the Windows output folder together.

## Contributing

Create a branch from the current default branch and open a pull request for review. Describe the engineer’s workflow, how you tested it and any hardware or OS coverage still pending. Use synthetic devices and fixtures. See the [project and agent guidance](AGENTS.md) and the [contribution workflow](.agents/skills/bs-scout-contribute/SKILL.md).

Keep private product specifications outside the checkout. Use the ignored `local/` directory for working copies of site data and template exports. Template exports use JSON, so keep live exports there and use deliberately synthetic JSON for shared fixtures.

## Build a private GitHub prerelease

From an authenticated GitHub CLI session with repository write access, run the workflow on `main` with a new preview tag.

```sh
gh workflow run desktop-release.yml --repo bastoolworks/bs-scout --ref main -f tag=v0.1.0-preview.4
```

The same command works from an SSH terminal with `gh` installed and authenticated. Pushes do not trigger a release. The workflow tests and builds on Windows x64 and Apple Silicon macOS, launches the extracted packages in offline demo mode, then attaches the ZIPs and SHA-256 checksums to a [GitHub prerelease](https://github.com/bastoolworks/bs-scout/releases). Use a new tag for each preview. Check the release notes for signing status and hardware coverage.

## Licence

BS-Scout is licensed under [Apache License 2.0](LICENSE).
