#include "usb_mafp.h"

#include <stdio.h>
#include <string.h>

#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs.h"
#include "fingerprint.h"
#include "tinyusb.h"
#include "tinyusb_default_config.h"
#include "tusb.h"
#include "device/usbd_pvt.h"
#include "usb_descriptors.h"

static const char *TAG = "usb_mafp";

// The TinyUSB HID class is compiled in (CONFIG_TINYUSB_HID_COUNT=1) even though
// the Hello configuration advertises no HID interface, so the class driver is
// registered but never opened. Its mandatory app callbacks still have to link;
// touch_pin_hid.c supplies them in the PIV build but is excluded here, so these
// inert stubs stand in.
uint8_t const *tud_hid_descriptor_report_cb(uint8_t instance) {
  (void)instance;
  return NULL;
}

uint16_t tud_hid_get_report_cb(uint8_t instance, uint8_t report_id,
                               hid_report_type_t report_type, uint8_t *buffer,
                               uint16_t reqlen) {
  (void)instance; (void)report_id; (void)report_type; (void)buffer; (void)reqlen;
  return 0;
}

void tud_hid_set_report_cb(uint8_t instance, uint8_t report_id,
                           hid_report_type_t report_type, uint8_t const *buffer,
                           uint16_t bufsize) {
  (void)instance; (void)report_id; (void)report_type; (void)buffer; (void)bufsize;
}

#define MAFP_EP_OUT 0x03
#define MAFP_EP_IN 0x83
#define MAFP_EP_INT 0x82
#define MAFP_PACKET_SIZE 64
#define MAFP_BUF_SIZE 1024   // 512-byte sensor payloads plus EF01 framing

// EF01 framing shared by the ZW101 and the MicroArray driver.
#define EF01_H0 0xef
#define EF01_H1 0x01
#define EF01_PID_CMD 0x01
#define EF01_PID_ACK 0x07
#define EF01_HDR_LEN 9       // header(2) + addr(4) + pid(1) + len(2)

// MAFP-only opcodes that the ZW101 does not implement (see the decompile).
#define OP_HANDSHAKE 0x35
#define OP_MMI_TEST_ITEM 0x56
#define OP_GET_IMAGE 0x01
#define OP_GEN_CHAR 0x02
#define OP_DELETE_CHAR 0x0c     // delete count templates starting at a PageID
#define OP_EMPTY 0x0d
#define OP_SLEEP 0x33
#define OP_MATCH 0x03            // match CharBuffer 1 vs CharBuffer 2 (score)
#define OP_SEARCH 0x04           // search a CharBuffer against the stored library
#define OP_REG_MODEL 0x05        // merge CharBuffer 1+2 into a template
#define OP_STORE_CHAR 0x06       // store merged template to a slot
#define OP_LOAD_CHAR 0x07        // load a stored template into a CharBuffer
#define OP_READ_INDEX_TABLE 0x1f // READ_INDEX_TABLE (enroll start picks a slot)
#define OP_MATCH_WITHFID 0x66    // MAFP verify-against-fid; ZW101 = LoadChar+Match
#define OP_TRY_EXTRACT 0x6e     // capture+extract poll; here a finger-ready probe
#define OP_ENROLL_BEGIN 0x6f    // capacity/begin check; no ZW101 equivalent
#define OP_WIN_HANDSHAKE 0x70
#define OP_WIN_WRITE_CHAR_PARA 0x86
#define OP_WIN_READ_CHAR_PARA 0x87

static uint8_t rx_packet[MAFP_PACKET_SIZE];
static uint8_t rx_buf[MAFP_BUF_SIZE];
static size_t rx_len;
static uint8_t tx_buf[MAFP_BUF_SIZE];
static uint8_t int_buf[8];
static uint8_t rhport_active;
static bool in_busy;
static volatile bool iface_open;

