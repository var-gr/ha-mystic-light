# Security Policy

## Security Design

- **API Key Authentication Enabled by Default:** On first launch, the bridge generates a high-entropy 256-bit API key (`mlk_...`) and requires `Authorization: Bearer <key>` or `X-API-Key: <key>` on every data and control route. Keys are compared in constant time (`secrets.compare_digest`). Multiple named keys can be created, rotated, or revoked without restarting the bridge.
- **Loopback-Only Service Control API:** The `LocalSystem` Windows Service exposes its local management endpoint strictly on `127.0.0.1:7421` (unreachable from the network) and protects it with a separate auto-generated `control_token` stored in `C:\ProgramData\MSI-Mystic-Light-Bridge\config.json`.
- **Driver & Module Integrity:** The PawnIO RAM backend loads `PawnIOLib.dll` exclusively from the Windows `FOLDERID_ProgramFiles\PawnIO` directory (never from `PATH` or CWD) and verifies the exact SHA-256 hash of `SmbusPIIX4.bin` before loading.
- **Hardware Safety:** Both the `0DB0:0076` USB HID backend and the ENE DDR5 SMBus backend write **volatile registers only** by default — never wearing motherboard NVRAM flash or touching RAM SPD/address-remap registers.
- **LAN Firewall Scope:** The installer opens TCP port `7420` only on **Private** and **Domain** Windows Firewall profiles (never Public networks).

## Reporting a Vulnerability

If you discover a security issue, please open a private security advisory on GitHub (<https://github.com/var-gr/ha-mystic-light/security/advisories/new>) rather than filing a public issue.
