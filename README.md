# BACnet Scout

<img src="src/bn_scout/assets/icon.svg" alt="BN-Scout app icon" width="112" height="112">

BACnet Scout is a BACnet explorer developed to streamline commissioning. In addition to the standard features, it saves time by letting you create configuration templates for BACnet controllers and reuse them for similar applications. Interact with it normally or let your AI agent control BACnet Scout via MCP to assist with configuration or monitor and analyse device status.

## Downloads

Current preview · `v0.1.0-preview.10`

- [Download macOS (Apple Silicon)](https://github.com/bastoolworks/bn-scout/releases/download/v0.1.0-preview.10/BN-Scout-v0.1.0-preview.10-macos-arm64.zip)
- [Download Windows (x64)](https://github.com/bastoolworks/bn-scout/releases/download/v0.1.0-preview.10/BN-Scout-v0.1.0-preview.10-windows-x64.zip)

[View all releases](https://github.com/bastoolworks/bn-scout/releases)

Extract the ZIP, then open `BN-Scout.app` on macOS or run `BN-Scout.exe` from the extracted Windows folder.

## Capabilities

- Discover devices over BACnet/IP and MS/TP.
- Monitor live point values and plot trends.
- Create and reuse templates to configure compatible BACnet controllers.
- Enable AI access to let your agent diagnose and monitor devices and propose configuration changes for your approval.

## How to use

- **BACnet/IP** — Choose **Connect → BACnet/IP** and select the local IPv4 interface. Use UDP port `47808` unless the network uses a different one. Enter a router address to focus discovery on that router and its advertised networks.
  If a known routed MS/TP station does not answer discovery, enter its `network:MAC` in **MS/TP station to check**. BN-Scout reads the device instance at that station through the router.
- **Direct MS/TP** — Choose **Connect → Direct MS/TP**, select the USB RS-485 adapter’s serial port, match the trunk baud rate and use a free client MAC within the trunk’s Max Master setting.
  The PC MAC defaults to 0 for a new connection. If station 0 is occupied, choose another free MAC.
  Devices reached through a discovered router appear beneath it.

**Connect** starts discovery. Choose **Connected → Disconnect** to stop live activity and keep the device tree and trend history. Expand a device to load its points or select **Update** to reread the current selection. Double-click a point name to open its properties. Use the eye icon to inspect differing values in a multi-selection. For a commandable value, open **…** to inspect the priority array and choose a slot. The default write priority is 16.

**Create template** reads live settings from the selected device and shows them before you choose what to capture. Enter a new name or choose an existing template to replace after review. In **Templates**, use **View template** to inspect saved settings or **Apply to selection** to compare with live devices. Tick **Include** for the preview rows to write. Each tick applies to the eligible differences on that row across the selected devices. **File → Save Project** stores discovery results and connection details in a `.bnscout` file. Existing `.bsscout` projects still open.

Right-click a point or use the trend icon beside its **Present value** to add it to **Monitoring**. Tick **Trend** for each series to plot and press **Delete** to remove selected rows. Hover over the plot for sampled values, drag horizontally to move through history, and scroll or use **+** and **−** to zoom. Use **Select range** and drag across the chart to zoom to that period. **Fit timeline** shows all history, and **Reset view** or a double-click returns to the latest five minutes. **Settings → Monitoring sample time** sets the interval for live values and trend history, with a default of five seconds. Saving a project keeps the monitored points and Trend selections. Reconnect after opening the project to start a new trend history. Closing a populated tab asks before clearing the current session. Use **View → Monitoring** to reopen it.

## AI access

Open the intended project, connect to BACnet, and click **AI Access Off** next to **Connected** to turn it on. The bundled
`bn-scout-mcp` helper uses the desktop app's active connection and job queue.

- Discover devices, read live point settings, check reachability, and inspect active errors.
- List existing points without rescanning and read collected trend samples.
- Add several points to monitoring and propose settings for the same controller in one request.
  Monitoring continues even if you decline the proposed changes.
- Capture a template draft, save it to the active project, or compare a saved template with live devices.
- Propose point settings, optionally with a manual and page reference, or review a template comparison.
  By default, approve controller writes in BN-Scout's **Preview changes** dialog.

To skip the BN-Scout prompt, enable **Settings → Trust AI agents to apply changes** once.
This allows all local MCP clients to write controller settings whenever AI Access is on, across projects and restarts.
BN-Scout checks current values before writing and verifies the result. Uncheck the setting to restore manual review.
Your AI client may still ask for permission.

Turning on **AI Access** sets up BN-Scout in Codex automatically. If Codex is already open,
close and reopen it after the first setup. Then ask Codex to use BN-Scout. The app registers
the helper in the standard Codex profile and in the active `CODEX_HOME` profile, if one is set.
BN-Scout preserves existing disabled or custom entries and shows a message if they need attention.

To register the helper manually, use the full executable path as a local stdio server.

- Windows: `codex mcp add bn-scout -- "C:\Path\To\BN-Scout\_internal\bn-scout-mcp.exe"`
- macOS: `codex mcp add bn-scout -- "/Applications/BN-Scout.app/Contents/MacOS/bn-scout-mcp"`
- Source checkout: `codex mcp add bn-scout -- /path/to/venv/python -m bn_scout.mcp_server`

Other local MCP clients can launch the same executable over stdio. Keep BN-Scout open while
using it. On Windows, the helper lives inside `_internal` alongside the app's other support
files. The AI client receives the discovery and point data it requests.

## Contributing

### Contribute with AI

1. Click **Fork** on GitHub to create a copy under your account. [BACnet Scout on GitHub](https://github.com/bastoolworks/bn-scout)
2. Start a new session in Codex or Claude Code. Give the agent your fork’s link and ask it to set up the project, read `AGENTS.md`, and run the local tests.
3. Describe the change you want. Ask the agent to make it on a new branch, test it locally, and show you the result. When you’re happy with it, ask it to commit and push the branch to your fork.
4. To propose the change for a future release, ask the agent to open a **pull request** from your branch to `main` in `bastoolworks/bn-scout`. Include what you tested and any equipment you used. [Contribution skill](.agents/skills/contribute/SKILL.md)

Use the ignored `local/` folder for site data and template exports. Use made-up data in shared tests.

### Local development

Install Python 3.13, clone your fork and create a virtual environment in the checkout.

```sh
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test,package]"
python -m bn_scout --demo
```

On Windows PowerShell, create and activate the environment with `py -3.13 -m venv .venv` and `& .\.venv\Scripts\Activate.ps1`. Then run the same install and launch commands.

The demo uses synthetic data and requires no BACnet hardware. Run `python -m bn_scout` to start with an empty project.

### Test and package

Run the automated suite without a BACnet network.

```sh
python -m pytest -q
```

For headless testing, set `QT_QPA_PLATFORM=offscreen` in your shell before running pytest. Build on the target OS.

**macOS**

```sh
python -m PyInstaller --noconfirm --windowed --name BN-Scout --paths src --collect-data bn_scout --icon assets/app.icns src/bn_scout/__main__.py
```

**Windows**

```powershell
python -m PyInstaller --noconfirm --windowed --name BN-Scout --paths src --collect-data bn_scout --icon assets/app.ico src/bn_scout/__main__.py
```

The macOS output is `dist/BN-Scout.app`. On Windows, the expected output is `dist/BN-Scout/BN-Scout.exe`. Keep the Windows output folder together.

## Build a GitHub prerelease

From an authenticated GitHub CLI session with repository write access, run the workflow on `main` with a new preview tag.

```sh
gh workflow run desktop-release.yml --repo bastoolworks/bn-scout --ref main -f tag=v0.1.0-preview.10
```

The same command works from an SSH terminal with `gh` installed and authenticated. Pushes do not trigger a release. The workflow tests and builds on Windows x64 and Apple Silicon macOS, launches the extracted packages in offline demo mode, then attaches the ZIPs and SHA-256 checksums to a [GitHub prerelease](https://github.com/bastoolworks/bn-scout/releases). Use a new tag for each preview. Check the release notes for signing status and hardware coverage.

## Licence

BACnet Scout is licensed under [Apache License 2.0](LICENSE).