// --- Enrollment bridge state ---------------------------------------------
// The driver drives a match-on-chip enroll: per touch it runs CaptureDataAsync
// (GET_IMAGE + a TryExtract poll) then OnUpdateEnrollment (GEN_CHAR into an
// enrollment buffer numbered 0,1,2,...). The ZW101 instead wants GEN_CHAR into
// CharBuffer 1 then 2, then RegModel(1,2) + StoreChar. We bridge the two:
//   * last_image_ok : did the most recent GET_IMAGE see a finger? TryExtract
//     reports readiness from this instead of doing its own GEN_CHAR.
//   * GEN_CHAR buffer is chosen from the driver's own 0-based index: index 0 →
//     CharBuffer 1, any later index → CharBuffer 2. Enrollment therefore fills
//     buffers 1 (first sample) and 2 (latest sample) for RegModel(1,2); verify's
//     OnVerifyStart (GEN_CHAR index 1) puts the live finger in CharBuffer 2,
//     which OP_MATCH_WITHFID then matches against the loaded template.
static volatile bool last_image_ok;
// True between an enrollment's READ_INDEX_TABLE (0x1f) and its StoreChar (0x06).
// Lets GEN_CHAR tell an enrollment sample (fills CharBuffer 1/2 for RegModel)
// apart from a verify capture (live finger must go to CharBuffer 1 so Match
// compares live-in-1 vs template-in-2, the direction tinytouch uses).
static volatile bool enrolling;

// WIN_WRITE_CHAR_PARA carries a 0x82-byte blob the ZW101 cannot store. Keep the
// most recent one in RAM so WIN_READ_CHAR_PARA can echo it. A later increment
// persists these per-finger in NVS (see the plan, section 3.5).
static uint8_t char_para[0x82];
static size_t char_para_len;

static uint16_t ef01_sum(uint8_t pid, const uint8_t *payload, size_t payload_len) {
  uint16_t length = (uint16_t)(payload_len + 2);
  uint32_t total = pid + (length >> 8) + (length & 0xff);
  for (size_t i = 0; i < payload_len; i++) total += payload[i];
  return (uint16_t)total;
}

// Build one EF01 ACK packet carrying [confirm][data...] into tx_buf and send it.
static void mafp_reply(uint8_t confirm, const uint8_t *data, size_t data_len) {
  uint8_t payload[1 + sizeof(char_para)];
  if (data_len > sizeof(payload) - 1) data_len = sizeof(payload) - 1;
  payload[0] = confirm;
  if (data_len) memcpy(payload + 1, data, data_len);
  size_t payload_len = 1 + data_len;
  uint16_t length = (uint16_t)(payload_len + 2);

  size_t n = 0;
  tx_buf[n++] = EF01_H0;
  tx_buf[n++] = EF01_H1;
  tx_buf[n++] = 0xff; tx_buf[n++] = 0xff; tx_buf[n++] = 0xff; tx_buf[n++] = 0xff;
  tx_buf[n++] = EF01_PID_ACK;
  tx_buf[n++] = (uint8_t)(length >> 8);
  tx_buf[n++] = (uint8_t)(length & 0xff);
  memcpy(tx_buf + n, payload, payload_len);
  n += payload_len;
  uint16_t sum = ef01_sum(EF01_PID_ACK, payload, payload_len);
  tx_buf[n++] = (uint8_t)(sum >> 8);
  tx_buf[n++] = (uint8_t)(sum & 0xff);

  if (usbd_edpt_claim(rhport_active, MAFP_EP_IN)) {
    in_busy = true;
    usbd_edpt_xfer(rhport_active, MAFP_EP_IN, tx_buf, (uint16_t)n);
    usbd_edpt_release(rhport_active, MAFP_EP_IN);
  }
}

// The 0x70 status reply. IsSecureDevice tests the first little-endian u32 and
// requires bits 0x00100000 and 0x00020000 to decide "secure"; with both clear
// the driver drives us entirely in plaintext EF01 and never starts SDCP/TLS.
// Remaining bytes are placeholder chip-id / firmware fields pending a USB
// capture from a genuine 3274:8012 sensor (see the plan, section 3.3).
static void handle_win_handshake(void) {
  uint8_t status[23];
  memset(status, 0, sizeof(status));
  // First u32 = capability flags, little-endian, secure bits deliberately 0.
  status[0] = 0x01;   // present/ready; 0x00100000 and 0x00020000 stay clear
  status[1] = 0x00;
  status[2] = 0x00;
  status[3] = 0x00;
  status[4] = 0x72; status[5] = 0x32;   // placeholder chip id
  status[8] = 0x01; status[9] = 0x00;   // placeholder fw version
  mafp_reply(0x00, status, sizeof(status));
}

