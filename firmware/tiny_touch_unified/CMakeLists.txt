cmake_minimum_required(VERSION 3.16)

# Local hardware recovery only. Release builds leave this OFF and therefore
# require a matching enrolled fingerprint for every protected operation.
option(TINYTOUCH_DEVELOPMENT_SKIP_FINGERPRINT_AUTH
       "Allow local development firmware to bypass fingerprint authorization"
       OFF)
option(TINYTOUCH_RECOVERY_BUILD
       "Build one-time firmware that clears the fingerprint sensor and device state"
       OFF)
option(TINYTOUCH_HELLO_BUILD
       "Build the Windows Hello (MicroArray MAFP) USB personality instead of PIV/HID"
       OFF)

set(TINYTOUCH_VERSION_FILE "${CMAKE_CURRENT_LIST_DIR}/../../VERSION")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${TINYTOUCH_VERSION_FILE}")
file(READ "${TINYTOUCH_VERSION_FILE}" TINYTOUCH_VERSION)
string(STRIP "${TINYTOUCH_VERSION}" TINYTOUCH_VERSION)
set(PROJECT_VER "${TINYTOUCH_VERSION}")

# Release workflows can build a selected commit from a different workflow ref.
if(DEFINED ENV{RELEASE_COMMIT} AND NOT "$ENV{RELEASE_COMMIT}" STREQUAL "")
  string(SUBSTRING "$ENV{RELEASE_COMMIT}" 0 12 TINYTOUCH_BUILD_ID)
elseif(DEFINED ENV{GITHUB_SHA} AND NOT "$ENV{GITHUB_SHA}" STREQUAL "")
  string(SUBSTRING "$ENV{GITHUB_SHA}" 0 12 TINYTOUCH_BUILD_ID)
else()
  execute_process(
    COMMAND git rev-parse --short=12 HEAD
    WORKING_DIRECTORY "${CMAKE_CURRENT_LIST_DIR}/../.."
    OUTPUT_VARIABLE TINYTOUCH_BUILD_ID
    OUTPUT_STRIP_TRAILING_WHITESPACE
  )
endif()
if(NOT TINYTOUCH_BUILD_ID)
  set(TINYTOUCH_BUILD_ID "development")
endif()

include($ENV{IDF_PATH}/tools/cmake/project.cmake)

# The Hello personality changes CFG_TUD_* in tusb_config.h, which the TinyUSB
# component also includes, so the flag must be global and set before project()
# processes components, to keep those class counts consistent everywhere.
if(TINYTOUCH_HELLO_BUILD)
  idf_build_set_property(COMPILE_DEFINITIONS "TINYTOUCH_HELLO_BUILD=1" APPEND)
endif()
if(NOT (IDF_VERSION_MAJOR EQUAL 5 AND IDF_VERSION_MINOR EQUAL 3))
  message(FATAL_ERROR
    "tinyTouch requires ESP-IDF 5.3.x; found ${IDF_VERSION}. "
    "Install or select ESP-IDF 5.3 before building.")
endif()
project(tiny_touch_unified)
