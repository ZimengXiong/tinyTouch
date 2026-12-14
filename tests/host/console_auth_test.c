#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define AUTH_WINDOW_US (120LL * 1000000LL)
#define ESP_OK 0
#define TOKEN_A "0123456789abcdef0123456789abcdef"
#define TOKEN_B "fedcba9876543210fedcba9876543210"

static int64_t clock_us = 1000000, authorized_until;
static char last_reply[128], steps[64];
static int sensor_count = 2;
static bool claimed = true, finger_matches = true, erase_fails, sensor_delete_fails;
static unsigned presence_grants, prompts;

static int64_t esp_timer_get_time(void) { return clock_us; }
static void reply(const char *line) { snprintf(last_reply, sizeof(last_reply), "%s", line); }
static void wipe(void *data, size_t length) { memset(data, 0, length); }
static void touch_prompt(void) { prompts++; }
static int fingerprint_count(void) { return sensor_count; }
static bool fingerprint_claimed(void) { return claimed; }
static bool fingerprint_authorize_prompted(void (*prompt)(void)) {
  prompt();
  if (!finger_matches) clock_us += 7000000;
  return finger_matches;
}
static void piv_note_configuration_presence(void) { presence_grants++; }
static void step(char name) { size_t used = strlen(steps); steps[used] = name; steps[used + 1] = '\0'; }
static int nvs_flash_erase(void) { step('E'); return erase_fails ? -1 : ESP_OK; }
static int nvs_flash_init(void) { step('I'); return ESP_OK; }
static bool device_config_factory_reset(void) { step('C'); return true; }
static void piv_reload_keys(void) { step('P'); }
static bool fingerprint_delete_all(void) {
  step('F');
  if (sensor_delete_fails) return false;
  sensor_count = 0; claimed = false; return true;
}
#include "console_auth_under_test.h"

static bool protected_command_allowed(const char *text) {
  char line[96]; snprintf(line, sizeof(line), "%s", text);
  char *command = take_command_token(line);
  assert(strcmp(command, "SET MODE HID") == 0);
  bool allowed = require_authorized();
  command_has_token = false;
  return allowed;
}

static void expect(const char *text) {
  if (strcmp(last_reply, text) != 0) { fprintf(stderr, "got: %s\nwant: %s\n", last_reply, text); abort(); }
}

int main(void) {
  (void)parse_u32;
  assert(!protected_command_allowed("SET MODE HID")); expect("ERR LOCKED run=AUTH");
  authorize(TOKEN_A); expect("OK AUTH");
  assert(prompts == 1 && presence_grants == 0);
  assert(protected_command_allowed("@" TOKEN_A " SET MODE HID"));
  assert(!protected_command_allowed("SET MODE HID")); expect("ERR LOCKED run=AUTH");
  assert(!protected_command_allowed("@" TOKEN_B " SET MODE HID"));
  assert(!protected_command_allowed("@0123456789abcdef SET MODE HID"));
  assert(protected_command_allowed("@" TOKEN_A " SET MODE HID"));
  clock_us += AUTH_WINDOW_US;
  assert(!protected_command_allowed("@" TOKEN_A " SET MODE HID"));

  authorize(TOKEN_A " PIV"); expect("OK AUTH"); assert(presence_grants == 1);
  authorize(""); expect("OK AUTH"); assert(presence_grants == 2);
  assert(protected_command_allowed("SET MODE HID"));
  assert(protected_command_allowed("@" TOKEN_B " SET MODE HID"));
  const char *malformed[] = {"0123", TOKEN_A " HID", TOKEN_A " ", "0123456789abcdef0123456789abcdeg", TOKEN_A "00"};
  for (unsigned i = 0; i < sizeof(malformed) / sizeof(malformed[0]); i++) {
    authorize(malformed[i]); expect("ERR AUTH token");
  }
  assert(protected_command_allowed("SET MODE HID"));

  authorize(TOKEN_A); revoke_authorization();
  assert(!protected_command_allowed("@" TOKEN_A " SET MODE HID"));
  assert(!protected_command_allowed("SET MODE HID"));

  finger_matches = false;
  authorize(TOKEN_A); expect("ERR AUTH no_match");
  authorize(TOKEN_A); expect("ERR AUTH no_match");
  authorize(TOKEN_A); expect("ERR AUTH no_match");
  unsigned asked = prompts;
  authorize(TOKEN_A); expect("ERR AUTH throttled wait=15"); assert(prompts == asked);
  clock_us += 14000000; authorize(TOKEN_A); expect("ERR AUTH throttled wait=1");
  clock_us += 1000000; authorize(TOKEN_A); expect("ERR AUTH no_match");
  authorize(TOKEN_A); expect("ERR AUTH throttled wait=30");
  assert(auth_retry_delay_us(2) == 0 && auth_retry_delay_us(7) == 240000000LL);
  assert(auth_retry_delay_us(8) == 300000000LL && auth_retry_delay_us(1000) == 300000000LL);
  clock_us += 30000000; finger_matches = true;
  authorize(TOKEN_A); expect("OK AUTH"); assert(auth_failures == 0);
  finger_matches = false;
  authorize(TOKEN_A); expect("ERR AUTH no_match");
  authorize(TOKEN_A); expect("ERR AUTH no_match");
  finger_matches = true; revoke_authorization(); auth_failures = 0;

  sensor_count = -1; authorize(TOKEN_A); expect("ERR AUTH sensor=offline");
  assert(auth_failures == 0);

  sensor_count = 0; claimed = false; asked = prompts;
  authorize(TOKEN_A); expect("OK AUTH first_setup=1"); assert(prompts == asked);
  assert(protected_command_allowed("@" TOKEN_A " SET MODE HID"));
  revoke_authorization();

  claimed = true;
  authorize(TOKEN_A); expect("ERR AUTH reset_required");
  authorize(""); expect("ERR AUTH reset_required");
  assert(!protected_command_allowed("SET MODE HID"));
  factory_reset(); expect("OK RESET FACTORY");
  assert(strcmp(steps, "EICPF") == 0);
  assert(!claimed);

  sensor_count = 1; claimed = true; steps[0] = '\0';
  factory_reset(); expect("ERR LOCKED run=AUTH"); assert(!steps[0]);
  sensor_count = -1; factory_reset(); expect("ERR LOCKED run=AUTH"); assert(!steps[0]);
  sensor_count = 1;
  authorize(TOKEN_A);
  assert(!protected_command_allowed("SET MODE HID"));
  char reset_line[] = "@" TOKEN_A " RESET FACTORY";
  assert(strcmp(take_command_token(reset_line), "RESET FACTORY") == 0);
  sensor_count = -1; factory_reset(); expect("ERR RESET FACTORY"); assert(!steps[0]);
  sensor_count = 1;
  erase_fails = true; factory_reset(); expect("ERR RESET FACTORY");
  assert(strcmp(steps, "E") == 0 && sensor_count == 1);
  erase_fails = false; steps[0] = '\0';
  sensor_delete_fails = true; factory_reset(); expect("ERR RESET FACTORY");
  assert(strcmp(steps, "EICPF") == 0 && sensor_count == 1);
  sensor_delete_fails = false; steps[0] = '\0';
  factory_reset(); expect("OK RESET FACTORY");
  command_has_token = false;
  assert(authorized_until == 0 && !auth_token[0]);
  return 0;
}