// Send a finger-presence event on the interrupt endpoint. The driver's capture
// loop blocks on WaitForSingleObject(finger_event). The driver's interrupt-pipe
// continuous reader signals that event ONLY when the packet's first 16-bit LE
// value is 0xE504 (driver fn MafpClient completion: `if (*(short*)buf==0xE504)`).
// So the notification payload must be exactly bytes 04 E5 — any other value is
// ignored and the capture loop never wakes.
static void mafp_send_interrupt(void) {
  if (!iface_open) return;
  if (!usbd_edpt_claim(rhport_active, MAFP_EP_INT)) return;
  int_buf[0] = 0x04; int_buf[1] = 0xe5;   // finger-present notification 0xE504 (LE)
  usbd_edpt_xfer(rhport_active, MAFP_EP_INT, int_buf, 2);
  usbd_edpt_release(rhport_active, MAFP_EP_INT);
}

// Watches the ZW101 hardware touch line and raises the interrupt event while a
// finger is present, so the sleeping driver wakes and captures.
static void mafp_finger_task(void *arg) {
  (void)arg;
  while (true) {
    bool present = iface_open && fingerprint_present_hint();
    if (present) {
      if (tud_suspended()) {
        // The host has the bus in USB selective suspend. This is the state the
        // device lands in after a cold boot: it enumerates while Windows is
        // still coming up, sits idle, and gets parked — which is why a manual
        // replug (a bus resume) was needed before it would work. A real sensor
        // resumes itself on touch, so do the same: request remote wakeup to
        // bring the bus back, then the next pass sends the interrupt. Only fires
        // if the host armed remote wakeup (our config descriptor advertises it);
        // a no-op otherwise. The touch line is a GPIO read, so it still works
        // while suspended (the ESP32 and ZW101 stay powered; only the bus sleeps).
        tud_remote_wakeup();
      } else {
        // Re-send periodically while held: the driver re-arms its interrupt read
        // after each ~300 ms timeout, so one edge is not enough.
        mafp_send_interrupt();
      }
    }
    vTaskDelay(pdMS_TO_TICKS(40));
  }
}

// Per-fid char-parameter persistence.
//
// WIN_WRITE_CHAR_PARA (0x86) carries [fid_hi, fid_lo] + a 128-byte char-para
// blob that Windows asks the sensor to hold for that finger. After a match the
// driver re-reads it via WIN_READ_CHAR_PARA (0x87) and byte-compares it against
// the record (OnIdentityCheck) — so it must survive reboots and be kept per fid
// (one entry per enrolled finger). Store each blob in NVS keyed by fid.
#define MAFP_CP_NS "mafp_cp"

static void charpara_key(char *buf, size_t n, uint16_t fid) {
  snprintf(buf, n, "cp%u", (unsigned)fid);
}

static void charpara_store(uint16_t fid, const uint8_t *data, size_t len) {
  nvs_handle_t h;
  if (nvs_open(MAFP_CP_NS, NVS_READWRITE, &h) != ESP_OK) return;
  char key[16];
  charpara_key(key, sizeof(key), fid);
  if (nvs_set_blob(h, key, data, len) == ESP_OK) nvs_commit(h);
  nvs_close(h);
}

// Fill out[0..outlen) with the stored char-para for fid; returns false (leaving
// out untouched) when nothing is stored, so the caller's zero-fill stands and
// the identity check cleanly fails for an unknown finger.
static bool charpara_load(uint16_t fid, uint8_t *out, size_t outlen) {
  nvs_handle_t h;
  if (nvs_open(MAFP_CP_NS, NVS_READONLY, &h) != ESP_OK) return false;
  char key[16];
  charpara_key(key, sizeof(key), fid);
  size_t len = outlen;
  esp_err_t e = nvs_get_blob(h, key, out, &len);
  nvs_close(h);
  return e == ESP_OK;
}

