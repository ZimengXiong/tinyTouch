#pragma once

#include "tusb.h"
#include "device/usbd_pvt.h"

// MAFP (MicroArray match-on-chip) USB personality for Windows Hello. Presents a
// single vendor interface that speaks the EF01 protocol and bridges it to the
// ZW101 sensor, so MicroArray's Microsoft-signed WBDI driver binds and drives
// the device. See PLAN-esp32-mafp-emulation.md for the protocol analysis.

// TinyUSB custom class driver. Its open() claims only the Hello-mode vendor
// interface (class FF / subclass 01 / protocol 01, three endpoints), so it is
// inert in the PIV/HID personality where that interface is absent.
extern usbd_class_driver_t const mafp_class_driver;

// Install TinyUSB with the Hello descriptors and begin serving. Used in place of
// usb_ccid_start() when the firmware is built as the Hello personality.
void usb_mafp_start(void);
