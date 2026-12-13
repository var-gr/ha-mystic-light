# Third-Party Notices

This repository contains original MIT-licensed code and integrates with the following external projects and components downloaded at build or install time (not committed to this repository):

1. **PawnIO & PawnIO.Modules (`SmbusPIIX4.bin`)**
   - Authors: `namazso` and contributors
   - Repositories: <https://github.com/namazso/PawnIO>, <https://github.com/namazso/PawnIO.Modules>
   - Website: <https://pawnio.eu/>
   - License: GPL-2.0 / LGPL (see upstream repository `COPYING`)
   - Usage: `SmbusPIIX4.bin` (v0.2.12, SHA-256 verified) is fetched during Windows EXE builds to enable signed AMD PIIX4 SMBus communication with ENE DDR5/DDR4 RGB memory modules when the user installs PawnIO 2.x.

2. **MSI Mystic Light SDK (`MysticLight_SDK_x64.dll` / `MysticLight_SDK.dll`)**
   - Copyright © Micro-Star INT'L CO., LTD.
   - Source: <https://download.msi.com/uti_exe/Mystic_light_SDK.zip>
   - Usage: Optional runtime download used only when the `sdk` backend is selected on older MSI motherboards/peripherals.

3. **Protocol References**
   - MSI 800-series USB HID (`0DB0:0076`) Report `0x50` layout and ENE DDR5 SMBus protocol reference informed by open-source community documentation in [OpenRGB](https://gitlab.com/CalcProgrammer1/OpenRGB) and [Delcado19/msi-mystic-light](https://github.com/Delcado19/msi-mystic-light).
