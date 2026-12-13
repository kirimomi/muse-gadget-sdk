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
    "esp_check.h",
    "esp_err.h",
    "esp_heap_caps.h",
    "esp_jpeg_enc.h",
    "esp_log.h",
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
static TickType_t s_last_wait_ticks;
static char *s_jpeg;
static size_t s_jpeg_len;

bool muse_settings_photo_notes(void) { return true; }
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
    assert(s_last_wait_ticks >= 6000);   /* room for 3 s countdown + capture + encode */
    assert(strcmp(s_jpeg, "/9j/AA==") == 0 && s_jpeg_len == 8);
    assert(strcmp(muse_photo_note_label(), "PHOTO TAKEN") == 0);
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
        self.assertIn("CONFIG_CAMERA_GC0308=y", cores3_cfg)
        self.assertIn("CONFIG_CAMERA_GC0308_DVP_YUV422_YUYV_640X480_16FPS=y", cores3_cfg)
        self.assertIn("CONFIG_CAMERA_GC0308_DVP_DEFAULT_FMT_YUV422_YUYV_640X480_16FPS=y", cores3_cfg)

        lite_cfg = (ROOT / "devices" / "sdkconfig.muse-m5stack-cores3lite").read_text()
        self.assertNotIn("CONFIG_MUSE_CORES3_CAMERA=y", lite_cfg)

        kconfig = (MUSE / "Kconfig").read_text()
        self.assertIn("config MUSE_CORES3_CAMERA", kconfig)
        self.assertIn("depends on MUSE_BOARD_M5STACK_CORES3 && SPIRAM", kconfig)

        cmake = (MUSE / "CMakeLists.txt").read_text()
        self.assertIn("boards/cores3_camera.c", cmake)

        deps = (MUSE / "idf_component.yml").read_text()
        self.assertIn("espressif/esp_new_jpeg:", deps)

        app = (ROOT / "main" / "app.c").read_text()
        self.assertIn("CONFIG_MUSE_CORES3_CAMERA", app)
        self.assertIn("cores3_camera_capture", app)

        ctrl = (ROOT / "main" / "noise_control.cpp").read_text()
        self.assertIn("CONFIG_MUSE_CORES3_CAMERA", ctrl)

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


if __name__ == "__main__":
    unittest.main()
