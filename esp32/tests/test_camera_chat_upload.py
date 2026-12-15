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

"""Host tests for main/camera_chat_upload.c and camera.capture chat-upload wiring."""

from __future__ import annotations

import json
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
MAIN = ROOT / "main"
SANITIZE = ["-O1", "-g", *sanitizer_flags()]
ENV = {
    **os.environ,
    "ASAN_OPTIONS": "detect_leaks=0:abort_on_error=1",
    "UBSAN_OPTIONS": "halt_on_error=1:print_stacktrace=1",
}

STUBS = {
    "esp_log.h": """#pragma once
#define ESP_LOGI(tag, ...) ((void)(tag))
#define ESP_LOGW(tag, ...) ((void)(tag))
""",
    "esp_random.h": """#pragma once
#include <stdint.h>
uint32_t esp_random(void);
""",
    "esp_timer.h": """#pragma once
#include <stdint.h>
int64_t esp_timer_get_time(void);
""",
    "freertos/FreeRTOS.h": """#pragma once
#include <stdint.h>
typedef int BaseType_t;
typedef uint32_t TickType_t;
typedef void *SemaphoreHandle_t;
typedef int portMUX_TYPE;
#define portMUX_INITIALIZER_UNLOCKED 0
#define taskENTER_CRITICAL(m) ((void)(m))
#define taskEXIT_CRITICAL(m) ((void)(m))
#define pdTRUE 1
#define pdFALSE 0
#define pdMS_TO_TICKS(ms) ((TickType_t)(ms))
SemaphoreHandle_t xSemaphoreCreateMutex(void);
SemaphoreHandle_t xSemaphoreCreateBinary(void);
void vSemaphoreDelete(SemaphoreHandle_t s);
BaseType_t xSemaphoreTake(SemaphoreHandle_t s, TickType_t ticks);
BaseType_t xSemaphoreGive(SemaphoreHandle_t s);
""",
    "freertos/semphr.h": '#include "freertos/FreeRTOS.h"\n',
    "noise_control.h": """#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#define NOISE_CTRL_REQ_NO_SESSION (-3)
typedef void (*noise_ctrl_req_cb)(void *ctx, int status, const uint8_t *data, size_t len, bool end);
int64_t noise_ctrl_req_open(const char *verb, const char *path, const char *const *headers,
                            bool end_body, noise_ctrl_req_cb cb, void *ctx);
bool noise_ctrl_req_send(int64_t id, const void *data, size_t len, bool end_body, int wait_ms);
void noise_ctrl_req_cancel(int64_t id);
size_t noise_ctrl_req_max_body(void);
""",
}

HARNESS = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "camera_chat_upload.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "noise_control.h"

static int64_t s_now_us = 1000000;
static int64_t s_next_id = 16;
static int s_open_calls = 0;
static int s_cancel_calls = 0;
static int64_t s_last_cancelled = 0;
static int s_send_chunks = 0;
static bool s_fail_open = false;
static bool s_fail_send = false;
static int s_fail_send_at = -1;
static int s_reply_status = 200;
static const char *s_reply_body = "{\"ok\":true}";
static bool s_reply_on_end = true;
static bool s_timeout_mode = false;

static noise_ctrl_req_cb s_cb = NULL;
static void *s_cb_ctx = NULL;
static char s_last_verb[16];
static char s_last_path[64];
static bool s_saw_ct_json = false;
static bool s_saw_req_id = false;
static bool s_saw_app_id = false;
static char s_wire[65536];
static size_t s_wire_len = 0;
static bool s_saw_end_body = false;

static int s_sem_lock_dummy = 1;
static int s_sem_done_dummy = 2;
static int s_done_count = 0;

uint32_t esp_random(void) { return 0x12345678u; }
int64_t esp_timer_get_time(void) { return s_now_us; }

SemaphoreHandle_t xSemaphoreCreateMutex(void) { return &s_sem_lock_dummy; }
SemaphoreHandle_t xSemaphoreCreateBinary(void) { return &s_sem_done_dummy; }
void vSemaphoreDelete(SemaphoreHandle_t s) { (void)s; }

BaseType_t xSemaphoreTake(SemaphoreHandle_t s, TickType_t ticks) {
    if (s == &s_sem_lock_dummy) return pdTRUE;
    if (s == &s_sem_done_dummy) {
        if (s_done_count > 0) {
            s_done_count--;
            return pdTRUE;
        }
        if (s_timeout_mode && ticks > 0) {
            s_now_us += (int64_t)ticks * 1000 + 1000;
        }
        return pdFALSE;
    }
    return pdTRUE;
}

BaseType_t xSemaphoreGive(SemaphoreHandle_t s) {
    if (s == &s_sem_done_dummy) s_done_count = 1;
    return pdTRUE;
}