static void charpara_erase(uint16_t fid) {
  nvs_handle_t h;
  if (nvs_open(MAFP_CP_NS, NVS_READWRITE, &h) != ESP_OK) return;
  char key[16];
  charpara_key(key, sizeof(key), fid);
  if (nvs_erase_key(h, key) == ESP_OK) nvs_commit(h);
  nvs_close(h);
}

static void charpara_erase_all(void) {
  nvs_handle_t h;
  if (nvs_open(MAFP_CP_NS, NVS_READWRITE, &h) != ESP_OK) return;
  nvs_erase_all(h);
  nvs_commit(h);
  nvs_close(h);
}

static void handle_command(uint8_t opcode, const uint8_t *params, size_t param_len) {
  switch (opcode) {
    case OP_MMI_TEST_ITEM:
      // Sensor "MMI test / startup" register access. The driver validates the
      // reply length against a per-sub-command expectation, so we must answer
      // locally rather than forward to the ZW101 (which cannot).
      //  - sub-command 0x07 (GetStartUpResult): confirm + 5-byte cached-match
      //    record. Byte0 == 0 means "no cached match", which makes the driver
      //    skip the result shortcut and proceed to a live capture.
      //  - every other sub-command: confirm only (outlen 0).
      if (param_len == 1 && params[0] == 0x07) {
        // GetStartUpResult runs at the start of every CaptureDataAsync: use it
        // as the per-capture reset so TryExtract waits for a fresh finger.
        last_image_ok = false;
        const uint8_t no_match[5] = {0};   // byte0 = 0 → no cached match, live capture
        mafp_reply(0x00, no_match, sizeof(no_match));
      } else {
        mafp_reply(0x00, NULL, 0);
      }
      return;
    case OP_HANDSHAKE: {
      const uint8_t ma[2] = {'M', 'A'};
      mafp_reply(0x00, ma, sizeof(ma));
      return;
    }
    case OP_SLEEP:
      // The driver sleeps the sensor to arm hardware finger-wake. We keep the
      // ZW101 awake and use its touch GPIO as the wake source, so just ack.
      // Arg 1 (sleep/arm) also marks the start of a finger-wait: clear the
      // image-ready flag so the next TryExtract waits for a fresh touch.
      if (param_len == 1 && params[0] == 0x01) last_image_ok = false;
      mafp_reply(0x00, NULL, 0);
      return;
    case OP_ENROLL_BEGIN:
      // Capacity/begin check: report space available.
      mafp_reply(0x00, NULL, 0);
      return;
    case OP_EMPTY: {
      // Windows "remove all fingerprints" (OnRemoveAll) → actually clean the
      // ZW101 library and our char-para store, so stale templates from repeated
      // enrollments don't accumulate (per-finger DeleteChar has proven flaky).
      charpara_erase_all();
      uint8_t confirm = 0x01;
      size_t dl = 0;
      bool ok = fingerprint_raw_command(OP_EMPTY, NULL, 0, &confirm, NULL, &dl, 2000);
      mafp_reply(ok ? confirm : 0x01, NULL, 0);
      return;
    }
    case OP_GET_IMAGE: {
      // Forward the live capture and remember whether a finger image was taken,
      // so the TryExtract poll can report readiness without a second GEN_CHAR.
      uint8_t confirm = 0x02;
      size_t dl = 0;
      bool ok = fingerprint_raw_command(OP_GET_IMAGE, NULL, 0, &confirm, NULL, &dl, 1500);
      last_image_ok = ok && confirm == 0x00;
      mafp_reply(ok ? confirm : 0x02, NULL, 0);
      return;
    }
    case OP_TRY_EXTRACT:
      // Capture-loop readiness poll. 0x00 = a finger image is ready to extract
      // (the driver breaks its wait and runs OnUpdateEnrollment); non-zero = keep
      // waiting. We answer from the last GET_IMAGE rather than extracting here,
      // so the real GEN_CHAR happens once, in OnUpdateEnrollment (0x02).
      mafp_reply(last_image_ok ? 0x00 : 0x02, NULL, 0);
      return;
    case OP_GEN_CHAR: {
      // Per-sample feature extract. The driver's input byte is a 0-based index
      // (enrollment sample number, or 1 for OnVerifyStart).
      //
      // Enrollment: the ZW101 builds a template by merging CharBuffer 1 + 2
      // (RegModel), so only two captures matter. Windows sends ~8 samples with a
      // 0-based index; the first two (index 0, 1) are firm centre presses, the
      // later ones deliberate edge/reposition touches. Extract only the first two
      // into buffers 1 and 2 (like tinytouch's two-touch enroll) and acknowledge
      // the rest, so RegModel merges two clean captures, not first + last edge.
      //
      // Verify: not enrolling, so put the live finger in CharBuffer 1 — Match
      // (0x03) then compares live-in-1 against the template OP_MATCH_WITHFID
      // loads into CharBuffer 2, the direction tinytouch's matcher uses.
      uint8_t idx = (param_len >= 1) ? params[0] : 0;
      uint8_t buf_id;
      if (enrolling) {
        if (idx >= 2) {
          mafp_reply(0x00, NULL, 0);   // keep buffers 1 & 2; accept the sample
          return;
        }
        buf_id = (idx == 0) ? 1 : 2;
      } else {
        buf_id = 1;                    // verify live finger → CharBuffer 1
      }
      // The driver gives this one shot per touch, but a single captured frame is
      // often too marginal to extract (ZW101 returns conf 0x01/0x06/0x07). Try
      // the image the capture loop already took first, then re-capture at most a
      // couple of times. Keep timeouts short: handle_command runs on the USB
      // stack, so a long block here stalls the whole pipeline and suspends the
      // device.
      uint8_t confirm = 0x01;
      size_t dl = 0;
      bool ok = fingerprint_raw_command(OP_GEN_CHAR, &buf_id, 1, &confirm, NULL, &dl, 1000);
      for (int attempt = 0; (!ok || confirm != 0x00) && attempt < 2; attempt++) {
        uint8_t ic = 0x02;
        size_t idl = 0;
        fingerprint_raw_command(OP_GET_IMAGE, NULL, 0, &ic, NULL, &idl, 400);
        if (ic != 0x00) break;      // finger gone; report the failure
        confirm = 0x01;
        dl = 0;
        ok = fingerprint_raw_command(OP_GEN_CHAR, &buf_id, 1, &confirm, NULL, &dl, 1000);
      }
      mafp_reply((ok && confirm == 0x00) ? 0x00 : 0x01, NULL, 0);
      return;
    }
    case OP_MATCH_WITHFID: {
      // MAFP verify: does the live finger (CharBuffer 1, from OnVerifyStart) match
      // the stored template whose fid is the 2-byte big-endian param?
      //
      // The ZW101 has no match-with-fid. LoadChar(fid)+Match(0x03) was unreliable:
      // it scored correctly only for slot 0 and rejected every higher slot, so a
      // second enrolled finger never matched. Search (0x04) scores every slot
      // correctly, so match with a 1-slot Search over exactly this fid: it
      // compares CharBuffer 1 against the stored template at `fid` and reports a
      // hit only when it clears the module's threshold. 0x00 = match.
      if (param_len < 2) { mafp_reply(0x09, NULL, 0); return; }
      uint8_t srch[5] = { 0x01, params[0], params[1], 0x00, 0x01 };  // buf1, [fid], 1 slot
      uint8_t confirm = 0x01;
      uint8_t data[8] = {0};
      size_t dl = sizeof(data);
      bool ok = fingerprint_raw_command(OP_SEARCH, srch, sizeof(srch), &confirm,
                                        data, &dl, 2000);
      mafp_reply((ok && confirm == 0x00) ? 0x00 : 0x09, NULL, 0);
      return;
    }
    case OP_WIN_HANDSHAKE:
      handle_win_handshake();
      return;
    case OP_WIN_WRITE_CHAR_PARA:
      // Blob = [fid_hi, fid_lo] + 128-byte char-para. Persist the char-para in
      // NVS under its fid so it survives reboots and multiple fingers coexist.
      char_para_len = param_len <= sizeof(char_para) ? param_len : sizeof(char_para);
      memcpy(char_para, params, char_para_len);
      if (param_len > 2) {
        uint16_t fid = ((uint16_t)params[0] << 8) | params[1];
        size_t cplen = param_len - 2;
        if (cplen > 0x80) cplen = 0x80;
        charpara_store(fid, params + 2, cplen);
      }
      mafp_reply(0x00, NULL, 0);
      return;
    case OP_WIN_READ_CHAR_PARA: {
      // The driver reads a fixed 0x80 (128)-byte char-parameter block and, after
      // a match, byte-compares it against the record's stored char-para
      // (OnIdentityCheck). Input is the 2-byte fid; return that finger's stored
      // 128-byte char-para from NVS (the body of its 0x86 blob). A wrong length
      // fails the driver's length check; wrong/absent contents fail the identity
      // check even though the fingerprint matched.
      uint8_t para[0x80];
      memset(para, 0, sizeof(para));
      if (param_len >= 2) {
        uint16_t fid = ((uint16_t)params[0] << 8) | params[1];
        charpara_load(fid, para, sizeof(para));   // leaves zeros if unknown
      }
      mafp_reply(0x00, para, sizeof(para));
      return;
    }
    default: {
      // Track enrollment span so GEN_CHAR can route verify vs enroll captures:
      // READ_INDEX_TABLE (0x1f) opens it, StoreChar (0x06) closes it.
      if (opcode == OP_READ_INDEX_TABLE) enrolling = true;
      else if (opcode == OP_STORE_CHAR)  enrolling = false;
      else if (opcode == OP_DELETE_CHAR && param_len >= 2) {
        // DeleteChar [pageID_hi, pageID_lo, count_hi, count_lo]: drop the stored
        // char-para for every removed fid so NVS never keeps a stale blob that a
        // later finger reusing the slot could match against.
        uint16_t fid = ((uint16_t)params[0] << 8) | params[1];
        uint16_t count = (param_len >= 4) ? (((uint16_t)params[2] << 8) | params[3]) : 1;
        if (count == 0) count = 1;
        for (uint16_t i = 0; i < count; i++) charpara_erase((uint16_t)(fid + i));
      }
      // Shared EF01 opcode (READ_INDEX_TABLE 0x1f, RegModel 0x05, StoreChar 0x06,
      // etc.): forward to the ZW101 and relay its response verbatim.
      uint8_t confirm = 0x01;
      uint8_t data[256];
      size_t data_len = sizeof(data);
      bool ok = fingerprint_raw_command(opcode, params, param_len, &confirm,
                                        data, &data_len, 3000);
      if (!ok) {
        ESP_LOGW(TAG, "forward op 0x%02x failed", opcode);
        mafp_reply(0x01, NULL, 0);   // generic sensor error
        return;
      }
      mafp_reply(confirm, data, data_len);
      return;
    }
  }
}

