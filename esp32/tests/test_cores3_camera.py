#!/usr/bin/env python3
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

"""components/muse/boards/cores3_camera.c (cores3_camera_harness.c, against a
scripted m5stack_core_s3 BSP, esp_video DVP device and esp_new_jpeg encoder),
plus CoreS3 camera build/SDK wiring checks."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from host_sanitizers import sanitizer_flags  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MUSE = ROOT / "components" / "muse"
BOARDS = MUSE / "boards"
TESTS = ROOT / "tests"
SANITIZE = ["-O1", "-g", *sanitizer_flags()]
ENV = {
    **os.environ,
    "ASAN_OPTIONS": "detect_leaks=0:abort_on_error=1",
    "UBSAN_OPTIONS": "halt_on_error=1:print_stacktrace=1",
}

# Every header the driver includes, each standing for the one fakes header.
HEADERS = (
    "bsp/m5stack_core_s3.h",
    "driver/i2c_master.h",
    "esp_cache.h",
    "esp_check.h",
    "esp_err.h",
    "esp_heap_caps.h",
    "esp_jpeg_enc.h",
    "esp_log.h",
    "esp_lv_adapter.h",
    "esp_timer.h",
    "esp_video_device.h",
    "esp_video_init.h",
    "esp_video_ioctl.h",
    "fcntl.h",
    "freertos/FreeRTOS.h",
    "freertos/task.h",
    "linux/videodev2.h",
    "mbedtls/base64.h",
    "muse_audio.h",
    "muse_settings.h",
    "muse_state.h",
    "sys/ioctl.h",
    "sys/mman.h",
    "unistd.h",
)

PHOTO_NOTE_STUBS = {
    "sdkconfig.h": "",
    "esp_err.h": "typedef int esp_err_t;\n#define ESP_OK 0\n",
    "esp_heap_caps.h": "#define MALLOC_CAP_SPIRAM 1\n#define MALLOC_CAP_8BIT 2\n",
    "esp_log.h": "#define ESP_LOGW(tag, ...) ((void)(tag))\n",
    "driver/i2c_master.h": "typedef void *i2c_master_bus_handle_t;\n",
    "freertos/FreeRTOS.h": """#pragma once
#include <stdint.h>
typedef int BaseType_t;
typedef unsigned UBaseType_t;
typedef uint32_t TickType_t;
typedef void *SemaphoreHandle_t;
typedef void *TaskHandle_t;
typedef void (*TaskFunction_t)(void *);
#define pdTRUE 1
#define pdFALSE 0
#define pdPASS 1
#define pdFAIL 0
#define pdMS_TO_TICKS(ms) ((TickType_t)(ms))
SemaphoreHandle_t xSemaphoreCreateBinary(void);
BaseType_t xSemaphoreTake(SemaphoreHandle_t s, TickType_t ticks);
BaseType_t xSemaphoreGive(SemaphoreHandle_t s);
BaseType_t xTaskCreateWithCaps(TaskFunction_t fn, const char *name, uint32_t stack, void *arg,
                               UBaseType_t prio, TaskHandle_t *handle, uint32_t caps);
void vTaskDeleteWithCaps(TaskHandle_t task);
""",
    "freertos/idf_additions.h": '#include "freertos/FreeRTOS.h"\n',
    "freertos/semphr.h": '#include "freertos/FreeRTOS.h"\n',
    "freertos/task.h": '#include "freertos/FreeRTOS.h"\n',
}


class CoreS3CameraTest(unittest.TestCase):
    def test_dvp_power_teardown_and_jpeg_fit(self) -> None:
        cc = shlex.split(os.environ.get("CC", "cc"))
        if not cc or shutil.which(cc[0]) is None:
            self.skipTest("C compiler not available")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name in HEADERS:
                (out / name).parent.mkdir(parents=True, exist_ok=True)
                (out / name).write_text('#include "cores3_camera_fakes.h"\n')
            binary = out / "cores3_camera_harness"
            proc = subprocess.run(
                [
                    *cc,
                    "-std=gnu11",
                    "-Wall",
                    "-Wextra",
                    "-Wno-sign-compare",
                    "-Werror",
                    *SANITIZE,
                    "-I",
                    str(out),
                    "-I",
                    str(TESTS),
                    "-I",
                    str(BOARDS),
                    "-I",
                    str(ROOT / "components" / "camera"),
                    str(TESTS / "cores3_camera_harness.c"),
                    str(BOARDS / "cores3_camera.c"),
                    str(ROOT / "components" / "camera" / "camera.c"),
                    "-o",
                    str(binary),
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = subprocess.run([str(binary)], capture_output=True, env=ENV)
            self.assertEqual((proc.returncode, proc.stdout), (0, b"ok\n"), proc.stderr.decode())

    def test_photo_notes_compile_for_cores3(self) -> None:
        cc = shlex.split(os.environ.get("CC", "cc"))
        if not cc or shutil.which(cc[0]) is None:
            self.skipTest("C compiler not available")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name, text in PHOTO_NOTE_STUBS.items():
                (out / name).parent.mkdir(parents=True, exist_ok=True)
                (out / name).write_text(text)
            harness = out / "cores3_photo_note_harness.c"
            harness.write_text(
                """
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "muse_photo_note.h"

static bool s_attached;
static uint32_t s_attached_note;
static int s_captures;
static int s_countdown;
static int s_countdown_ms = 500;
static TickType_t s_last_wait_ticks;
static char *s_jpeg;
static size_t s_jpeg_len;

bool muse_settings_photo_notes(void) { return true; }
int muse_settings_camera_countdown_ms(void) { return s_countdown_ms; }
uint32_t muse_chat_note_id(void) { return 42; }
bool muse_chat_attach_jpeg(char *b64, size_t len, uint32_t note) {
    s_attached = true;
    s_attached_note = note;
    s_jpeg = b64;
    s_jpeg_len = len;
    return true;
}
int cores3_camera_countdown(void) { return s_countdown; }
bool cores3_camera_capture(char **jpeg_base64, const char **error) {
    s_captures++;
    /* Verify muse_photo_note_label reflects the live countdown 3 -> 2 -> 1. */
    assert(strcmp(muse_photo_note_label(), "TAKING A PHOTO") == 0);
    s_countdown = 3;
    assert(strcmp(muse_photo_note_label(), "TAKING A PHOTO 3") == 0);
    s_countdown = 2;
    assert(strcmp(muse_photo_note_label(), "TAKING A PHOTO 2") == 0);
    s_countdown = 1;
    assert(strcmp(muse_photo_note_label(), "TAKING A PHOTO 1") == 0);
    s_countdown = 0;
    assert(strcmp(muse_photo_note_label(), "TAKING A PHOTO") == 0);
    *jpeg_base64 = strdup("/9j/AA==");
    *error = NULL;
    return true;
}

static int s_sem;
SemaphoreHandle_t xSemaphoreCreateBinary(void) { return &s_sem; }
BaseType_t xSemaphoreTake(SemaphoreHandle_t s, TickType_t ticks) {
    (void)s;
    if (ticks > 0) s_last_wait_ticks = ticks;
    if (s_sem > 0) { s_sem--; return pdTRUE; }
    return pdFALSE;
}
BaseType_t xSemaphoreGive(SemaphoreHandle_t s) { (void)s; s_sem++; return pdTRUE; }
BaseType_t xTaskCreateWithCaps(TaskFunction_t fn, const char *name, uint32_t stack, void *arg,
                               UBaseType_t prio, TaskHandle_t *handle, uint32_t caps) {
    (void)name; (void)stack; (void)prio; (void)handle; (void)caps;
    fn(arg);
    return pdPASS;
}
void vTaskDeleteWithCaps(TaskHandle_t task) { (void)task; }