static void reset_mock(void) {
    s_now_us = 1000000;
    s_open_calls = 0;
    s_cancel_calls = 0;
    s_last_cancelled = 0;
    s_send_chunks = 0;
    s_fail_open = false;
    s_fail_send = false;
    s_fail_send_at = -1;
    s_reply_status = 200;
    s_reply_body = "{\"ok\":true}";
    s_reply_on_end = true;
    s_timeout_mode = false;
    s_cb = NULL;
    s_cb_ctx = NULL;
    s_last_verb[0] = '\0';
    s_last_path[0] = '\0';
    s_saw_ct_json = false;
    s_saw_req_id = false;
    s_saw_app_id = false;
    s_wire_len = 0;
    s_wire[0] = '\0';
    s_saw_end_body = false;
    s_done_count = 0;
}

int64_t noise_ctrl_req_open(const char *verb, const char *path, const char *const *headers,
                            bool end_body, noise_ctrl_req_cb cb, void *ctx) {
    assert(!end_body);
    s_open_calls++;
    if (s_fail_open) return 0;
    snprintf(s_last_verb, sizeof(s_last_verb), "%s", verb);
    snprintf(s_last_path, sizeof(s_last_path), "%s", path);
    for (const char *const *h = headers; h && *h; h += 2) {
        if (!strcmp(h[0], "Content-Type") && !strcmp(h[1], "application/json")) s_saw_ct_json = true;
        if (!strcmp(h[0], "x-request-id") && strncmp(h[1], "cam-", 4) == 0) s_saw_req_id = true;
        if (!strcmp(h[0], "x-app-id") && !strcmp(h[1], "hatch-web")) s_saw_app_id = true;
    }
    s_cb = cb;
    s_cb_ctx = ctx;
    return ++s_next_id;
}

bool noise_ctrl_req_send(int64_t id, const void *data, size_t len, bool end_body, int wait_ms) {
    (void)id;
    (void)wait_ms;
    assert(len <= 2048);
    assert(!s_saw_end_body);
    if (s_fail_send && (s_fail_send_at < 0 || s_send_chunks == s_fail_send_at)) {
        return false;
    }
    s_send_chunks++;
    assert(s_wire_len + len < sizeof(s_wire));
    memcpy(s_wire + s_wire_len, data, len);
    s_wire_len += len;
    s_wire[s_wire_len] = '\0';
    if (end_body) {
        s_saw_end_body = true;
        if (s_reply_on_end && s_cb) {
            s_cb(s_cb_ctx, s_reply_status, (const uint8_t *)s_reply_body,
                 s_reply_body ? strlen(s_reply_body) : 0, true);
        }
    }
    return true;
}

void noise_ctrl_req_cancel(int64_t id) {
    s_cancel_calls++;
    s_last_cancelled = id;
}

size_t noise_ctrl_req_max_body(void) { return 4096; }

