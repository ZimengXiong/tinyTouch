# Windows Hello fingerprint unlock with an HLK-ZW101 (ESP32-S3 bridge)

Turn a cheap **Hi-Link HLK-ZW101** UART fingerprint module into a working
**Windows Hello** fingerprint reader, using a **Seeed XIAO ESP32-S3** as a USB
bridge.

The ESP32-S3 presents itself to Windows as a **MicroArray MAFP match-on-chip
fingerprint sensor** (`USB\VID_3274&PID_8012`). MicroArray's own
**Microsoft-signed** Windows Hello driver binds to it and drives the standard
Hello enrollment/verify flow; the firmware translates between that driver's
protocol and the ZW101 over UART. Enrollment, multi-finger unlock, rejection of
unregistered fingers, and persistence across reboots all work.

---

## Read this first — the one real prerequisite

This is a **software-security (Basic-mode)** Hello sensor. It answers the
driver's secure handshake with the attestation bits cleared, so the driver
drives it in plaintext — there is **no Enhanced Sign-in Security (ESS) / SDCP
match-on-chip attestation**.

**It therefore works only on a PC that does not *require* secure biometrics.**
On a machine where Windows enforces ESS, the driver will demand the attested path
and refuse this device. That is a genuine ceiling of the approach, not a bug.

**Which PCs enforce ESS?** Mostly modern business/premium laptops where the OEM
ships it enabled — machines with virtualization-based security (VBS) / Core
Isolation Memory Integrity on by default, Secured-core PCs, and similar. Desktops,
DIY builds, older machines, and most consumer PCs that were clean-installed
generally do **not** enforce it.