int main(void) {
    muse_photo_note_begin(true);
    muse_photo_note_wait();
    assert(s_captures == 1 && s_attached && s_attached_note == 42);
    assert(s_last_wait_ticks == 6000);   /* floor for default countdown + capture + encode */
    assert(strcmp(s_jpeg, "/9j/AA==") == 0 && s_jpeg_len == 8);
    assert(strcmp(muse_photo_note_label(), "PHOTO TAKEN") == 0);
    free(s_jpeg);

    /* Longer configured countdown (3000 ms -> 9 s total) scales wait timeout. */
    s_countdown_ms = 3000;
    s_attached = false;
    muse_photo_note_begin(true);
    muse_photo_note_wait();
    assert(s_captures == 2 && s_attached && s_last_wait_ticks == 12000);
    free(s_jpeg);
    printf("ok\\n");
    return 0;
}
"""
            )
            binary = out / "cores3_photo_note"
            proc = subprocess.run(
                [
                    *cc,
                    "-std=gnu11",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    *SANITIZE,
                    "-DCONFIG_MUSE_PHOTO_NOTES=1",
                    "-DCONFIG_MUSE_CORES3_CAMERA=1",
                    "-I",
                    str(out),
                    "-I",
                    str(MUSE),
                    str(harness),
                    str(MUSE / "muse_photo_note.c"),
                    "-o",
                    str(binary),
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = subprocess.run([str(binary)], capture_output=True, env=ENV)
            self.assertEqual((proc.returncode, proc.stdout), (0, b"ok\n"), proc.stderr.decode())

    def test_sdk_and_board_wiring(self) -> None:
        cores3_cfg = (ROOT / "devices" / "sdkconfig.muse-m5stack-cores3").read_text()
        self.assertIn("CONFIG_MUSE_CJK_FONT=y", cores3_cfg)
        self.assertIn("CONFIG_MUSE_CJK_FONT_NOTO_JP=y", cores3_cfg)
        self.assertIn("CONFIG_MUSE_CORES3_CAMERA=y", cores3_cfg)
        self.assertIn("CONFIG_ESP_VIDEO_ENABLE_DVP_VIDEO_DEVICE=y", cores3_cfg)
        self.assertIn("CONFIG_CAM_CTRL_DVP_ENABLE=y", cores3_cfg)
        self.assertIn("CONFIG_CAM_CTRL_DVP_DMA_BUFFER_SIZE=16384", cores3_cfg)
        self.assertIn("CONFIG_CAM_CTRL_DVP_LOG_ENABLE=n", cores3_cfg)
        self.assertIn("CONFIG_CAM_CTRL_SPI_ENABLE=n", cores3_cfg)
        self.assertIn("CONFIG_MUSE_STATIC_BUFFERS_IN_PSRAM=y", cores3_cfg)
        self.assertIn("CONFIG_MUSE_STACKS_IN_PSRAM=y", cores3_cfg)
        self.assertIn("CONFIG_HOMEHUB_SETUP_TASKS_IN_PSRAM=y", cores3_cfg)
        self.assertIn("CONFIG_SPIRAM_MALLOC_ALWAYSINTERNAL=1024", cores3_cfg)
        self.assertIn("CONFIG_PM_ENABLE=y", cores3_cfg)
        self.assertIn("CONFIG_FREERTOS_USE_TICKLESS_IDLE=y", cores3_cfg)
        self.assertIn("CONFIG_BT_CTRL_MODEM_SLEEP=y", cores3_cfg)
        self.assertIn("CONFIG_BT_CTRL_MODEM_SLEEP_MODE_1=y", cores3_cfg)
        self.assertIn("CONFIG_BT_CTRL_LPCLK_SEL_MAIN_XTAL=y", cores3_cfg)
        self.assertIn("CONFIG_BT_CTRL_MAIN_XTAL_PU_DURING_LIGHT_SLEEP=y", cores3_cfg)
        self.assertIn("CONFIG_USJ_NO_AUTO_LS_ON_CONNECTION=y", cores3_cfg)
        self.assertIn("# CONFIG_PM_POWER_DOWN_CPU_IN_LIGHT_SLEEP is not set", cores3_cfg)
        self.assertIn("# CONFIG_ESP_SLEEP_GPIO_RESET_WORKAROUND is not set", cores3_cfg)
        self.assertIn("CONFIG_PM_LIGHT_SLEEP_CALLBACKS=y", cores3_cfg)
        self.assertIn("CONFIG_PM_PROFILING=y", cores3_cfg)
        self.assertIn("CONFIG_CAMERA_GC0308=y", cores3_cfg)
        self.assertIn("CONFIG_CAMERA_GC0308_DVP_YUV422_YUYV_640X480_16FPS=y", cores3_cfg)
        self.assertIn("CONFIG_CAMERA_GC0308_DVP_YUV422_YUYV_320X240_20FPS=n", cores3_cfg)
        self.assertIn("CONFIG_CAMERA_GC0308_DVP_DEFAULT_FMT_YUV422_YUYV_640X480_16FPS=y", cores3_cfg)

        lite_cfg = (ROOT / "devices" / "sdkconfig.muse-m5stack-cores3lite").read_text()
        self.assertNotIn("CONFIG_MUSE_CORES3_CAMERA=y", lite_cfg)

        kconfig = (MUSE / "Kconfig").read_text()
        self.assertIn("config MUSE_CORES3_CAMERA", kconfig)
        self.assertIn("depends on MUSE_BOARD_M5STACK_CORES3 && SPIRAM", kconfig)
        self.assertIn("config MUSE_CAMERA_COUNTDOWN_MS", kconfig)
        self.assertIn("range 100 3000", kconfig)
        self.assertIn("default 300", kconfig)

        cmake = (MUSE / "CMakeLists.txt").read_text()
        self.assertIn("boards/cores3_camera.c", cmake)

        deps = (MUSE / "idf_component.yml").read_text()
        self.assertIn("espressif/esp_new_jpeg:", deps)
        adapter_line = next(
            (line for line in deps.splitlines() if "m5stack_sticks3" in line),
            "",
        )
        self.assertIn('\\"m5stack_cores3\\"', adapter_line)
        self.assertIn('\\"m5stack_cores3lite\\"', adapter_line)

        board = (BOARDS / "board_m5stack_cores3.c").read_text()
        self.assertIn(".panel_sleep = panel_sleep,", board)
        self.assertIn(".display_pause = display_pause,", board)
        self.assertIn(".display_unlock = esp_lv_adapter_unlock,", board)
        self.assertIn("muse_lvgl_hold(MUSE_LVGL_HOLD_SCREEN, true)", board)
        self.assertIn("muse_lvgl_hold(MUSE_LVGL_HOLD_SCREEN, false)", board)
        self.assertIn("esp_lcd_panel_disp_sleep(s_panel, sleep)", board)
        self.assertNotIn("lvgl_port_stop", board)
        self.assertNotIn("bsp_display_start_with_config", board)

        app = (ROOT / "main" / "app.c").read_text()
        self.assertIn("CONFIG_MUSE_CORES3_CAMERA", app)
        self.assertIn("cores3_camera_capture", app)

        ctrl = (ROOT / "main" / "noise_control.cpp").read_text()
        self.assertIn("CONFIG_MUSE_CORES3_CAMERA", ctrl)

        ui = (MUSE / "muse_settings_ui.c").read_text()
        self.assertIn("#if CONFIG_MUSE_CORES3_CAMERA\nstatic lv_obj_t *s_cam_cd_sl, *s_cam_cd_val;\n#endif", ui)
        self.assertIn("#if CONFIG_MUSE_CORES3_CAMERA\nstatic void on_cam_cd(", ui)
        self.assertIn("When screen sleeps", ui)
        self.assertIn("Disconnect Wi-Fi", ui)
        self.assertIn("Audio power off", ui)
        self.assertIn("muse_settings_set_sleep_wifi_off", ui)
        self.assertIn("muse_settings_set_sleep_audio_off", ui)

        for fname in ("muse_ui.c", "muse_lang.c", "muse_subs.c"):
            src = (MUSE / fname).read_text()
            self.assertIn("#if CONFIG_MUSE_CJK_FONT_NOTO_JP", src, fname)
            self.assertIn("LV_FONT_DECLARE(muse_font_cjk_noto_jp_16)", src, fname)

    def test_camera_beep_and_shutter_audio(self) -> None:
        cc = shlex.split(os.environ.get("CC", "cc"))
        if not cc or shutil.which(cc[0]) is None:
            self.skipTest("C compiler not available")
        audio_fakes = r"""
#pragma once
#include <math.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_NO_MEM 0x101
#define ESP_ERR_INVALID_STATE 0x103
#define ESP_LOGI(tag, fmt, ...) do { (void)(tag); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define ESP_LOGI(tag, fmt, ...) do { (void)(tag); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define ESP_LOGW(tag, fmt, ...) do { (void)(tag); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define ESP_LOGE(tag, fmt, ...) do { (void)(tag); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define ESP_RETURN_ON_FALSE(c, err, tag, msg) do { if (!(c)) return (err); } while (0)
typedef enum { ESP_LOG_NONE, ESP_LOG_INFO } esp_log_level_t;
static inline esp_log_level_t esp_log_level_get(const char *t) { (void)t; return ESP_LOG_INFO; }
static inline void esp_log_level_set(const char *t, esp_log_level_t l) { (void)t; (void)l; }
#define MALLOC_CAP_SPIRAM (1u << 10)
#define MALLOC_CAP_8BIT (1u << 2)
#define MALLOC_CAP_INTERNAL (1u << 11)
#define MALLOC_CAP_DMA (1u << 3)
size_t heap_caps_get_free_size(unsigned caps);
size_t heap_caps_get_largest_free_block(unsigned caps);
void *heap_caps_malloc(size_t n, unsigned caps);
int64_t esp_timer_get_time(void);
typedef uint32_t TickType_t;
typedef void *SemaphoreHandle_t;
#define pdMS_TO_TICKS(ms) ((TickType_t)(ms))
#define portMAX_DELAY 0xffffffffu
#define pdTRUE 1
SemaphoreHandle_t xSemaphoreCreateMutex(void);
int xSemaphoreTake(SemaphoreHandle_t s, TickType_t t);
int xSemaphoreGive(SemaphoreHandle_t s);
void vTaskDelay(TickType_t t);
typedef void *esp_codec_dev_handle_t;
typedef struct { uint32_t sample_rate; uint8_t channel; uint8_t bits_per_sample; } esp_codec_dev_sample_info_t;
#define ESP_CODEC_DEV_OK 0
int esp_codec_dev_open(esp_codec_dev_handle_t h, esp_codec_dev_sample_info_t *fs);
int esp_codec_dev_close(esp_codec_dev_handle_t h);
int esp_codec_dev_read(esp_codec_dev_handle_t h, void *data, int len);
int esp_codec_dev_write(esp_codec_dev_handle_t h, void *data, int len);
int esp_codec_dev_set_out_vol(esp_codec_dev_handle_t h, int vol);
int esp_codec_dev_set_in_gain(esp_codec_dev_handle_t h, float db);
typedef int gpio_num_t;
typedef int lv_align_t;
typedef struct lv_display lv_display_t;
typedef struct lv_indev lv_indev_t;
"""
        audio_harness = r"""