int main(void) {
    /* 1. Validation tests */
    assert(camera_chat_is_jpeg_base64("/9j/AA==", 8));
    assert(camera_chat_is_jpeg_base64("/9j/AAAA", 8));
    assert(!camera_chat_is_jpeg_base64(NULL, 8));
    assert(!camera_chat_is_jpeg_base64("/9j/", 3));
    assert(!camera_chat_is_jpeg_base64("AAAA", 4));
    assert(!camera_chat_is_jpeg_base64("/9j/A=AA", 8));
    assert(!camera_chat_is_jpeg_base64("/9j/AA!=", 8));

    /* 2. Header formatting + sanitization */
    char head[CAMERA_CHAT_HEAD_MAX];
    assert(camera_chat_image_head(head, 32, "gadget-1") == 0);
    size_t hlen = camera_chat_image_head(head, sizeof(head), "gadget-1\"\\\n:ok");
    assert(hlen > 0);
    assert(strstr(head, "\"node_id\":\"gadget-1:ok\"") != NULL);

    /* 3. Invalid payload does not touch transport */
    reset_mock();
    char err[128] = {0};
    assert(!camera_chat_upload_jpeg("gadget-1", "notjpeg!", 8, 5000, err, sizeof(err)));
    assert(s_open_calls == 0);
    assert(strstr(err, "invalid JPEG") != NULL);

    /* 4. Multi-chunk happy path (> 4096 bytes base64) */
    reset_mock();
    char big[5004];
    memcpy(big, "/9j/", 4);
    for (size_t i = 4; i < 5000; i++) big[i] = 'A';
    big[5000] = '\0';
    err[0] = '\0';
    assert(camera_chat_upload_jpeg("gadget-abc123", big, 5000, 5000, err, sizeof(err)));
    assert(s_open_calls == 1);
    assert(strcmp(s_last_verb, "POST") == 0);
    assert(strcmp(s_last_path, "/chat/stream") == 0);
    assert(s_saw_ct_json && s_saw_req_id && s_saw_app_id);
    assert(s_saw_end_body);
    assert(s_send_chunks >= 5); /* head + 3 chunks of 5000 + tail */
    assert(s_cancel_calls == 0);
    printf("WIRE:%s\n", s_wire);

    /* 5. HTTP 400 error */
    reset_mock();
    s_reply_status = 400;
    s_reply_body = "{\"error\":\"bad request\"}";
    err[0] = '\0';
    assert(!camera_chat_upload_jpeg("gadget-1", "/9j/AA==", 8, 5000, err, sizeof(err)));
    assert(strstr(err, "HTTP 400") != NULL);
    assert(strstr(err, "bad request") != NULL);
    assert(s_cancel_calls == 0);

    /* 6. Session not connected (open fails) */
    reset_mock();
    s_fail_open = true;
    err[0] = '\0';
    assert(!camera_chat_upload_jpeg("gadget-1", "/9j/AA==", 8, 5000, err, sizeof(err)));
    assert(strstr(err, "not connected") != NULL);

    /* 7. Transport drop (status < 0) */
    reset_mock();
    s_reply_status = -1;
    s_reply_body = NULL;
    err[0] = '\0';
    assert(!camera_chat_upload_jpeg("gadget-1", "/9j/AA==", 8, 5000, err, sizeof(err)));
    assert(strstr(err, "dropped") != NULL);

    /* 8. Timeout cancels stream and ignores late callback */
    reset_mock();
    s_reply_on_end = false;
    s_timeout_mode = true;
    err[0] = '\0';
    assert(!camera_chat_upload_jpeg("gadget-1", "/9j/AA==", 8, 500, err, sizeof(err)));
    assert(strstr(err, "timed out") != NULL);
    assert(s_cancel_calls == 1);
    /* Fire stale callback after return: must not crash or affect next call */
    s_cb(s_cb_ctx, 200, (const uint8_t *)"late", 4, true);

    /* 9. Send failure cancels stream */
    reset_mock();
    s_fail_send = true;
    s_fail_send_at = 1;
    err[0] = '\0';
    assert(!camera_chat_upload_jpeg("gadget-1", "/9j/AA==", 8, 5000, err, sizeof(err)));
    assert(s_cancel_calls == 1);

    /* 10. NO_SESSION status and NULL err buffer must not crash */
    reset_mock();
    s_reply_status = NOISE_CTRL_REQ_NO_SESSION;
    s_reply_body = NULL;
    err[0] = '\0';
    assert(!camera_chat_upload_jpeg("gadget-1", "/9j/AA==", 8, 5000, err, sizeof(err)));
    assert(strstr(err, "not connected") != NULL);
    reset_mock();
    s_reply_status = 500;
    s_reply_body = "boom";
    assert(!camera_chat_upload_jpeg("gadget-1", "/9j/AA==", 8, 5000, NULL, 0));

    printf("OK\n");
    return 0;
}
"""


class CameraChatUploadTest(unittest.TestCase):
    def test_upload_state_machine_and_json_payload(self) -> None:
        cc = shlex.split(os.environ.get("CC", "cc"))
        if not cc or shutil.which(cc[0]) is None:
            self.skipTest("C compiler not available")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name, text in STUBS.items():
                (out / name).parent.mkdir(parents=True, exist_ok=True)
                (out / name).write_text(text)
            harness = out / "harness.c"
            harness.write_text(HARNESS)
            binary = out / "camera_chat_upload_harness"
            proc = subprocess.run(
                [
                    *cc,
                    "-std=gnu11",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    *SANITIZE,
                    "-I",
                    str(out),
                    "-I",
                    str(MAIN),
                    str(harness),
                    str(MAIN / "camera_chat_upload.c"),
                    "-o",
                    str(binary),
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = subprocess.run([str(binary)], text=True, capture_output=True, env=ENV)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            lines = proc.stdout.splitlines()
            self.assertEqual(lines[-1], "OK")
            wire_line = next(l for l in lines if l.startswith("WIRE:"))
            payload = json.loads(wire_line[len("WIRE:"):])
            self.assertEqual(payload["node_id"], "gadget-abc123")
            self.assertEqual(payload["message"], "")
            self.assertEqual(payload["output_modality"], "text")
            self.assertEqual(len(payload["items"]), 1)
            item = payload["items"][0]
            self.assertEqual(item["type"], "image")
            self.assertEqual(item["mime_type"], "image/jpeg")
            self.assertEqual(item["filename"], "photo.jpg")
            self.assertEqual(item["data_base64"], "/9j/" + "A" * 4996)

    def test_cores3_camera_capture_wiring(self) -> None:
        app = (MAIN / "app.c").read_text()
        task = app[app.index("static void watcher_camera_capture_task(void *arg) {"):]
        task = task[:task.index("vTaskDeleteWithCaps(NULL);")]
        self.assertIn("camera_chat_upload_jpeg(", task)
        self.assertIn('cJSON_AddBoolToObject(payload, "sent_to_chat", true);', task)
        nc = (MAIN / "noise_control.cpp").read_text()
        cap = nc[nc.index('add_command(commands, "camera.capture",'):]
        cap = cap[:cap.index("timeout_ms")]
        self.assertIn("send it directly to the chat as an image attachment", cap)


if __name__ == "__main__":
    unittest.main()
