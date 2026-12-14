#define main led_regression_main
#include "led_test.c"
#undef main

static void follow(const char *event) {
  if (strcmp(event, "LIFT") == 0) reject_capture = true;
  if (strcmp(event, "TOUCH") == 0 || strcmp(event, "TOUCH_AGAIN") == 0) reject_capture = false;
}

int main(void) {
  defaults(&disk_config); have_config = true;
  device_config_init(); fingerprint_init();

  assert(fingerprint_count() == 0 && !fingerprint_claimed() && !have_profiles);
  assert(!fingerprint_is_only_finger(1));

  assert(fingerprint_enroll_finger(1, false, follow, NULL));
  assert(fingerprint_claimed() && disk_profiles.claimed == 1);
  assert(fingerprint_is_only_finger(1) && !fingerprint_is_only_finger(2));
  assert(fingerprint_enroll_finger(2, false, follow, NULL));
  assert(!fingerprint_is_only_finger(1) && !fingerprint_is_only_finger(2));

  assert(fingerprint_delete_finger(2));
  assert(fingerprint_is_only_finger(1));
  assert(!fingerprint_delete_finger(1) && !fingerprint_enroll_finger(1, true, follow, NULL));
  assert(sensor_templates == finger_profiles_block(1) && !profiles.pending);
  assert(fingerprint_enroll_finger(2, false, follow, NULL));
  wrong_count = true;
  assert(!fingerprint_is_only_finger(1));
  assert(!fingerprint_delete_finger(1) && !fingerprint_enroll_finger(1, true, follow, NULL));
  assert(sensor_templates == (finger_profiles_block(1) | finger_profiles_block(2)));
  wrong_count = false;
  assert(fingerprint_delete_finger(2));
  sensor_templates = 0;
  assert(fingerprint_count() == 0 && fingerprint_claimed());
  fingerprint_init();
  assert(fingerprint_claimed());

  assert(fingerprint_delete_all());
  assert(!fingerprint_claimed() && disk_profiles.claimed == 0);

  sensor_templates = finger_profiles_block(3);
  have_profiles = false;
  fingerprint_init();
  assert(fingerprint_count() == 4 && fingerprint_claimed() && disk_profiles.claimed == 1);

  disk_profiles = (finger_profiles_t){.version = 1, .pending = finger_profiles_block(4)};
  sensor_templates = UINT64_C(1) << 13;
  fail_delete = 13;
  fingerprint_init();
  assert(fingerprint_count() == 1 && !fingerprint_claimed());
  fail_delete = -1;

  disk_profiles = (finger_profiles_t){.version = 2};
  fingerprint_init();
  assert(fingerprint_claimed());

  disk_profiles = (finger_profiles_t){.version = 1, .claimed = 1};
  sensor_templates = finger_profiles_block(1);
  fingerprint_init();
  reject_capture = false; load_commands = 0; search_confirm = 0x09;
  assert(poll_match_with_led().slot == 0 && load_commands == 0);
  search_confirm = 0x01;
  assert(poll_match_with_led().slot == 0 && load_commands == FINGER_TEMPLATE_LIMIT);
  search_confirm = 0; load_commands = 0;
  assert(poll_match_with_led().slot == 1 && load_commands == 0);
  return 0;
}