// Parse and dispatch every complete EF01 command frame buffered in rx_buf.
static void mafp_drain(void) {
  size_t off = 0;
  while (rx_len - off >= EF01_HDR_LEN) {
    const uint8_t *f = rx_buf + off;
    if (f[0] != EF01_H0 || f[1] != EF01_H1) { off++; continue; }
    uint16_t len = ((uint16_t)f[7] << 8) | f[8];
    if (len < 2) { off++; continue; }
    size_t frame_len = EF01_HDR_LEN + len;
    if (frame_len > MAFP_BUF_SIZE) { off = rx_len; break; }
    if (rx_len - off < frame_len) break;   // wait for the rest

    if (f[6] == EF01_PID_CMD) {
      size_t payload_len = (size_t)len - 2;   // minus checksum
      if (payload_len >= 1) handle_command(f[9], f + 10, payload_len - 1);
    }
    off += frame_len;
  }
  if (off >= rx_len) {
    rx_len = 0;
  } else if (off > 0) {
    memmove(rx_buf, rx_buf + off, rx_len - off);
    rx_len -= off;
  }
}

static uint16_t mafp_open(uint8_t rhport, tusb_desc_interface_t const *itf_desc,
                          uint16_t max_len) {
  if (itf_desc->bInterfaceClass != TUSB_CLASS_VENDOR_SPECIFIC ||
      itf_desc->bInterfaceSubClass != 0x01 ||
      itf_desc->bInterfaceProtocol != 0x01 ||
      itf_desc->bNumEndpoints != 3) {
    return 0;
  }
  uint16_t drv_len = sizeof(tusb_desc_interface_t) + 3 * sizeof(tusb_desc_endpoint_t);
  if (max_len < drv_len) return 0;

  uint8_t const *p = (uint8_t const *)itf_desc + sizeof(tusb_desc_interface_t);
  for (int i = 0; i < 3; i++) {
    tusb_desc_endpoint_t const *ep = (tusb_desc_endpoint_t const *)p;
    if (!usbd_edpt_open(rhport, ep)) return 0;
    p += sizeof(tusb_desc_endpoint_t);
  }
  rhport_active = rhport;
  in_busy = false;
  rx_len = 0;
  iface_open = true;
  usbd_edpt_xfer(rhport, MAFP_EP_OUT, rx_packet, sizeof(rx_packet));
  return drv_len;
}

