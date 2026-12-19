# Sources shared by every personality.
set(tinytouch_srcs
  "main.c"
  "device_config.c"
  "fingerprint.c"
  "finger_profiles.c"
  "usb_descriptors.c"
)
if(TINYTOUCH_HELLO_BUILD)
  # Windows Hello personality: a single vendor EF01 interface. The PIV/HID/CDC
  # sources are left out because their classes are disabled in tusb_config.h.
  list(APPEND tinytouch_srcs "usb_mafp.c")
else()
  list(APPEND tinytouch_srcs
    "config_console.c"
    "firmware_update.c"
    "piv.c"
    "touch_pin_hid.c"
    "usb_ccid.c"
  )
endif()

idf_component_register(
  SRCS ${tinytouch_srcs}
  INCLUDE_DIRS "."
  REQUIRES app_update driver esp_partition esp_timer esp_tinyusb mbedtls nvs_flash
  PRIV_REQUIRES esp_driver_uart
)

target_compile_definitions(
  ${COMPONENT_LIB} PRIVATE
  TINYTOUCH_FIRMWARE_VERSION="${TINYTOUCH_VERSION}"
  TINYTOUCH_BUILD_ID="${TINYTOUCH_BUILD_ID}"
  TINYTOUCH_PROTOCOL_VERSION=6
)

if(TINYTOUCH_DEVELOPMENT_SKIP_FINGERPRINT_AUTH)
  target_compile_definitions(${COMPONENT_LIB} PRIVATE
    TINYTOUCH_DEVELOPMENT_SKIP_FINGERPRINT_AUTH=1)
endif()

if(TINYTOUCH_RECOVERY_BUILD)
  target_compile_definitions(${COMPONENT_LIB} PRIVATE TINYTOUCH_RECOVERY_BUILD=1)
endif()

if(TINYTOUCH_HELLO_BUILD)
  target_compile_definitions(${COMPONENT_LIB} PRIVATE TINYTOUCH_HELLO_BUILD=1)
endif()
