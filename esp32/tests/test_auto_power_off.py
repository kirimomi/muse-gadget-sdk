# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Host tests for Issue #24 auto power-off menu, BLE/console command, and UI wiring."""

import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from host_sanitizers import sanitizer_flags  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MUSE = ROOT / "components/muse"


def extract_function(source: str, signature_prefix: str) -> str:
    start = source.index(signature_prefix)
    brace = source.index("{", start)
    depth = 1
    end = brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


class AutoPowerOffTest(unittest.TestCase):
    def compile_and_run(self, c_source: str):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test.c"
            out = Path(tmp) / "test"
            src.write_text(c_source)
            cmd = [
                *shlex.split(os.environ.get("CC", "cc")),
                "-std=gnu11",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-Wno-unused-function",
                "-Wno-unused-parameter",
                *sanitizer_flags(),
                "-include",
                str(ROOT / "tests/host_compat.h"),
                str(src),
                "-o",
                str(out),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            run = subprocess.run(
                [str(out)],
                capture_output=True,
                text=True,
                timeout=10,
                env={
                    **os.environ,
                    "ASAN_OPTIONS": "detect_leaks=0:abort_on_error=1",
                    "UBSAN_OPTIONS": "halt_on_error=1:print_stacktrace=1",
                },
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_menu_auto_off_stepping_and_visibility(self):
        menu = (MUSE / "muse_menu.c").read_text()
        settings_h = (MUSE / "muse_settings.h").read_text()
        allowed_fn = extract_function(settings_h, "static inline bool muse_auto_power_off_allowed(")
        items = re.search(r"typedef enum \{.*?\} item_t;", menu, re.S)[0]
        steps = re.search(r"static const int AUTO_OFF_STEPS\[\] = \{.*?\};", menu)[0]
        names = re.search(r"static const char \*const AUTO_OFF_NAMES\[\] = \{.*?\};", menu)[0]
        value_step_fn = extract_function(menu, "static int value_step(")
        auto_name_fn = extract_function(menu, "static const char *auto_off_name(")
        auto_step_fn = extract_function(menu, "static int auto_off_step(")
        item_shown_fn = extract_function(menu, "static bool item_shown(")

        source = (
            r"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>
#define COUNT(a) ((int)(sizeof(a) / sizeof((a)[0])))
typedef struct { int (*power_off)(void); } muse_board_t;
static int dummy_off(void) { return 0; }
static muse_board_t s_with_off = { .power_off = dummy_off };
static muse_board_t s_without_off = { .power_off = NULL };
static const muse_board_t *muse_board = &s_with_off;
"""
            + items
            + "\n"
            + allowed_fn
            + "\n"
            + steps
            + "\n"
            + names
            + "\n"
            + value_step_fn
            + "\n"
            + auto_name_fn
            + "\n"
            + auto_step_fn
            + "\n"
            + item_shown_fn
            + r"""
int main(void) {
    /* Visibility follows muse_board->power_off. */
    muse_board = &s_with_off;
    assert(item_shown(ITEM_AUTO_OFF));
    muse_board = &s_without_off;
    assert(!item_shown(ITEM_AUTO_OFF));

    /* Labels match choices. */
    assert(!strcmp(auto_off_name(0), "Never"));
    assert(!strcmp(auto_off_name(300), "5 min"));
    assert(!strcmp(auto_off_name(600), "10 min"));
    assert(!strcmp(auto_off_name(1800), "30 min"));
    assert(!strcmp(auto_off_name(3600), "60 min"));
    assert(!strcmp(auto_off_name(42), "Custom"));

    /* With default sleep_s=120: all choices are reachable in both directions. */
    assert(auto_off_step(0, 120, 1) == 300);
    assert(auto_off_step(300, 120, 1) == 600);
    assert(auto_off_step(600, 120, 1) == 1800);
    assert(auto_off_step(1800, 120, 1) == 3600);
    assert(auto_off_step(3600, 120, 1) == 0);
    assert(auto_off_step(0, 120, -1) == 3600);

    /* With sleep_s=300 (5 min): 5 min is skipped so screen timeout runs first. */
    assert(auto_off_step(0, 300, 1) == 600);
    assert(auto_off_step(600, 300, -1) == 0);

    /* With sleep_s=600 (10 min on StickS3): 5 min and 10 min are both skipped. */
    assert(auto_off_step(0, 600, 1) == 1800);
    assert(auto_off_step(1800, 600, 1) == 3600);
    assert(auto_off_step(3600, 600, 1) == 0);
    assert(auto_off_step(300, 600, 1) == 1800);
    assert(auto_off_step(1800, 600, -1) == 0);

    /* With sleep_s=0 (Never): all choices are reachable. */
    assert(auto_off_step(0, 0, 1) == 300);

    /* With sleep_s=3600: only Never (0) is allowed. */
    assert(auto_off_step(0, 3600, 1) == 0);
    return 0;
}
"""
        )
        self.compile_and_run(source)

    def test_ble_and_console_auto_power_off_command_and_status(self):
        ble_src = (MUSE / "muse_ble.c").read_text()
        status_block = extract_function(ble_src, "static int build_status(")
        parse_int_block = extract_function(ble_src, "static bool parse_int(")
        cmd_block = extract_function(ble_src, "static void run_command(")

        source = (
            r"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_ERR_INVALID_SIZE 1
#define MUSE_SSID_MAX 32
#define MUSE_PASS_MAX 64
#define MUSE_HOST_MAX 63
#define MUSE_VM_MAX 63
#define MUSE_TOKEN_MAX 1023
#define MUSE_MIC_GAIN_MAX 36
#define MUSE_AUTO_POWER_OFF_MAX_S 3600
#define MUSE_VOL_BY_PHONE 1
#define MUSE_BIG_CAPS 0
#define CONFIG_MUSE_GEMINI_TTS 0
#define CONFIG_MUSE_CORES3_CAMERA 0
#define CONFIG_MUSE_BOARD_WXM_WG1200 0
#define CONFIG_MUSE_MOTION_GESTURES 0

typedef enum { MUSE_LINE_WIRED = 0, MUSE_LINE_WIRELESS = 1 } muse_line_origin_t;
typedef struct { int state; char ssid[33]; char ip[16]; int rssi; } muse_wifi_status_t;
typedef struct { int state; } muse_chat_status_t;
typedef struct { int battery_pct; } muse_power_t;
typedef struct { const char *version; } esp_app_desc_t;

static char s_name[32] = "MuseGadget-test";
static char s_last[128] = "";
static bool s_token_parts = false;
static char *s_token_buf = NULL;
static char s_pending_ssid[MUSE_SSID_MAX + 1];
static char s_pending_pass[MUSE_PASS_MAX + 1];
static int64_t s_window_until_us = 0;

static void muse_wifi_status(muse_wifi_status_t *w) { memset(w, 0, sizeof(*w)); }
static const char *wifi_state_name(int s) { (void)s; return "connected"; }
static void muse_chat_status(muse_chat_status_t *h) { memset(h, 0, sizeof(*h)); }
static const char *muse_chat_state_name(int s) { (void)s; return "online"; }
static muse_power_t muse_state_power(void) { return (muse_power_t){ .battery_pct = 80 }; }
static const esp_app_desc_t *esp_app_get_description(void) { static const esp_app_desc_t d = { "1.0" }; return &d; }
static bool muse_link_vm_linked(void) { return true; }
static int muse_link_state(void) { return 0; }
static const char *muse_link_state_name(int s) { (void)s; return "online"; }
static void json_str(char *out, size_t n, const char *in) { snprintf(out, n, "%s", in); }
static void mbedtls_platform_zeroize(void *p, size_t n) { memset(p, 0, n); }
static void *heap_caps_calloc(size_t n, size_t sz, int caps) { (void)caps; return calloc(n, sz); }
static int64_t esp_timer_get_time(void) { return 0; }
static bool set_up(void) { return true; }
static bool muse_ble_gate_allows(const char *cmd, bool su, bool tp, int64_t now, int64_t until) {
    (void)cmd; (void)su; (void)tp; (void)now; (void)until; return true;
}
static bool muse_ble_setup_window_open(void) { return false; }
static void forget_link_secrets(void) {}
static void forget_pending_wifi(void) {}
static void token_drop(void) {}
static const char *token_save(void) { return "ok"; }
static void report(const char *cmd, const char *v, const char *res) {
    (void)v; snprintf(s_last, sizeof(s_last), "%s: %s", cmd, res);
}

static bool muse_settings_wifi_on(void) { return true; }
static void muse_settings_server_host(char out[MUSE_HOST_MAX + 1]) { strcpy(out, "hatch.metaaivm.com"); }
static void muse_settings_vm_id(char out[MUSE_VM_MAX + 1]) { out[0] = '\0'; }
static size_t muse_settings_device_token_len(void) { return 1; }
static int muse_settings_volume(void) { return 80; }
static bool muse_settings_speaker_on(void) { return true; }
static int muse_settings_mic_gain(void) { return 30; }
static int muse_settings_brightness(void) { return 100; }
static int muse_settings_brightness_min(void) { return 10; }
static int muse_settings_sleep_s(void) { return 120; }
static int s_auto_off_s = 0;
static int muse_settings_auto_power_off_s(void) { return s_auto_off_s; }
static void muse_settings_set_wifi_on(bool on) { (void)on; }
static void muse_settings_set_wifi(const char *s, const char *p) { (void)s; (void)p; }
static void muse_wifi_forget(const char *s) { (void)s; }
static bool muse_settings_set_server_host(const char *h) { (void)h; return true; }
static void muse_settings_set_vm_id(const char *v) { (void)v; }
static esp_err_t muse_settings_set_device_token(const char *t, bool a) { (void)t; (void)a; return ESP_OK; }
static void muse_chat_test(void) {}
static void muse_voice_request_loopback(void) {}
static void muse_settings_set_volume_by(int v, int by) { (void)v; (void)by; }
static void muse_settings_set_speaker_on_by(int v, int by) { (void)v; (void)by; }
static void muse_settings_set_mic_gain(int v) { (void)v; }
static void muse_settings_set_brightness(int v) { (void)v; }
static void muse_settings_set_sleep_s(int v) { (void)v; }
static void muse_settings_set_auto_power_off_s(int v) { s_auto_off_s = v; }
"""
            + status_block
            + "\n"
            + parse_int_block
            + "\n"
            + cmd_block
            + r"""
static void send(const char *line) {
    char buf[64];
    snprintf(buf, sizeof(buf), "%s", line);
    run_command(buf, MUSE_LINE_WIRED);
}

int main(void) {
    char json[512];
    build_status(json, sizeof(json));
    assert(strstr(json, "\"auto_power_off\":0") != NULL);

    send("auto_power_off=600");
    assert(!strcmp(s_last, "auto_power_off: ok") && s_auto_off_s == 600);
    build_status(json, sizeof(json));
    assert(strstr(json, "\"auto_power_off\":600") != NULL);

    send("auto_power_off=3600");
    assert(!strcmp(s_last, "auto_power_off: ok") && s_auto_off_s == 3600);

    send("auto_power_off=0");
    assert(!strcmp(s_last, "auto_power_off: ok") && s_auto_off_s == 0);

    send("auto_power_off=3601");
    assert(strstr(s_last, "error:") != NULL && s_auto_off_s == 0);

    send("auto_power_off=-5");
    assert(strstr(s_last, "error:") != NULL && s_auto_off_s == 0);
    return 0;
}
"""
        )
        self.compile_and_run(source)

    def test_touch_ui_and_boards_reuse_existing_power_off(self):
        ui = (MUSE / "muse_settings_ui.c").read_text()
        self.assertIn("AUTO_OFF_CHOICES[] = { 0, 300, 600, 1800, 3600 }", ui)
        self.assertIn("muse_settings_auto_power_off_s", ui)
        self.assertIn("muse_settings_set_auto_power_off_s", ui)
        self.assertIn("muse_auto_power_off_allowed", ui)
        self.assertIn("LV_STATE_DISABLED", ui)

        sticks3 = (MUSE / "boards/board_m5stack_sticks3.c").read_text()
        cores3 = (MUSE / "boards/board_m5stack_cores3.c").read_text()
        self.assertIn(".power_off = power_off", sticks3)
        self.assertIn(".power_off = power_off", cores3)


if __name__ == "__main__":
    unittest.main()
