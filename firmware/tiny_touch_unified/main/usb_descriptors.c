#include "tusb.h"

#include <stdio.h>
#include <string.h>

#include "esp_mac.h"

#define USB_VID 0x303a
#define USB_PID 0x4001
// MicroArray match-on-chip sensor identity for the Windows Hello personality.
// MicroArray's Microsoft-signed WBDI driver binds on this VID/PID.
#define USB_VID_MAFP 0x3274
#define USB_PID_MAFP 0x8012
#define USB_BCD 0x0200
// ESP32-S3 uses full-speed USB: bInterval is in 1 ms frames.
#define HID_POLL_INTERVAL_MS 1

#define ITF_NUM_CCID 0
#define ITF_NUM_HID 1
#define ITF_NUM_CDC 2
#define ITF_NUM_TOTAL 4

#define EPNUM_CCID_OUT 0x01
#define EPNUM_CCID_IN 0x81
#define EPNUM_HID 0x82
#define EPNUM_CDC_NOTIF 0x83
#define EPNUM_CDC_OUT 0x04
#define EPNUM_CDC_IN 0x84

// MAFP (Hello) personality endpoints, matching the libfprint mafpmoc layout:
// bulk OUT 0x03, bulk IN 0x83, interrupt IN 0x82. These reuse numbers that HID
// and CDC occupy in PIV mode; in Hello mode those interfaces are absent.
#define EPNUM_MAFP_OUT 0x03
#define EPNUM_MAFP_IN 0x83
#define EPNUM_MAFP_INT 0x82
#define MAFP_CONFIG_LEN (TUD_CONFIG_DESC_LEN + 9 + 7 + 7 + 7)

#ifdef TINYTOUCH_HELLO_BUILD
// The HID/CDC/CCID classes are disabled in the Hello build, so their descriptor
// macros are unavailable. Only the single vendor config is built here.
#define CONFIG_DESC_BUFSIZE MAFP_CONFIG_LEN
#else
#define CCID_DESC_LEN (9 + 54 + 7 + 7)
#define CONFIG_TOTAL_LEN \
  (TUD_CONFIG_DESC_LEN + CCID_DESC_LEN + TUD_HID_DESC_LEN + TUD_CDC_DESC_LEN)
#define CONFIG_DESC_BUFSIZE CONFIG_TOTAL_LEN

uint8_t const tiny_touch_hid_report_descriptor[] = {
  TUD_HID_REPORT_DESC_KEYBOARD()
};
#endif

// Mutable: the VID/PID are rewritten while detached when switching to the MAFP
// (Hello) personality. esp_tinyusb retains the pointer, so only change contents
// on the USB task while disconnected.
tusb_desc_device_t tiny_touch_device_descriptor = {
  .bLength = sizeof(tusb_desc_device_t),
  .bDescriptorType = TUSB_DESC_DEVICE,
  .bcdUSB = USB_BCD,
  .bDeviceClass = 0x00,
  .bDeviceSubClass = 0x00,
  .bDeviceProtocol = 0x00,
  .bMaxPacketSize0 = CFG_TUD_ENDPOINT0_SIZE,
  .idVendor = USB_VID,
  .idProduct = USB_PID,
  .bcdDevice = 0x0100,
  .iManufacturer = 0x01,
  .iProduct = 0x02,
  .iSerialNumber = 0x03,
  .bNumConfigurations = 0x01,
};

#ifndef TINYTOUCH_HELLO_BUILD
static const uint8_t piv_configuration[] = {
  TUD_CONFIG_DESCRIPTOR(1, ITF_NUM_TOTAL, 0, CONFIG_TOTAL_LEN,
                        TUSB_DESC_CONFIG_ATT_REMOTE_WAKEUP, 100),

  9, TUSB_DESC_INTERFACE, ITF_NUM_CCID, 0, 2, 0x0b, 0x00, 0x00, 0,

  54, 0x21,
  0x10, 0x01,
  0x00,
  0x07,
  0x02, 0x00, 0x00, 0x00,
  0xa0, 0x0f, 0x00, 0x00,   // dwDefaultClock: 4000 kHz
  0xa0, 0x0f, 0x00, 0x00,   // dwMaximumClock: 4000 kHz
  0x01,                     // bNumClockSupported
  0x00, 0x2a, 0x00, 0x00,   // dwDataRate: 10752 bps (4 MHz / 372)
  0x00, 0x40, 0x05, 0x00,   // dwMaxDataRate: 344064 bps
  0x01,                     // bNumDataRatesSupported
  0xfe, 0x00, 0x00, 0x00,
  0x00, 0x00, 0x00, 0x00,
  0x00, 0x00, 0x00, 0x00,
  0x3e, 0x00, 0x02, 0x00,
  0x00, 0x08, 0x00, 0x00,
  0x00,
  0x00,
  0x00, 0x00,
  0x00,
  0x01,

  7, TUSB_DESC_ENDPOINT, EPNUM_CCID_OUT, TUSB_XFER_BULK, 64, 0x00, 0,
  7, TUSB_DESC_ENDPOINT, EPNUM_CCID_IN, TUSB_XFER_BULK, 64, 0x00, 0,
  TUD_HID_DESCRIPTOR(ITF_NUM_HID, 0, HID_ITF_PROTOCOL_KEYBOARD,
                     sizeof(tiny_touch_hid_report_descriptor), EPNUM_HID, 8, HID_POLL_INTERVAL_MS),

  TUD_CDC_DESCRIPTOR(ITF_NUM_CDC, 0, EPNUM_CDC_NOTIF, 8,
                     EPNUM_CDC_OUT, EPNUM_CDC_IN, 64),
};