#include <assert.h>
#include <stdlib.h>
#include <string.h>
#include "muse_audio.h"
#include "muse_board.h"
#include "muse_settings.h"

static int s_dev_spk = 1, s_dev_mic = 2;
static bool s_speaker_on = true;
static int16_t s_captured[4096];
static size_t s_captured_frames;
static int s_mutex_id;

size_t heap_caps_get_free_size(unsigned caps) { (void)caps; return 100000; }
size_t heap_caps_get_largest_free_block(unsigned caps) { (void)caps; return 50000; }
void *heap_caps_malloc(size_t n, unsigned caps) { (void)caps; return malloc(n); }
int64_t esp_timer_get_time(void) { return 0; }
SemaphoreHandle_t xSemaphoreCreateMutex(void) { return (void *)(uintptr_t)(++s_mutex_id); }
int xSemaphoreTake(SemaphoreHandle_t s, TickType_t t) { (void)s; (void)t; return pdTRUE; }
int xSemaphoreGive(SemaphoreHandle_t s) { (void)s; return pdTRUE; }
void vTaskDelay(TickType_t t) { (void)t; }
int esp_codec_dev_open(esp_codec_dev_handle_t h, esp_codec_dev_sample_info_t *fs) { (void)h; (void)fs; return ESP_CODEC_DEV_OK; }
int esp_codec_dev_close(esp_codec_dev_handle_t h) { (void)h; return ESP_CODEC_DEV_OK; }
int esp_codec_dev_read(esp_codec_dev_handle_t h, void *d, int len) { (void)h; memset(d, 0, (size_t)len); return ESP_CODEC_DEV_OK; }
int esp_codec_dev_set_out_vol(esp_codec_dev_handle_t h, int v) { (void)h; (void)v; return ESP_CODEC_DEV_OK; }
int esp_codec_dev_set_in_gain(esp_codec_dev_handle_t h, float db) { (void)h; (void)db; return ESP_CODEC_DEV_OK; }
int muse_settings_volume(void) { return 100; }
bool muse_settings_speaker_on(void) { return s_speaker_on; }
int muse_settings_mic_gain(void) { return 24; }
size_t muse_audio_tx_note_begin(size_t frames) { return frames; }
void muse_audio_tx_note_write(const int16_t *mono, size_t frames, bool mute) { (void)mono; (void)frames; (void)mute; }

int esp_codec_dev_write(esp_codec_dev_handle_t h, void *data, int len)
{
    assert(h == &s_dev_spk && (len % 4) == 0);
    const int16_t *st = data;
    size_t frames = (size_t)len / 4;
    for (size_t i = 0; i < frames; i++) {
        assert(st[2 * i] == st[2 * i + 1]);   /* mono duplicated across stereo */
        if (s_captured_frames < sizeof(s_captured) / sizeof(s_captured[0])) {
            s_captured[s_captured_frames++] = st[2 * i];
        }
    }
    return ESP_CODEC_DEV_OK;
}

static esp_err_t audio_init(esp_codec_dev_handle_t *spk, esp_codec_dev_handle_t *mic)
{
    *spk = &s_dev_spk;
    *mic = &s_dev_mic;
    return ESP_OK;
}

static const muse_board_t s_board = { .audio_init = audio_init, .mic_slot = -1 };
const muse_board_t *muse_board = &s_board;

static int peak_range(const int16_t *pcm, size_t lo, size_t hi)
{
    int p = 0;
    for (size_t i = lo; i < hi; i++) {
        int v = abs(pcm[i]);
        if (v > p) p = v;
    }
    return p;
}