static void mafp_init(void) {
  rx_len = 0;
  in_busy = false;
}

static void mafp_reset(uint8_t rhport) {
  (void)rhport;
  rx_len = 0;
  in_busy = false;
  iface_open = false;
}

// The MAFP transport is all bulk EF01; we expose no class control requests.
// Stall anything class-targeted so TinyUSB does not call through a NULL.
static bool mafp_control_xfer_cb(uint8_t rhport, uint8_t stage,
                                 tusb_control_request_t const *request) {
  (void)rhport;
  (void)stage;
  (void)request;
  return false;
}

static bool mafp_xfer_cb(uint8_t rhport, uint8_t ep_addr, xfer_result_t result,
                         uint32_t xferred) {
  if (result != XFER_RESULT_SUCCESS) {
    if (ep_addr == MAFP_EP_IN) in_busy = false;
    usbd_edpt_xfer(rhport, MAFP_EP_OUT, rx_packet, sizeof(rx_packet));
    return true;
  }
  if (ep_addr == MAFP_EP_OUT) {
    if (xferred <= sizeof(rx_packet) && xferred <= MAFP_BUF_SIZE - rx_len) {
      memcpy(rx_buf + rx_len, rx_packet, xferred);
      rx_len += xferred;
      mafp_drain();
    } else {
      rx_len = 0;
    }
    usbd_edpt_xfer(rhport, MAFP_EP_OUT, rx_packet, sizeof(rx_packet));
  } else if (ep_addr == MAFP_EP_IN) {
    in_busy = false;
  }
  return true;
}