// Reserve interface 0 so HID and CDC keep their interface numbers across a
// reconnect. This empty vendor interface advertises no smart-card capability.
static const uint8_t idle_configuration[] = {
  TUD_CONFIG_DESCRIPTOR(1, ITF_NUM_TOTAL, 0,
      TUD_CONFIG_DESC_LEN + 9 + TUD_HID_DESC_LEN + TUD_CDC_DESC_LEN,
      TUSB_DESC_CONFIG_ATT_REMOTE_WAKEUP, 100),
  9, TUSB_DESC_INTERFACE, ITF_NUM_CCID, 0, 0, TUSB_CLASS_VENDOR_SPECIFIC, 0, 0, 0,
  TUD_HID_DESCRIPTOR(ITF_NUM_HID, 0, HID_ITF_PROTOCOL_KEYBOARD,
      sizeof(tiny_touch_hid_report_descriptor), EPNUM_HID, 8, HID_POLL_INTERVAL_MS),
  TUD_CDC_DESCRIPTOR(ITF_NUM_CDC, 0, EPNUM_CDC_NOTIF, 8,
      EPNUM_CDC_OUT, EPNUM_CDC_IN, 64),
};
#endif  // !TINYTOUCH_HELLO_BUILD

// Single vendor interface (class FF, subclass 01, protocol 01) with the three
// endpoints the MicroArray driver expects. No CCID/HID/CDC in this personality.
static const uint8_t mafp_configuration[] = {
  TUD_CONFIG_DESCRIPTOR(1, 1, 0, MAFP_CONFIG_LEN,
                        TUSB_DESC_CONFIG_ATT_REMOTE_WAKEUP, 100),
  9, TUSB_DESC_INTERFACE, 0, 0, 3, TUSB_CLASS_VENDOR_SPECIFIC, 0x01, 0x01, 0,
  7, TUSB_DESC_ENDPOINT, EPNUM_MAFP_OUT, TUSB_XFER_BULK, 64, 0x00, 0,
  7, TUSB_DESC_ENDPOINT, EPNUM_MAFP_IN, TUSB_XFER_BULK, 64, 0x00, 0,
  7, TUSB_DESC_ENDPOINT, EPNUM_MAFP_INT, TUSB_XFER_INTERRUPT, 64, 0x00, 8,
};

// esp_tinyusb retains this pointer. Replace its contents only while detached,
// on the USB task, so a descriptor transfer cannot race the change.
uint8_t tiny_touch_configuration_descriptor[CONFIG_DESC_BUFSIZE];

#ifndef TINYTOUCH_HELLO_BUILD
void tiny_touch_set_piv_descriptor(bool exposed) {
  memset(tiny_touch_configuration_descriptor, 0, CONFIG_DESC_BUFSIZE);
  memcpy(tiny_touch_configuration_descriptor,
         exposed ? piv_configuration : idle_configuration,
         exposed ? sizeof(piv_configuration) : sizeof(idle_configuration));
  tiny_touch_device_descriptor.idVendor = USB_VID;
  tiny_touch_device_descriptor.idProduct = USB_PID;
}
#endif

void tiny_touch_use_hello_descriptor(void) {
  memset(tiny_touch_configuration_descriptor, 0, CONFIG_DESC_BUFSIZE);
  memcpy(tiny_touch_configuration_descriptor, mafp_configuration,
         sizeof(mafp_configuration));
  tiny_touch_device_descriptor.idVendor = USB_VID_MAFP;
  tiny_touch_device_descriptor.idProduct = USB_PID_MAFP;
}

static char tiny_touch_serial[20] = "TT-PIV-PROTOTYPE";

char const *tiny_touch_string_descriptors[] = {
  (const char[]){0x09, 0x04},
  "tinyTouch",
  "tinyTouch",
  tiny_touch_serial,
};

const int tiny_touch_string_descriptor_count =
  sizeof(tiny_touch_string_descriptors) / sizeof(tiny_touch_string_descriptors[0]);

void tiny_touch_init_serial(void) {
  uint8_t mac[6];
  if (esp_read_mac(mac, ESP_MAC_WIFI_STA) != ESP_OK) return;
  snprintf(tiny_touch_serial, sizeof(tiny_touch_serial), "TT-%02X%02X%02X%02X%02X%02X",
           mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}
