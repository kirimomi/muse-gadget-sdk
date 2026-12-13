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
bool cores3_camera_capture(char **jpeg_base64, const char **error) {
    s_captures++;
    *jpeg_base64 = strdup("/9j/AA==");
    *error = NULL;
    return true;
}

static int s_sem;
SemaphoreHandle_t xSemaphoreCreateBinary(void) { return &s_sem; }
BaseType_t xSemaphoreTake(SemaphoreHandle_t s, TickType_t ticks) {
    (void)s; (void)ticks;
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


if __name__ == "__main__":
    unittest.main()
