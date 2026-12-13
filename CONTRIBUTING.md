# Contributing

Contributions, hardware reports, and pull requests are welcome!

## Repository Layout

```text
ha-mystic-light/
├── custom_components/msi_mystic_light/   # Home Assistant custom integration (HACS)
├── bridge/                               # Windows/Linux companion bridge, service & tray UI
├── installer/                            # Inno Setup Windows installer & release build script
├── tests/                                # Zero-dependency unittest suite
├── .github/workflows/                    # CI validation (Hassfest, HACS, tests) & Releases
└── hacs.json                             # HACS metadata
```

## Running Tests Locally

No extra packages are required — the entire test suite uses Python's standard library:

```bash
python -m unittest discover -s tests -v
```

## Building the Windows EXE & Installer Locally

```powershell
# Standalone single-file EXE (auto-downloads and verifies SmbusPIIX4.bin):
.\bridge\build_exe.ps1

# Full release bundle (EXE + Portable ZIP + Inno Setup installer if ISCC is installed + SHA256SUMS):
.\installer\build_installer.ps1 -Version 1.0.0
```

## Creating a New Release

1. Bump `"version"` in `custom_components/msi_mystic_light/manifest.json` and `BRIDGE_VERSION` in `bridge/server.py`.
2. Update `CHANGELOG.md`.
3. Tag and push `vX.Y.Z` — `.github/workflows/release.yml` will automatically run tests, build the Windows Setup Installer, Portable ZIP, standalone EXE, and publish the GitHub Release.