usbd_class_driver_t const mafp_class_driver = {
#if CFG_TUSB_DEBUG >= 2
  .name = "MAFP",
#endif
  .init = mafp_init,
  .reset = mafp_reset,
  .open = mafp_open,
  .control_xfer_cb = mafp_control_xfer_cb,
  .xfer_cb = mafp_xfer_cb,
  .sof = NULL,
};

// In the Hello build this is the only personality, so it provides the single
// custom class driver TinyUSB asks for. (The PIV build's copy lives in
// usb_ccid.c, which is excluded from this build.)
usbd_class_driver_t const *usbd_app_driver_get_cb(uint8_t *driver_count) {
  *driver_count = 1;
  return &mafp_class_driver;
}

void usb_mafp_start(void) {
  tiny_touch_init_serial();
  tiny_touch_use_hello_descriptor();
  tinyusb_config_t tusb_cfg = TINYUSB_DEFAULT_CONFIG();
  tusb_cfg.descriptor.device = &tiny_touch_device_descriptor;
  tusb_cfg.descriptor.string = tiny_touch_string_descriptors;
  tusb_cfg.descriptor.string_count = tiny_touch_string_descriptor_count;
  tusb_cfg.descriptor.full_speed_config = tiny_touch_configuration_descriptor;
  ESP_ERROR_CHECK(tinyusb_driver_install(&tusb_cfg));
  xTaskCreate(mafp_finger_task, "mafp_finger", 3072, NULL, 3, NULL);
  ESP_LOGI(TAG, "MAFP (Windows Hello) personality started as 3274:8012");
}