**How to tell:** the reliable, no-risk test is simply to try it — flash the
firmware, install the driver, and open **Settings → Sign-in options →
Fingerprint**. If Windows lets you enroll and unlock, your PC allows Basic-mode
Hello. If setup refuses the sensor or insists on a secure device, ESS is being
enforced. (ESS rides on VBS, so **Windows Security → Device security → Core
isolation → Memory integrity** being **on** is a strong hint it's active.)

**Can you turn it off?** Sometimes. ESS is usually tied to VBS, so disabling
**Core isolation → Memory integrity** and rebooting removes its underpinning on
many machines. The caveat: on some OEM laptops ESS is enforced by firmware/policy
and cannot be cleanly disabled — it is PC-dependent. Changing these security
settings weakens protections, so only do it on a machine you own and understand
the trade-off; this guide doesn't walk through registry edits for that reason.

Everything else below assumes a PC that allows Basic-mode Hello.

---

## What you need

**Hardware**
- Seeed Studio **XIAO ESP32-S3**
- **Hi-Link HLK-ZW101** fingerprint module (UART, capacitive)
- 4 jumper wires

**Software**
- **ESP-IDF 5.3** (the toolchain this firmware is built against)
- Windows 10/11 on the target PC (that allows Basic-mode Hello — see above)
- The **MicroArray MAFP Windows Hello driver** (obtained separately — step 4)

---

## 1. Wire the ZW101 to the XIAO

The wiring is the same as any tinytouch build — see the **[wiring section in the
README](README.md#wiring)** and the full **[hardware guide](https://docs.tinytouch.dev/customer/build)**
(parts, case, connector pinout). In short: sensor RX → board TX (`GPIO43`), sensor
TX → board RX (`GPIO44`), touch → `GPIO2`, and both sensor power pins to `3V3`.
UART is 57600 baud, 8N1 on `UART1`; pins are defined in
[`main/fingerprint.c`](firmware/tiny_touch_unified/main/fingerprint.c).

---

## 2. Build the firmware

The Hello personality is a separate build flavor and is **not** among the
prebuilt release assets (those are the default and recovery images), so build it
from source. Install and export ESP-IDF 5.3, then from the firmware directory:

```sh
cd firmware/tiny_touch_unified
idf.py set-target esp32s3
idf.py -D TINYTOUCH_HELLO_BUILD=ON build
```

`TINYTOUCH_HELLO_BUILD=ON` selects the **Windows Hello personality**: the device
enumerates as a single vendor interface (`3274:8012`) and the PIV / smart-card /
HID / CDC personalities are left out. The built image is
`build/tiny_touch_unified.bin`.

---

## 3. Flash the XIAO

The XIAO ESP32-S3 uses native USB with no auto-reset, so you must enter the
ROM download mode by hand:

1. Unplug the board.
2. **Hold the BOOT button**, plug it in, then release BOOT.
3. Flash:

   ```sh
   idf.py -D TINYTOUCH_HELLO_BUILD=ON -p <PORT> flash
   ```

   (`<PORT>` is the COM port that appears in download mode.) You can also flash
   `build/tiny_touch_unified.bin` with `esptool` directly if you prefer.
4. **Unplug and replug** normally to boot the new firmware.

To reflash later, repeat the BOOT-hold step — in Hello mode there is no serial
console to trigger download mode from software.

---

## 4. Install the MicroArray driver

Once the firmware is running and the board is plugged in normally, Windows sees a
new device: **"Microarray Fingerprint Reader"** (`USB\VID_3274&PID_8012`).

**You must supply the driver yourself — it is not in this repo.** It is
MicroArray's proprietary, Microsoft-signed Windows Hello driver (WBDI). Two ways
to get it onto the machine:

- **Automatic (easiest):** the driver is published on **Windows Update** for this
  hardware ID. Go to **Settings → Windows Update → Check for updates** (and
  "Optional updates → Driver updates"), or **Device Manager → Microarray
  Fingerprint Reader → Update driver → Search automatically**. Windows downloads
  and installs the signed package. Most people never have to find a file.

- **Manual:** obtain the official signed **MicroArray MAFP WBDI** package
  (`MafpWinbioDriver`, version 18.5.54.x) for `USB\VID_3274&PID_8012` from the
  **Microsoft Update Catalog**, then install it from an elevated prompt:

  ```
  pnputil /add-driver MafpWinbioDriver.inf /install
  ```

**Verify it bound:** in Device Manager, the device should show under **Biometric
devices** as "Microarray Fingerprint Reader", with driver **provider "MicroArray
Microelectronics Corp."**, **version 18.5.54.172** (or similar). Test-signing is
**not** required — this is a normally-signed WHQL driver.

---

## 5. Enroll in Windows Hello

**Settings → Accounts → Sign-in options → Fingerprint recognition (Windows
Hello) → Set up.** Follow the prompts and touch the sensor several times. Use
**Add a finger** to enroll more.

- **Multiple fingers** are supported.
- **Capacity:** up to ~40 fingerprints (the ZW101's on-chip template library).
  You will not reach this in normal use.
- **Removing fingerprints:** Windows' **Remove** button clears **all** enrolled
  fingerprints at once (it has no per-finger delete). To change your set, Remove
  and re-enroll the ones you want. Remove fully wipes both the module's templates
  and the metadata stored on the ESP32.

Fingerprint templates live on the **ZW101 and the ESP32's flash (NVS)**, not in
Windows. They survive reboots, replugging, and reflashing the application
firmware. Only "Remove" (or a full chip erase) clears them.

---

## Troubleshooting

- **Doesn't work until I unplug/replug after a Windows restart.** On a cold boot
  the device enumerates before Windows' biometric service is ready to claim it,
  and USB selective suspend can park it. The firmware requests a USB remote
  wakeup on touch to recover from this automatically; if a stubborn case remains,
  unplug and replug once.
- **"Finger could not be recognized."** Re-enroll that finger with firm,
  centered presses. A hard-to-read finger scores low; a clearer finger or better
  placement helps.
- **The driver won't bind / Hello setup is greyed out.** Check that your PC
  allows Basic-mode Hello (see [the prerequisite](#read-this-first--the-one-real-prerequisite)).
  If `Enhanced Sign-in Security` is enforced, this approach cannot be used.
- **Need to reflash.** Hold BOOT while plugging in to re-enter download mode.

---

## How it works (short version)

- The firmware implements a USB vendor class that speaks the **MAFP EF01
  protocol** the MicroArray driver expects, and bridges each command to the
  ZW101 over UART (both use the same EF01 frame family).
- The `WIN_HANDSHAKE` response clears the secure/attestation status bits, so the
  driver stays on its plaintext path (no TLS/SDCP, no device key) — this is what
  makes a software-only sensor possible, and also why it is Basic-mode only.
- Per-finger metadata the ZW101 doesn't store (the driver's "char-para" blob) is
  persisted in ESP32 NVS, keyed per finger id, so unlock and the driver's
  post-match identity check work across reboots and for multiple fingers.
- Verify matches the live finger against a specific stored template using the
  module's library **Search**, which matches reliably for every enrolled finger.

The bridge is a build flavor of the open-source
[**tinytouch**](https://github.com/zimengxiong/tinytouch) firmware
(`TINYTOUCH_HELLO_BUILD`); all the Hello-specific logic is in
[`main/usb_mafp.c`](firmware/tiny_touch_unified/main/usb_mafp.c).