int main(void)
{
    assert(muse_audio_init(100, 24) == ESP_OK);

    /* Countdown beep: 90 ms @ 16 kHz = 1440 frames, non-silent, unclipped. */
    s_captured_frames = 0;
    muse_audio_camera_beep();
    assert(s_captured_frames == 1440);
    int beep_peak = peak_range(s_captured, 0, s_captured_frames);
    assert(beep_peak >= 4000 && beep_peak < 20000);
    /* Smooth attack and decay (no click at boundaries). */
    assert(abs(s_captured[0]) < 500 && abs(s_captured[s_captured_frames - 1]) < 500);

    /* Shutter sound: 120 ms @ 16 kHz = 1920 frames, two distinct clicks separated by gap. */
    s_captured_frames = 0;
    muse_audio_camera_shutter();
    assert(s_captured_frames == 1920);
    int click1 = peak_range(s_captured, 0, 480);
    int gap = peak_range(s_captured, 480, 880);
    int click2 = peak_range(s_captured, 880, 1920);
    assert(click1 >= 2000 && gap == 0 && click2 >= 3000);
    assert(click1 < 25000 && click2 < 25000);

    /* Speaker off: respects mute setting (all zeros). */
    s_speaker_on = false;
    s_captured_frames = 0;
    muse_audio_camera_beep();
    assert(s_captured_frames == 1440 && peak_range(s_captured, 0, s_captured_frames) == 0);
    s_captured_frames = 0;
    muse_audio_camera_shutter();
    assert(s_captured_frames == 1920 && peak_range(s_captured, 0, s_captured_frames) == 0);
    s_speaker_on = true;

    /* Codecs resting/closed: bails cleanly without writing to closed speaker. */
    muse_audio_power(false);
    s_captured_frames = 0;
    muse_audio_camera_beep();
    muse_audio_camera_shutter();
    assert(s_captured_frames == 0);

    printf("ok\n");
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "fakes.h").write_text(audio_fakes)
            (out / "sdkconfig.h").write_text("#define CONFIG_SPIRAM 1\n")
            (out / "harness.c").write_text(audio_harness)
            for name in (
                "esp_check.h", "esp_codec_dev.h", "esp_heap_caps.h", "esp_log.h",
                "esp_timer.h", "esp_err.h", "freertos/FreeRTOS.h",
                "freertos/semphr.h", "freertos/task.h", "driver/gpio.h", "lvgl.h",
            ):
                (out / name).parent.mkdir(parents=True, exist_ok=True)
                (out / name).write_text('#include "fakes.h"\n')
            binary = out / "camera_audio_harness"
            proc = subprocess.run(
                [
                    *cc,
                    "-std=gnu11",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-Wno-unused-parameter",
                    *SANITIZE,
                    "-I", str(out),
                    "-I", str(MUSE),
                    "-I", str(MUSE.parent / "muse_mirror"),
                    str(out / "harness.c"),
                    str(MUSE / "muse_audio.c"),
                    str(MUSE / "muse_audio_dma.c"),
                    str(MUSE / "muse_spk_dsp.c"),
                    "-lm",
                    "-o", str(binary),
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = subprocess.run([str(binary)], capture_output=True, env=ENV)
            self.assertEqual((proc.returncode, proc.stdout), (0, b"ok\n"), proc.stderr.decode())

    def test_camera_countdown_settings_nvs(self) -> None:
        cc = shlex.split(os.environ.get("CC", "cc"))
        if not cc or shutil.which(cc[0]) is None:
            self.skipTest("C compiler not available")
        harness = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_ARG 0x102
#define ESP_ERR_INVALID_STATE 0x103
#define ESP_ERR_INVALID_SIZE 0x104
#define ESP_ERR_NVS_NO_FREE_PAGES 0x110d
#define ESP_ERR_NVS_NEW_VERSION_FOUND 0x1110
#define ESP_ERR_NVS_NOT_FOUND 0x1102
#define ESP_ERR_NVS_REMOVE_FAILED 0x1108
static const char *esp_err_to_name(esp_err_t e) { (void)e; return "err"; }
#define ESP_ERROR_CHECK(x) assert((x) == ESP_OK)
#define ESP_LOGI(tag, fmt, ...) ((void)(tag))
#define ESP_LOGW(tag, fmt, ...) ((void)(tag))
#define ESP_LOGE(tag, fmt, ...) ((void)(tag))

typedef void *SemaphoreHandle_t;
typedef uint32_t TickType_t;
#define portMAX_DELAY 0xffffffffu
#define pdTRUE 1
static int s_mutex_dummy;
static SemaphoreHandle_t xSemaphoreCreateMutex(void) { return &s_mutex_dummy; }
static int xSemaphoreTake(SemaphoreHandle_t m, TickType_t t) { (void)m; (void)t; return pdTRUE; }
static int xSemaphoreGive(SemaphoreHandle_t m) { (void)m; return pdTRUE; }

typedef uint32_t nvs_handle_t;
typedef enum { NVS_READONLY, NVS_READWRITE } nvs_open_mode_t;

typedef struct {
    char key[32];
    uint16_t u16;
    uint8_t u8;
    char str[256];
    int kind; /* 1=u8, 2=u16, 3=str */
} kv_t;
static kv_t store[32];
static size_t store_n;
static esp_err_t s_nvs_write_err = ESP_OK;
static esp_err_t s_nvs_commit_err = ESP_OK;

static kv_t *find_kv(const char *k) {
    for (size_t i = 0; i < store_n; i++) {
        if (strcmp(store[i].key, k) == 0) return &store[i];
    }
    return NULL;
}
static kv_t *upsert_kv(const char *k) {
    kv_t *e = find_kv(k);
    if (!e) {
        assert(store_n < sizeof(store) / sizeof(store[0]));
        e = &store[store_n++];
        memset(e, 0, sizeof(*e));
        strncpy(e->key, k, sizeof(e->key) - 1);
    }
    return e;
}

static esp_err_t nvs_flash_init(void) { return ESP_OK; }
static esp_err_t nvs_flash_erase(void) { store_n = 0; return ESP_OK; }
static esp_err_t nvs_open(const char *ns, nvs_open_mode_t m, nvs_handle_t *h) {
    (void)ns; (void)m; *h = 1; return ESP_OK;
}
static void nvs_close(nvs_handle_t h) { (void)h; }
static esp_err_t nvs_commit(nvs_handle_t h) { (void)h; return s_nvs_commit_err; }
static esp_err_t nvs_get_u8(nvs_handle_t h, const char *k, uint8_t *v) {
    (void)h; kv_t *e = find_kv(k); if (!e || e->kind != 1) return ESP_ERR_NVS_NOT_FOUND; *v = e->u8; return ESP_OK;
}
static esp_err_t nvs_set_u8(nvs_handle_t h, const char *k, uint8_t v) {
    (void)h; kv_t *e = upsert_kv(k); e->kind = 1; e->u8 = v; return ESP_OK;
}
static esp_err_t nvs_get_u16(nvs_handle_t h, const char *k, uint16_t *v) {
    (void)h; kv_t *e = find_kv(k); if (!e || e->kind != 2) return ESP_ERR_NVS_NOT_FOUND; *v = e->u16; return ESP_OK;
}
static esp_err_t nvs_set_u16(nvs_handle_t h, const char *k, uint16_t v) {
    (void)h;
    if (s_nvs_write_err != ESP_OK && s_nvs_write_err != ESP_ERR_NVS_REMOVE_FAILED) {
        return s_nvs_write_err;
    }
    kv_t *e = upsert_kv(k);
    e->kind = 2;
    e->u16 = v;
    return s_nvs_write_err;
}
static esp_err_t nvs_get_str(nvs_handle_t h, const char *k, char *out, size_t *len) {
    (void)h; kv_t *e = find_kv(k); if (!e || e->kind != 3) return ESP_ERR_NVS_NOT_FOUND;
    size_t need = strlen(e->str) + 1;
    if (!out) { *len = need; return ESP_OK; }
    if (*len < need) return ESP_ERR_INVALID_SIZE;
    memcpy(out, e->str, need); *len = need; return ESP_OK;
}
static esp_err_t nvs_set_str(nvs_handle_t h, const char *k, const char *v) {
    (void)h; kv_t *e = upsert_kv(k); e->kind = 3; strncpy(e->str, v, sizeof(e->str) - 1); return ESP_OK;
}
static esp_err_t nvs_erase_key(nvs_handle_t h, const char *k) {
    (void)h;
    for (size_t i = 0; i < store_n; i++) {
        if (strcmp(store[i].key, k) == 0) {
            store[i] = store[--store_n];
            return ESP_OK;
        }
    }
    return ESP_ERR_NVS_NOT_FOUND;
}

static bool muse_link_wifi_get(char *s, char *p) { (void)s; (void)p; return false; }
static bool muse_link_wifi_set(const char *s, const char *p) { (void)s; (void)p; return false; }

#include "host_compat.h"
#include "muse_settings.c"

int main(void)
{
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_camera_countdown_ms() == MUSE_CAMERA_COUNTDOWN_DEFAULT_MS);
    assert(muse_settings_camera_countdown_ms() == 300);
    assert(find_kv(MUSE_SETTINGS_KEY_CAMERA_COUNTDOWN_MS) == NULL);

    /* Invalid values rejected without mutating state or NVS */
    assert(muse_settings_set_camera_countdown_ms(-100) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_camera_countdown_ms(0) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_camera_countdown_ms(99) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_camera_countdown_ms(3001) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_camera_countdown_ms(9999) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_camera_countdown_ms() == 300);
    assert(find_kv(MUSE_SETTINGS_KEY_CAMERA_COUNTDOWN_MS) == NULL);

    /* Minimum 100 ms persists in NVS and survives reload */
    assert(muse_settings_set_camera_countdown_ms(100) == ESP_OK);
    assert(muse_settings_camera_countdown_ms() == 100);
    assert(find_kv(MUSE_SETTINGS_KEY_CAMERA_COUNTDOWN_MS) != NULL);
    assert(find_kv(MUSE_SETTINGS_KEY_CAMERA_COUNTDOWN_MS)->u16 == 100);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_camera_countdown_ms() == 100);

    /* Maximum 3000 ms persists in NVS and survives reload */
    assert(muse_settings_set_camera_countdown_ms(3000) == ESP_OK);
    assert(muse_settings_camera_countdown_ms() == 3000);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_camera_countdown_ms() == 3000);

    /* ESP_ERR_NVS_REMOVE_FAILED is treated as success (new value written) */
    s_nvs_write_err = ESP_ERR_NVS_REMOVE_FAILED;
    assert(muse_settings_set_camera_countdown_ms(1250) == ESP_OK);
    assert(muse_settings_camera_countdown_ms() == 1250);
    s_nvs_write_err = ESP_OK;

    /* NVS write/commit failures return error without mutating RAM */
    s_nvs_write_err = ESP_FAIL;
    assert(muse_settings_set_camera_countdown_ms(800) == ESP_FAIL);
    assert(muse_settings_camera_countdown_ms() == 1250);
    s_nvs_write_err = ESP_OK;

    s_nvs_commit_err = ESP_FAIL;
    assert(muse_settings_set_camera_countdown_ms(800) == ESP_FAIL);
    assert(muse_settings_camera_countdown_ms() == 1250);
    s_nvs_commit_err = ESP_OK;

    /* Setting back to default 300 ms erases NVS entry and reloads as 300 */
    assert(muse_settings_set_camera_countdown_ms(300) == ESP_OK);
    assert(muse_settings_camera_countdown_ms() == 300);
    assert(find_kv(MUSE_SETTINGS_KEY_CAMERA_COUNTDOWN_MS) == NULL);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_camera_countdown_ms() == 300);

    /* Out-of-range value stored in NVS falls back to default 300 ms on boot */
    assert(nvs_set_u16(1, MUSE_SETTINGS_KEY_CAMERA_COUNTDOWN_MS, 50) == ESP_OK);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_camera_countdown_ms() == 300);

    assert(nvs_set_u16(1, MUSE_SETTINGS_KEY_CAMERA_COUNTDOWN_MS, 5000) == ESP_OK);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_camera_countdown_ms() == 300);

    /* Owner wipe resets RAM value back to default 300 ms */
    assert(muse_settings_set_camera_countdown_ms(2000) == ESP_OK);
    assert(muse_settings_camera_countdown_ms() == 2000);
    muse_settings_forget_owner();
    assert(muse_settings_camera_countdown_ms() == 300);

    /* Sleep Wi-Fi off & sleep audio off: default true, persisted independently in NVS. */
    assert(muse_settings_sleep_wifi_off());
    assert(muse_settings_sleep_audio_off());
    muse_settings_set_sleep_wifi_off(false);
    assert(!muse_settings_sleep_wifi_off() && muse_settings_sleep_audio_off());
    muse_settings_set_sleep_audio_off(false);
    assert(!muse_settings_sleep_wifi_off() && !muse_settings_sleep_audio_off());
    assert(muse_settings_init() == ESP_OK);
    assert(!muse_settings_sleep_wifi_off() && !muse_settings_sleep_audio_off());
    muse_settings_set_sleep_wifi_off(true);
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_sleep_wifi_off() && !muse_settings_sleep_audio_off());
    muse_settings_set_sleep_wifi_off(false);
    muse_settings_forget_owner();
    assert(muse_settings_sleep_wifi_off() && muse_settings_sleep_audio_off());

    printf("ok\n");
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "sdkconfig.h").write_text(
                "#define CONFIG_MUSE_CORES3_CAMERA 1\n"
                "#define CONFIG_MUSE_DEFAULT_VOLUME 80\n"
            )
            for name in (
                "esp_err.h", "esp_log.h", "freertos/FreeRTOS.h",
                "freertos/semphr.h", "nvs.h", "nvs_flash.h", "muse_link.h",
            ):
                (out / name).parent.mkdir(parents=True, exist_ok=True)
                (out / name).write_text("/* stub */\n")
            src = out / "countdown_settings_harness.c"
            binary = out / "countdown_settings_harness"
            src.write_text(harness)
            proc = subprocess.run(
                [
                    *cc,
                    "-std=gnu11",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-Wno-unused-function",
                    *SANITIZE,
                    "-I", str(out),
                    "-I", str(TESTS),
                    "-I", str(MUSE),
                    str(src),
                    "-o", str(binary),
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = subprocess.run([str(binary)], capture_output=True, env=ENV)
            self.assertEqual((proc.returncode, proc.stdout), (0, b"ok\n"), proc.stderr.decode())

    def test_ble_and_serial_camera_countdown_command_and_status(self) -> None:
        cc = shlex.split(os.environ.get("CC", "cc"))
        if not cc or shutil.which(cc[0]) is None:
            self.skipTest("C compiler not available")
        ble_src = (MUSE / "muse_ble.c").read_text()

        def block(text: str, start: str, end: str) -> str:
            i = text.index(start)
            return text[i:text.index(end, i)]

        status_block = block(ble_src, "static void json_str(", "\n/* The user's setup window")
        cmd_block = block(ble_src, "static bool s_token_parts;", "\n/* Lines run one at a time")

        harness = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "muse_ble_gate.h"
#include "muse_line_origin.h"

#define CONFIG_MUSE_CORES3_CAMERA 1
#define CONFIG_MUSE_GEMINI_TTS 0
#define CONFIG_MUSE_BOARD_WXM_WG1200 0
#define CONFIG_MUSE_MOTION_GESTURES 0
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_ARG 0x102
#define ESP_ERR_INVALID_SIZE 0x104
#define MUSE_SSID_MAX 32
#define MUSE_PASS_MAX 64
#define MUSE_HOST_MAX 63
#define MUSE_VM_MAX 63
#define MUSE_TOKEN_MAX 1023
#define MUSE_MIC_GAIN_MAX 36
#define MUSE_CAMERA_COUNTDOWN_MIN_MS 100
#define MUSE_CAMERA_COUNTDOWN_MAX_MS 3000
#define MUSE_CAMERA_COUNTDOWN_DEFAULT_MS 300
#define MUSE_VOL_BY_PHONE 1
#define MUSE_BIG_CAPS 0
#define ESP_LOGI(tag, fmt, ...) ((void)(tag), (void)snprintf(NULL, 0, fmt, __VA_ARGS__))
static const char *TAG = "muse_ble";
static const char *s_name = "MuseGadget-TEST";
static void *heap_caps_calloc(size_t n, size_t size, int caps) { (void)caps; return calloc(n, size); }
static void heap_caps_free(void *p) { free(p); }
static void mbedtls_platform_zeroize(void *p, size_t n) { memset(p, 0, n); }
static void muse_state_poke(void) {}
#define BLE_HS_CONN_HANDLE_NONE 0xffff
struct os_mbuf;
static uint16_t s_conn = BLE_HS_CONN_HANDLE_NONE, s_status_handle;
static struct os_mbuf *ble_hs_mbuf_from_flat(const void *d, uint16_t n) { (void)d; (void)n; return NULL; }
static int ble_gatts_notify_custom(uint16_t c, uint16_t h, struct os_mbuf *om) { (void)c; (void)h; (void)om; return 0; }
static char s_last[64];
static bool set_up(void) { return true; } /* already set up: proves camera.countdown_ms works over BLE outside setup window */
static volatile int64_t s_window_until_us;
static int64_t esp_timer_get_time(void) { return 3000000; }
static bool muse_ble_setup_window_open(void) { return false; }

typedef struct { int state; char ssid[MUSE_SSID_MAX + 1]; char ip[16]; int rssi; } muse_wifi_status_t;
typedef struct { int state; } muse_hatch_status_t;
typedef struct { int battery_pct; } muse_power_t;
typedef struct { const char *version; } esp_app_desc_t;
static const esp_app_desc_t s_app_desc = { "1.0.0-test" };
static const esp_app_desc_t *esp_app_get_description(void) { return &s_app_desc; }
static void muse_wifi_status(muse_wifi_status_t *w) { memset(w, 0, sizeof(*w)); strcpy(w->ip, "127.0.0.1"); }
static void muse_hatch_status(muse_hatch_status_t *h) { h->state = 0; }
static muse_power_t muse_state_power(void) { muse_power_t p = { 90 }; return p; }
static const char *wifi_state_name(int s) { (void)s; return "connected"; }
static const char *muse_hatch_state_name(int s) { (void)s; return "ready"; }
static bool muse_link_hatch_linked(void) { return true; }
static int muse_link_state(void) { return 0; }
static const char *muse_link_state_name(int s) { (void)s; return "ok"; }
static bool muse_settings_wifi_on(void) { return true; }
static void muse_settings_hatch_host(char out[MUSE_HOST_MAX + 1]) { strcpy(out, "hatch.metaaivm.com"); }
static void muse_settings_hatch_vm(char out[MUSE_VM_MAX + 1]) { out[0] = '\0'; }
static size_t muse_settings_hatch_token_len(void) { return 1; }
static int muse_settings_volume(void) { return 80; }
static bool muse_settings_speaker_on(void) { return true; }
static int muse_settings_mic_gain(void) { return 30; }
static int muse_settings_brightness(void) { return 100; }
static int muse_settings_sleep_s(void) { return 120; }
static void muse_settings_set_wifi_on(bool on) { (void)on; }
static void muse_settings_set_wifi(const char *s, const char *p) { (void)s; (void)p; }
static void muse_wifi_forget(const char *s) { (void)s; }
static bool muse_settings_set_hatch_host(const char *h) { (void)h; return true; }
static void muse_settings_set_hatch_vm(const char *v) { (void)v; }
static esp_err_t muse_settings_set_hatch_token(const char *t, bool a) { (void)t; (void)a; return ESP_OK; }
static void muse_hatch_test(void) {}
static void muse_voice_request_loopback(void) {}
static void muse_settings_set_volume_by(int v, int by) { (void)v; (void)by; }
static void muse_settings_set_speaker_on_by(int v, int by) { (void)v; (void)by; }
static void muse_settings_set_mic_gain(int v) { (void)v; }
static void muse_settings_set_brightness(int v) { (void)v; }
static void muse_settings_set_sleep_s(int v) { (void)v; }

static int s_countdown_ms = MUSE_CAMERA_COUNTDOWN_DEFAULT_MS;
static esp_err_t s_save_err = ESP_OK;
static int muse_settings_camera_countdown_ms(void) { return s_countdown_ms; }
static esp_err_t muse_settings_set_camera_countdown_ms(int ms) {
    if (s_save_err != ESP_OK) return s_save_err;
    s_countdown_ms = ms;
    return ESP_OK;
}
""" + status_block + "\n" + cmd_block + r"""
static void send(const char *line, muse_line_origin_t origin) {
    char buf[128];
    snprintf(buf, sizeof(buf), "%s", line);
    run_command(buf, origin);
}

int main(void) {
    char status[512];

    /* Gate check: non-provisioning preference, allowed over BLE even when set up */
    assert(!muse_ble_gate_is_provisioning("camera.countdown_ms"));
    assert(muse_ble_gate_allows("camera.countdown_ms", true, false, 3000000, 0));

    build_status(status, sizeof(status));
    assert(strstr(status, "\"camera_countdown_ms\":300") != NULL);

    /* Wired USB serial: boundary and typical values */
    send("camera.countdown_ms=100", MUSE_LINE_WIRED);
    assert(strcmp(s_last, "camera.countdown_ms: ok") == 0 && s_countdown_ms == 100);
    build_status(status, sizeof(status));
    assert(strstr(status, "\"camera_countdown_ms\":100") != NULL);

    send("camera.countdown_ms=1300", MUSE_LINE_WIRED);
    assert(strcmp(s_last, "camera.countdown_ms: ok") == 0 && s_countdown_ms == 1300);

    /* Wireless BLE (already set up, outside setup window): allowed */
    send("camera.countdown_ms=3000", MUSE_LINE_WIRELESS);
    assert(strcmp(s_last, "camera.countdown_ms: ok") == 0 && s_countdown_ms == 3000);
    build_status(status, sizeof(status));
    assert(strstr(status, "\"camera_countdown_ms\":3000") != NULL);

    /* Invalid values rejected without mutating saved countdown */
    const char *bad[] = {
        "camera.countdown_ms=99",
        "camera.countdown_ms=3001",
        "camera.countdown_ms=0",
        "camera.countdown_ms=-300",
        "camera.countdown_ms=abc",
        "camera.countdown_ms=300ms",
        "camera.countdown_ms=",
        "camera.countdown_ms",
    };
    for (size_t i = 0; i < sizeof(bad) / sizeof(bad[0]); i++) {
        send(bad[i], MUSE_LINE_WIRED);
        assert(strcmp(s_last, "camera.countdown_ms: error: use 100..3000") == 0);
        assert(s_countdown_ms == 3000);
        send(bad[i], MUSE_LINE_WIRELESS);
        assert(strcmp(s_last, "camera.countdown_ms: error: use 100..3000") == 0);
        assert(s_countdown_ms == 3000);
    }

    /* NVS save failure reported cleanly */
    s_save_err = ESP_FAIL;
    send("camera.countdown_ms=300", MUSE_LINE_WIRED);
    assert(strcmp(s_last, "camera.countdown_ms: error: countdown not saved") == 0);
    assert(s_countdown_ms == 3000);

    printf("ok\n");
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            src = out / "ble_countdown_harness.c"
            binary = out / "ble_countdown_harness"
            src.write_text(harness)
            proc = subprocess.run(
                [
                    *cc,
                    "-std=gnu11",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-Wno-unused-function",
                    *SANITIZE,
                    "-include", str(TESTS / "host_compat.h"),
                    "-I", str(MUSE),
                    str(src),
                    str(MUSE / "muse_ble_gate.c"),
                    "-o", str(binary),
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = subprocess.run([str(binary)], capture_output=True, env=ENV)
            self.assertEqual((proc.returncode, proc.stdout), (0, b"ok\n"), proc.stderr.decode())

    def test_board_display_sleep_pause_and_power_off(self) -> None:
        cc = shlex.split(os.environ.get("CC", "cc"))
        if not cc or shutil.which(cc[0]) is None:
            self.skipTest("C compiler not available")
        board_fakes = r"""
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_STATE 0x103
#define ESP_ERR_TIMEOUT 0x107
const char *esp_err_to_name(esp_err_t err);
#define ESP_LOGI(tag, fmt, ...) do { (void)(tag); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define ESP_LOGW(tag, fmt, ...) do { (void)(tag); if (0) printf(fmt, ##__VA_ARGS__); } while (0)
#define ESP_RETURN_ON_ERROR(x, tag, msg) do { esp_err_t e_ = (x); if (e_ != ESP_OK) return e_; } while (0)
#define ESP_RETURN_ON_FALSE(a, err, tag, msg) do { if (!(a)) return (err); } while (0)

#define CONFIG_BSP_LCD_DRAW_BUF_HEIGHT 10
#define CONFIG_MUSE_CORES3_CAMERA 1
#define CONFIG_SPIRAM 1
#define BSP_LCD_H_RES 320
#define BSP_LCD_V_RES 240
#define BSP_I2S_MCLK 0
#define BSP_I2S_SCLK 34
#define BSP_I2S_LCLK 33
#define BSP_I2S_DOUT 13
#define BSP_I2S_DSIN 14
#define BSP_SPEAKER_EN (1u << 2)
#define IO_EXPANDER_OUTPUT 1
#define ESP_CODEC_DEV_OK 0
#define pdMS_TO_TICKS(ms) (ms)

typedef int gpio_num_t;
typedef enum { GPIO_MODE_INPUT = 1, GPIO_MODE_OUTPUT = 2, GPIO_MODE_INPUT_OUTPUT = 3 } gpio_mode_t;
typedef enum { GPIO_PULLUP_ONLY, GPIO_PULLDOWN_ONLY, GPIO_PULLUP_PULLDOWN, GPIO_FLOATING } gpio_pull_mode_t;
typedef struct { uint32_t sig_out; bool pu, pd, ie, oe; } gpio_io_config_t;
typedef void *esp_io_expander_handle_t;

typedef void *i2c_master_bus_handle_t;
typedef void *esp_lcd_panel_handle_t;
typedef void *esp_lcd_panel_io_handle_t;
typedef void *esp_lcd_touch_handle_t;
typedef void *esp_codec_dev_handle_t;
typedef struct lv_display lv_display_t;
typedef struct lv_indev lv_indev_t;
typedef int lv_align_t;
#define LV_ALIGN_TOP_LEFT 1

typedef struct { int max_transfer_sz; } bsp_display_config_t;
typedef struct { void *dummy; } bsp_touch_config_t;

typedef enum { ESP_LV_ADAPTER_PANEL_IF_OTHER = 2 } esp_lv_adapter_panel_interface_t;
typedef enum { ESP_LV_ADAPTER_ROTATE_0 = 0 } esp_lv_adapter_rotation_t;
typedef enum { ESP_LV_ADAPTER_TEAR_AVOID_MODE_NONE = 0 } esp_lv_adapter_tear_avoid_mode_t;
typedef struct {
    uint32_t task_stack_size;
    uint32_t task_priority;
    int task_core_id;
} esp_lv_adapter_config_t;
#define ESP_LV_ADAPTER_DEFAULT_CONFIG() { .task_stack_size = 8192, .task_priority = 6, .task_core_id = -1 }
typedef struct {
    esp_lv_adapter_panel_interface_t interface;
    esp_lv_adapter_rotation_t rotation;
    uint16_t hor_res, ver_res, buffer_height;
    bool use_psram;
    bool require_double_buffer;
} esp_lv_adapter_display_profile_t;
typedef struct {
    esp_lcd_panel_handle_t panel;
    esp_lcd_panel_io_handle_t panel_io;
    esp_lv_adapter_display_profile_t profile;
    esp_lv_adapter_tear_avoid_mode_t tear_avoid_mode;
} esp_lv_adapter_display_config_t;
typedef struct {
    lv_display_t *disp;
    esp_lcd_touch_handle_t handle;
} esp_lv_adapter_touch_config_t;
#define ESP_LV_ADAPTER_TOUCH_DEFAULT_CONFIG(d, h) { .disp = (d), .handle = (h) }

typedef struct { int clk; } i2s_std_clk_config_t;
typedef struct { int slot; } i2s_std_slot_config_t;
typedef struct { int mclk, bclk, ws, dout, din; } i2s_std_gpio_config_t;
typedef struct {
    i2s_std_clk_config_t clk_cfg;
    i2s_std_slot_config_t slot_cfg;
    i2s_std_gpio_config_t gpio_cfg;
} i2s_std_config_t;
#define I2S_DATA_BIT_WIDTH_16BIT 16
#define I2S_SLOT_MODE_STEREO 2
#define I2S_STD_CLK_DEFAULT_CONFIG(rate) { .clk = (rate) }
#define I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(bits, mode) { .slot = (bits) + (mode) }

#define MUSE_AUDIO_RATE 16000
#define MUSE_PMU_KEY_PRESS 1u
#define MUSE_PMU_KEY_RELEASE 2u
#define MUSE_PMU_LDO_ALDO1 (1u << 0)
#define MUSE_PMU_LDO_ALDO2 (1u << 1)
#define MUSE_BTN_TALK_PRESS 1u
#define MUSE_BTN_TALK_RELEASE 2u
#define MUSE_CHARGED_DONE 1

typedef struct { int battery_pct, battery_mv; bool usb, charging; } muse_power_t;
typedef struct { int unused; } muse_board_win_t;
typedef struct { int unused; } muse_cd_reading_t;

esp_err_t bsp_i2c_init(void);
i2c_master_bus_handle_t bsp_i2c_get_handle(void);
esp_io_expander_handle_t bsp_io_expander_init(void);
esp_err_t esp_io_expander_set_dir(esp_io_expander_handle_t h, uint32_t pin, int dir);
esp_err_t esp_io_expander_set_level(esp_io_expander_handle_t h, uint32_t pin, uint8_t level);
esp_err_t bsp_display_new(const bsp_display_config_t *cfg, esp_lcd_panel_handle_t *panel, esp_lcd_panel_io_handle_t *io);
esp_err_t bsp_touch_new(const bsp_touch_config_t *cfg, esp_lcd_touch_handle_t *tp);
esp_err_t bsp_display_brightness_set(int pct);
esp_err_t bsp_display_backlight_off(void);
esp_err_t bsp_audio_init(const i2s_std_config_t *cfg);
esp_codec_dev_handle_t bsp_audio_codec_speaker_init(void);
esp_codec_dev_handle_t bsp_audio_codec_microphone_init(void);
void esp_codec_dev_set_in_gain(esp_codec_dev_handle_t dev, float db);
void esp_codec_dev_close(esp_codec_dev_handle_t dev);
int esp_codec_dev_write_reg(esp_codec_dev_handle_t dev, int reg, int val);
int esp_codec_dev_read_reg(esp_codec_dev_handle_t dev, int reg, int *val);
esp_err_t gpio_get_io_config(gpio_num_t pin, gpio_io_config_t *io);
esp_err_t gpio_set_level(gpio_num_t pin, uint32_t level);
esp_err_t gpio_set_direction(gpio_num_t pin, gpio_mode_t mode);
esp_err_t gpio_set_pull_mode(gpio_num_t pin, gpio_pull_mode_t pull);
void esp_rom_gpio_connect_out_signal(gpio_num_t pin, uint32_t sig, bool inv, bool oen_inv);
int64_t esp_timer_get_time(void);
void vTaskDelay(uint32_t ticks);
esp_err_t esp_lcd_panel_disp_on_off(esp_lcd_panel_handle_t panel, bool on);
esp_err_t esp_lcd_panel_disp_sleep(esp_lcd_panel_handle_t panel, bool sleep);
esp_err_t esp_lv_adapter_init(const esp_lv_adapter_config_t *cfg);
lv_display_t *esp_lv_adapter_register_display(const esp_lv_adapter_display_config_t *cfg);
lv_indev_t *esp_lv_adapter_register_touch(const esp_lv_adapter_touch_config_t *cfg);
esp_err_t esp_lv_adapter_start(void);
esp_err_t esp_lv_adapter_lock(int32_t timeout_ms);
void esp_lv_adapter_unlock(void);
void cores3_camera_register(i2c_master_bus_handle_t bus);
esp_err_t muse_pmu_init(i2c_master_bus_handle_t bus, bool latch_key);
esp_err_t muse_pmu_set_key_shutdown(bool on);
esp_err_t muse_pmu_set_ldo(uint16_t mask, bool on);
esp_err_t muse_pmu_set_ldo_mv(uint16_t ldo, int mv);
unsigned muse_pmu_poll_key(void);
esp_err_t muse_pmu_read_power(muse_power_t *out);
esp_err_t muse_pmu_power_off(void);

typedef struct {
    const char *name;
    int width, height;
    bool round, touch;
    float diagonal_in;
    const char *talk_button;
    struct { lv_align_t align; int x, y; } talk_hint;
    int frame_ms;
    esp_err_t (*init)(void);
    lv_display_t *(*display_start)(lv_indev_t **touch);
    bool (*display_lock)(int timeout_ms);
    void (*display_unlock)(void);
    void (*set_brightness)(int pct);
    void (*panel_sleep)(bool sleep);
    void (*display_pause)(bool pause);
    void (*safe_display_off)(void);
    esp_err_t (*audio_init)(esp_codec_dev_handle_t *spk, esp_codec_dev_handle_t *mic);
    void (*codec_power)(bool on);
    int mic_slot;
    void (*set_mic_gain)(esp_codec_dev_handle_t mic, int db);
    unsigned (*poll_buttons)(void);
    esp_err_t (*read_power)(muse_power_t *out);
    int charged;
    esp_err_t (*power_off)(void);
} muse_board_t;
const muse_board_t *muse_board_get(void);
"""
        board_harness = r"""
#include <assert.h>
#include <string.h>
#include "board_fakes.h"
#include "muse_lvgl_hold.h"
#include "muse_mem.h"

static struct lv_display { int unused; } s_fake_disp;
static struct lv_indev { int unused; } s_fake_touch;
static int s_fake_panel, s_fake_io, s_fake_tp, s_fake_bus, s_fake_spk, s_fake_mic, s_fake_ioe;

static char s_log[2048];
static void rec(const char *ev)
{
    if (s_log[0]) strcat(s_log, ",");
    strcat(s_log, ev);
}

static esp_err_t s_lock_ret = ESP_OK;
static esp_err_t s_pmu_off_ret = ESP_OK;
static esp_err_t s_ldo_ret = ESP_OK;
static int s_last_lock_ms = -999;
static int64_t s_now_us = 1000000;
static struct { int level, mode, pull; uint32_t sig; } s_pins[48];
static uint16_t s_aw_regs[0x62];
static uint8_t s_es_regs[0x50];
static int s_aw_writes, s_es_writes;

const char *esp_err_to_name(esp_err_t err) { (void)err; return "err"; }
esp_err_t bsp_i2c_init(void) { return ESP_OK; }
i2c_master_bus_handle_t bsp_i2c_get_handle(void) { return &s_fake_bus; }
esp_io_expander_handle_t bsp_io_expander_init(void) { return &s_fake_ioe; }
esp_err_t esp_io_expander_set_dir(esp_io_expander_handle_t h, uint32_t pin, int dir)
{
    assert(h == &s_fake_ioe && pin == BSP_SPEAKER_EN && dir == IO_EXPANDER_OUTPUT);
    return ESP_OK;
}
esp_err_t esp_io_expander_set_level(esp_io_expander_handle_t h, uint32_t pin, uint8_t level)
{
    assert(h == &s_fake_ioe && pin == BSP_SPEAKER_EN);
    rec(level ? "aw_rst=1" : "aw_rst=0");
    return ESP_OK;
}
void cores3_camera_register(i2c_master_bus_handle_t bus) { assert(bus == &s_fake_bus); }
esp_err_t muse_pmu_init(i2c_master_bus_handle_t bus, bool latch_key) { assert(bus == &s_fake_bus && latch_key); return ESP_OK; }
esp_err_t muse_pmu_set_key_shutdown(bool on) { (void)on; return ESP_OK; }
esp_err_t muse_pmu_set_ldo(uint16_t mask, bool on)
{
    assert(mask == (MUSE_PMU_LDO_ALDO1 | MUSE_PMU_LDO_ALDO2));
    if (s_ldo_ret != ESP_OK) return s_ldo_ret;
    rec(on ? "ldo_on" : "ldo_off");
    return ESP_OK;
}
esp_err_t muse_pmu_set_ldo_mv(uint16_t ldo, int mv)
{
    if (ldo == MUSE_PMU_LDO_ALDO1) { assert(mv == 1800); rec("aldo1=1800"); }
    else if (ldo == MUSE_PMU_LDO_ALDO2) { assert(mv == 3300); rec("aldo2=3300"); }
    else { assert(0); }
    return ESP_OK;
}
unsigned muse_pmu_poll_key(void) { return 0; }
esp_err_t muse_pmu_read_power(muse_power_t *out) { (void)out; return ESP_OK; }
esp_err_t muse_pmu_power_off(void) { rec("pmu_off"); return s_pmu_off_ret; }
esp_err_t bsp_display_brightness_set(int pct) { (void)pct; return ESP_OK; }
esp_err_t bsp_display_backlight_off(void) { rec("bl_off"); return ESP_OK; }
esp_err_t bsp_audio_init(const i2s_std_config_t *cfg) { (void)cfg; return ESP_OK; }
esp_codec_dev_handle_t bsp_audio_codec_speaker_init(void) { return &s_fake_spk; }
esp_codec_dev_handle_t bsp_audio_codec_microphone_init(void) { return &s_fake_mic; }
void esp_codec_dev_set_in_gain(esp_codec_dev_handle_t dev, float db) { (void)dev; (void)db; }
void esp_codec_dev_close(esp_codec_dev_handle_t dev) { rec(dev == &s_fake_spk ? "spk_close" : "mic_close"); }
int esp_codec_dev_write_reg(esp_codec_dev_handle_t dev, int reg, int val)
{
    if (dev == &s_fake_spk) {
        assert(reg >= 0 && reg < 0x62);
        s_aw_regs[reg] = (uint16_t)val;
        s_aw_writes++;
    } else if (dev == &s_fake_mic) {
        assert(reg >= 0 && reg < 0x50);
        s_es_regs[reg] = (uint8_t)val;
        s_es_writes++;
    } else {
        assert(0);
    }
    return ESP_CODEC_DEV_OK;
}
int esp_codec_dev_read_reg(esp_codec_dev_handle_t dev, int reg, int *val)
{
    assert(dev == &s_fake_mic && reg == 0x08);
    *val = s_es_regs[reg];
    return ESP_CODEC_DEV_OK;
}
esp_err_t gpio_get_io_config(gpio_num_t pin, gpio_io_config_t *io)
{
    *io = (gpio_io_config_t){ .sig_out = s_pins[pin].sig, .ie = s_pins[pin].mode & 1, .oe = s_pins[pin].mode & 2 };
    return ESP_OK;
}
esp_err_t gpio_set_level(gpio_num_t pin, uint32_t level) { s_pins[pin].level = (int)level; return ESP_OK; }
esp_err_t gpio_set_direction(gpio_num_t pin, gpio_mode_t mode)
{
    s_pins[pin].mode = mode;
    if (mode & GPIO_MODE_OUTPUT) s_pins[pin].sig = 256;
    return ESP_OK;
}
esp_err_t gpio_set_pull_mode(gpio_num_t pin, gpio_pull_mode_t pull) { s_pins[pin].pull = pull; return ESP_OK; }
void esp_rom_gpio_connect_out_signal(gpio_num_t pin, uint32_t sig, bool inv, bool oen_inv)
{
    assert(!inv && !oen_inv && sig != 256);
    s_pins[pin].sig = sig;
}
int64_t esp_timer_get_time(void) { return s_now_us; }
void vTaskDelay(uint32_t ticks)
{
    char buf[24];
    snprintf(buf, sizeof(buf), "wait%u", (unsigned)ticks);
    rec(buf);
    s_now_us += (int64_t)ticks * 1000;
}

esp_err_t esp_lv_adapter_init(const esp_lv_adapter_config_t *cfg)
{
    assert(cfg->task_core_id == MUSE_UI_CORE);
    assert(cfg->task_priority == MUSE_UI_PRIORITY);
    assert(cfg->task_stack_size == 10240);
    rec("lv_init");
    return ESP_OK;
}
esp_err_t bsp_display_new(const bsp_display_config_t *cfg, esp_lcd_panel_handle_t *panel, esp_lcd_panel_io_handle_t *io)
{
    assert(cfg->max_transfer_sz == 320 * 10 * 2);
    *panel = &s_fake_panel;
    *io = &s_fake_io;
    rec("disp_new");
    return ESP_OK;
}
esp_err_t esp_lcd_panel_disp_on_off(esp_lcd_panel_handle_t panel, bool on)
{
    assert(panel == &s_fake_panel && on);
    rec("disp_on");
    return ESP_OK;
}
lv_display_t *esp_lv_adapter_register_display(const esp_lv_adapter_display_config_t *cfg)
{
    assert(cfg->panel == &s_fake_panel && cfg->panel_io == &s_fake_io);
    assert(cfg->profile.interface == ESP_LV_ADAPTER_PANEL_IF_OTHER);
    assert(cfg->profile.hor_res == 320 && cfg->profile.ver_res == 240);
    assert(cfg->profile.buffer_height == 10);
    assert(!cfg->profile.use_psram && cfg->profile.require_double_buffer);
    rec("reg_disp");
    return &s_fake_disp;
}
esp_err_t bsp_touch_new(const bsp_touch_config_t *cfg, esp_lcd_touch_handle_t *tp)
{
    assert(cfg == NULL);
    *tp = &s_fake_tp;
    rec("tp_new");
    return ESP_OK;
}
lv_indev_t *esp_lv_adapter_register_touch(const esp_lv_adapter_touch_config_t *cfg)
{
    assert(cfg->disp == &s_fake_disp && cfg->handle == &s_fake_tp);
    rec("reg_tp");
    return &s_fake_touch;
}
esp_err_t esp_lv_adapter_start(void) { rec("lv_start"); return ESP_OK; }
esp_err_t esp_lv_adapter_lock(int32_t timeout_ms) { s_last_lock_ms = timeout_ms; return s_lock_ret; }
void esp_lv_adapter_unlock(void) { rec("lv_unlock"); }
esp_err_t esp_lcd_panel_disp_sleep(esp_lcd_panel_handle_t panel, bool sleep)
{
    assert(panel == &s_fake_panel);
    rec(sleep ? "slpin" : "slpout");
    return ESP_OK;
}
bool muse_lvgl_hold(muse_lvgl_holder_t who, bool hold)
{
    assert(who == MUSE_LVGL_HOLD_SCREEN);
    rec(hold ? "hold" : "release");
    return hold;
}

int main(void)
{
    const muse_board_t *b = muse_board_get();
    assert(b->panel_sleep && b->display_pause && b->display_lock && b->display_unlock && b->codec_power);

    /* Safe no-op before display_start / init. */
    b->panel_sleep(true);
    b->codec_power(false);
    assert(s_log[0] == '\0');

    assert(b->init() == ESP_OK);
    lv_indev_t *touch = NULL;
    assert(b->display_start(&touch) == &s_fake_disp && touch == &s_fake_touch);
    assert(strcmp(s_log, "lv_init,disp_new,disp_on,reg_disp,tp_new,reg_tp,lv_start") == 0);

    s_log[0] = '\0';
    assert(b->display_lock(-1) && s_last_lock_ms == -1);
    b->display_unlock();
    s_lock_ret = ESP_ERR_TIMEOUT;
    assert(!b->display_lock(200) && s_last_lock_ms == 200);
    s_lock_ret = ESP_OK;

    b->panel_sleep(true);
    b->display_pause(true);
    b->display_pause(false);
    b->panel_sleep(false);
    assert(strcmp(s_log, "lv_unlock,slpin,hold,release,slpout") == 0);

    /* Boot codec_power(true) before audio_init powers ALDO1=1800mV & ALDO2=3300mV. */
    s_log[0] = '\0';
    b->codec_power(true);
    assert(strcmp(s_log, "aldo1=1800,aldo2=3300,ldo_on,wait10") == 0);

    const gpio_num_t outs[] = { BSP_I2S_MCLK, BSP_I2S_SCLK, BSP_I2S_LCLK, BSP_I2S_DOUT };
    const uint32_t sigs[] = { 23, 24, 25, 26 };
    for (int i = 0; i < 4; i++) {
        s_pins[outs[i]].mode = GPIO_MODE_OUTPUT;
        s_pins[outs[i]].sig = sigs[i];
        s_pins[outs[i]].level = 1;
    }
    s_pins[BSP_I2S_DSIN].mode = GPIO_MODE_INPUT;
    esp_codec_dev_handle_t spk = NULL, mic = NULL;
    assert(b->audio_init(&spk, &mic) == ESP_OK);

    /* Sleep: parks I2S outputs low, asserts AW_RST=0, cuts ALDO1/ALDO2; repeat is no-op. */
    s_log[0] = '\0';
    b->codec_power(false);
    assert(strcmp(s_log, "aw_rst=0,ldo_off") == 0);
    for (int i = 0; i < 4; i++) {
        assert(s_pins[outs[i]].level == 0 && s_pins[outs[i]].mode == GPIO_MODE_OUTPUT &&
               s_pins[outs[i]].sig == 256 && s_pins[outs[i]].pull == GPIO_FLOATING);
    }
    assert(s_pins[BSP_I2S_DSIN].mode == GPIO_MODE_INPUT && s_pins[BSP_I2S_DSIN].pull == GPIO_FLOATING);
    b->codec_power(false);
    assert(strcmp(s_log, "aw_rst=0,ldo_off") == 0);

    /* Failed PMU enable keeps s_codec_off=true so the next wake retries. */
    s_now_us += 20000;
    s_log[0] = '\0';
    s_ldo_ret = ESP_FAIL;
    b->codec_power(true);
    assert(strcmp(s_log, "wait31,aldo1=1800,aldo2=3300") == 0);
    s_ldo_ret = ESP_OK;

    /* Wake: enables ALDO1/ALDO2, releases AW_RST, restores I2S, re-initializes AW88298 & ES7210. */
    s_log[0] = '\0';
    s_aw_writes = s_es_writes = 0;
    s_es_regs[0x08] = 0x05;   /* slave-mode bit0 must be cleared while keeping bits [7:1] */
    b->codec_power(true);
    assert(strcmp(s_log, "aldo1=1800,aldo2=3300,ldo_on,wait10,aw_rst=1,wait10") == 0);
    for (int i = 0; i < 4; i++) {
        assert(s_pins[outs[i]].sig == sigs[i] && s_pins[outs[i]].mode == GPIO_MODE_OUTPUT);
    }
    assert(s_aw_writes == 6 && s_aw_regs[0x00] == 0x55aa && s_aw_regs[0x04] == 0x4040 &&
           s_aw_regs[0x05] == 0x0008 && s_aw_regs[0x06] == 0x3CC8 && s_aw_regs[0x61] == 0x0673);
    assert(s_es_writes == 15 && s_es_regs[0x08] == 0x04 && s_es_regs[0x40] == 0x43 &&
           s_es_regs[0x41] == 0x70 && s_es_regs[0x42] == 0x70 && s_es_regs[0x02] == 0xc1);
    /* Already on -> no-op. */
    s_log[0] = '\0';
    b->codec_power(true);
    assert(s_log[0] == '\0');

    /* Failed PMU power-off restores panel and LVGL so UI can report the error. */
    s_log[0] = '\0';
    s_pmu_off_ret = ESP_FAIL;
    assert(b->power_off() == ESP_FAIL);
    assert(strcmp(s_log, "bl_off,hold,slpin,spk_close,mic_close,pmu_off,slpout,release") == 0);

    printf("ok\n");
    return 0;
}
"""
        board_headers = (
            "bsp/display.h",
            "bsp/esp-bsp.h",
            "bsp/touch.h",
            "driver/gpio.h",
            "esp_check.h",
            "esp_heap_caps.h",
            "esp_lcd_panel_ops.h",
            "esp_log.h",
            "esp_lv_adapter.h",
            "esp_rom_gpio.h",
            "esp_timer.h",
            "freertos/FreeRTOS.h",
            "freertos/task.h",
            "muse_audio.h",
            "muse_board.h",
            "muse_pmu.h",
            "boards/cores3_camera.h",
            "sdkconfig.h",
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "board_fakes.h").write_text(board_fakes)
            for name in board_headers:
                (out / name).parent.mkdir(parents=True, exist_ok=True)
                if name == "bsp/display.h":
                    # espressif/m5stack_core_s3's bsp/display.h omits #include "esp_err.h",
                    # so bsp/esp-bsp.h (or esp_err.h) must be included before it.
                    (out / name).write_text("esp_err_t bsp_display_brightness_set(int pct);\n")
                else:
                    (out / name).write_text('#include "board_fakes.h"\n')
            harness_path = out / "board_harness.c"
            harness_path.write_text(board_harness)
            binary = out / "board_harness"
            proc = subprocess.run(
                [
                    *cc,
                    "-std=gnu11",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    *SANITIZE,
                    "-I", str(out),
                    "-I", str(MUSE),
                    str(harness_path),
                    str(BOARDS / "board_m5stack_cores3.c"),
                    "-o", str(binary),
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = subprocess.run([str(binary)], capture_output=True, env=ENV)
            self.assertEqual((proc.returncode, proc.stdout), (0, b"ok\n"), proc.stderr.decode())


if __name__ == "__main__":
    unittest.main()
