/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#include "camera_chat_upload.h"

#include <stdint.h>
#include <stdio.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "sdkconfig.h"
#endif

#define CAMERA_CHAT_NODE_MAX 64u
#define CAMERA_CHAT_CHUNK_MAX 2048u
#define CAMERA_CHAT_SEND_WAIT_MS 500
#define CAMERA_CHAT_ERR_BODY_CAP 128u

static const char CAMERA_CHAT_IMAGE_FIELDS[] =
    "\"message\":\"\",\"output_modality\":\"text\","
    "\"items\":[{\"type\":\"image\",\"mime_type\":\"image/jpeg\","
    "\"filename\":\"photo.jpg\",\"data_base64\":\"";

bool camera_chat_is_jpeg_base64(const char *data, size_t len)
{
    /* Every JPEG begins FF D8 FF, whose first four base64 bytes are /9j/. */
    if (!data || len < 4 || (len % 4) != 0 || memcmp(data, "/9j/", 4) != 0) {
        return false;
    }
    bool padding = false;
    for (size_t i = 4; i < len; i++) {
        unsigned char c = (unsigned char)data[i];
        if (c == '=') {
            if (i < len - 2) {
                return false;
            }
            padding = true;
        } else if (padding || !((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
                                (c >= '0' && c <= '9') || c == '+' || c == '/')) {
            return false;
        }
    }
    return true;
}

size_t camera_chat_image_head(char *out, size_t cap, const char *node_id)
{
    static const char prefix[] = "{\"node_id\":\"";
    const size_t prefix_len = sizeof(prefix) - 1;
    const size_t fields_len = sizeof(CAMERA_CHAT_IMAGE_FIELDS) - 1;
    if (!out || cap < prefix_len + CAMERA_CHAT_NODE_MAX + 2 + fields_len + 1) {
        return 0;
    }
    size_t o = 0;
    memcpy(out + o, prefix, prefix_len);
    o += prefix_len;
    size_t k = 0;
    for (const char *c = node_id ? node_id : ""; *c && k < CAMERA_CHAT_NODE_MAX; c++) {
        char ch = *c;
        if ((ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9') ||
            ch == '-' || ch == '_' || ch == '.' || ch == ':') {
            out[o++] = ch;
            k++;
        }
    }
    out[o++] = '"';
    out[o++] = ',';
    memcpy(out + o, CAMERA_CHAT_IMAGE_FIELDS, fields_len);
    o += fields_len;
    out[o] = '\0';
    return o;
}

#if !defined(ESP_PLATFORM) || CONFIG_HOMEHUB_DAEMON_REQUESTS

#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "noise_control.h"

static const char *TAG = "link.cam_chat";

typedef struct {
    SemaphoreHandle_t lock;
    SemaphoreHandle_t done_sem;
    portMUX_TYPE mux;
    uint32_t gen;
    int status;
    bool done;
    char body[CAMERA_CHAT_ERR_BODY_CAP];
    size_t body_len;
} cam_upload_state_t;

static cam_upload_state_t s_up = {
    .mux = portMUX_INITIALIZER_UNLOCKED,
};

static void set_err(char *err, size_t err_cap, const char *msg)
{
    if (err && err_cap) {
        snprintf(err, err_cap, "%s", msg ? msg : "upload failed");
    }
}

static bool init_sync(void)
{
    if (!s_up.lock) {
        SemaphoreHandle_t m = xSemaphoreCreateMutex();
        if (!m) return false;
        taskENTER_CRITICAL(&s_up.mux);
        if (!s_up.lock) {
            s_up.lock = m;
            m = NULL;
        }
        taskEXIT_CRITICAL(&s_up.mux);
        if (m) vSemaphoreDelete(m);
    }
    if (!s_up.done_sem) {
        SemaphoreHandle_t s = xSemaphoreCreateBinary();
        if (!s) return false;
        taskENTER_CRITICAL(&s_up.mux);
        if (!s_up.done_sem) {
            s_up.done_sem = s;
            s = NULL;
        }
        taskEXIT_CRITICAL(&s_up.mux);
        if (s) vSemaphoreDelete(s);
    }
    return true;
}

static void on_upload_frame(void *ctx, int status, const uint8_t *data, size_t len, bool end)
{
    uint32_t gen = (uint32_t)(uintptr_t)ctx;
    bool signal = false;
    taskENTER_CRITICAL(&s_up.mux);
    if (gen == s_up.gen) {
        if (status != 0 && (s_up.status == 0 || status < 0)) {
            s_up.status = status;
        }
        if (data && len && s_up.body_len + 1 < sizeof(s_up.body)) {
            size_t room = sizeof(s_up.body) - 1 - s_up.body_len;
            size_t take = len < room ? len : room;
            for (size_t i = 0; i < take; i++) {
                unsigned char c = data[i];
                s_up.body[s_up.body_len++] = (c >= 0x20 && c < 0x7f) ? (char)c : ' ';
            }
            s_up.body[s_up.body_len] = '\0';
        }
        if (end && !s_up.done) {
            s_up.done = true;
            signal = true;
        }
    }
    taskEXIT_CRITICAL(&s_up.mux);
    if (signal && s_up.done_sem) {
        xSemaphoreGive(s_up.done_sem);
    }
}

static bool upload_is_done(uint32_t gen)
{
    taskENTER_CRITICAL(&s_up.mux);
    bool done = (s_up.gen != gen) || s_up.done;
    taskEXIT_CRITICAL(&s_up.mux);
    return done;
}

/* Returns 1 if sent (or server already finished), 0 on send error, -1 on timeout. */
static int send_chunked(int64_t id, uint32_t gen, const void *data, size_t len,
                        bool end_body, size_t chunk_max, int64_t deadline_us)
{
    const uint8_t *p = (const uint8_t *)data;
    size_t off = 0;
    do {
        if (upload_is_done(gen)) {
            return 1;
        }
        int64_t left_ms = (deadline_us - esp_timer_get_time()) / 1000;
        if (left_ms <= 0) {
            return -1;
        }
        size_t rem = len - off;
        size_t k = rem < chunk_max ? rem : chunk_max;
        bool last = end_body && (off + k == len);
        int wait_ms = left_ms < CAMERA_CHAT_SEND_WAIT_MS ? (int)left_ms : CAMERA_CHAT_SEND_WAIT_MS;
        if (!noise_ctrl_req_send(id, p + off, k, last, wait_ms)) {
            return esp_timer_get_time() >= deadline_us ? -1 : 0;
        }
        off += k;
    } while (off < len);
    return 1;
}

bool camera_chat_upload_jpeg(const char *node_id, const char *jpeg_base64, size_t len,
                             int timeout_ms, char *err, size_t err_cap)
{
    if (!jpeg_base64 || len == 0 || len > CAMERA_CHAT_PHOTO_MAX ||
        !camera_chat_is_jpeg_base64(jpeg_base64, len)) {
        set_err(err, err_cap, "invalid JPEG payload");
        return false;
    }
    char head[CAMERA_CHAT_HEAD_MAX];
    size_t head_len = camera_chat_image_head(head, sizeof(head), node_id);
    if (!head_len) {
        set_err(err, err_cap, "failed to format chat image request");
        return false;
    }
    if (!init_sync()) {
        set_err(err, err_cap, "out of memory");
        return false;
    }
    if (timeout_ms <= 0) {
        timeout_ms = 15000;
    }
    int64_t start_us = esp_timer_get_time();
    int64_t deadline_us = start_us + (int64_t)timeout_ms * 1000;

    if (xSemaphoreTake(s_up.lock, pdMS_TO_TICKS(timeout_ms)) != pdTRUE) {
        set_err(err, err_cap, "another photo upload is already in progress");
        return false;
    }

    taskENTER_CRITICAL(&s_up.mux);
    uint32_t gen = ++s_up.gen;
    s_up.status = 0;
    s_up.done = false;
    s_up.body[0] = '\0';
    s_up.body_len = 0;
    taskEXIT_CRITICAL(&s_up.mux);
    xSemaphoreTake(s_up.done_sem, 0);

    char req_id[40];
    snprintf(req_id, sizeof(req_id), "cam-%08lx-%08lx",
             (unsigned long)esp_random(), (unsigned long)esp_random());
    const char *headers[] = {
        "Content-Type", "application/json",
        "x-request-id", req_id,
        "x-app-id", "hatch-web",
        NULL
    };

    int64_t id = noise_ctrl_req_open("POST", "/chat/stream", headers, false,
                                     on_upload_frame, (void *)(uintptr_t)gen);
    if (!id) {
        taskENTER_CRITICAL(&s_up.mux);
        s_up.gen++;
        taskEXIT_CRITICAL(&s_up.mux);
        xSemaphoreGive(s_up.lock);
        set_err(err, err_cap, "session not connected or busy");
        return false;
    }

    size_t chunk_max = noise_ctrl_req_max_body();
    if (chunk_max == 0 || chunk_max > CAMERA_CHAT_CHUNK_MAX) {
        chunk_max = CAMERA_CHAT_CHUNK_MAX;
    }

    int send_res = send_chunked(id, gen, head, head_len, false, chunk_max, deadline_us);
    if (send_res > 0) {
        send_res = send_chunked(id, gen, jpeg_base64, len, false, chunk_max, deadline_us);
    }
    if (send_res > 0) {
        send_res = send_chunked(id, gen, CAMERA_CHAT_TAIL, sizeof(CAMERA_CHAT_TAIL) - 1,
                                true, chunk_max, deadline_us);
    }

    bool timed_out = (send_res < 0);
    while (send_res > 0 && !upload_is_done(gen)) {
        int64_t left_ms = (deadline_us - esp_timer_get_time()) / 1000;
        if (left_ms <= 0) {
            timed_out = true;
            break;
        }
        TickType_t wait_ticks = pdMS_TO_TICKS((uint32_t)left_ms);
        if (wait_ticks == 0) wait_ticks = 1;
        xSemaphoreTake(s_up.done_sem, wait_ticks);
    }

    int status = 0;
    bool done = false;
    char body[CAMERA_CHAT_ERR_BODY_CAP];
    taskENTER_CRITICAL(&s_up.mux);
    if (s_up.gen == gen) {
        status = s_up.status;
        done = s_up.done;
        memcpy(body, s_up.body, sizeof(body));
        s_up.gen++;
    } else {
        body[0] = '\0';
    }
    taskEXIT_CRITICAL(&s_up.mux);

    if (!done) {
        noise_ctrl_req_cancel(id);
    }
    xSemaphoreGive(s_up.lock);

    bool ok = done && status >= 200 && status < 300;
    int elapsed_ms = (int)((esp_timer_get_time() - start_us) / 1000);
    (void)elapsed_ms;
    if (!ok) {
        char reason[160];
        if (timed_out) {
            snprintf(reason, sizeof(reason), "chat photo upload timed out");
        } else if (send_res == 0) {
            snprintf(reason, sizeof(reason), "failed to send photo body to chat");
        } else if (status == NOISE_CTRL_REQ_NO_SESSION) {
            snprintf(reason, sizeof(reason), "chat session not connected");
        } else if (status < 0) {
            snprintf(reason, sizeof(reason), "chat session dropped during photo upload");
        } else if (status > 0) {
            if (body[0]) {
                snprintf(reason, sizeof(reason), "chat rejected photo (HTTP %d: %.80s)", status, body);
            } else {
                snprintf(reason, sizeof(reason), "chat rejected photo (HTTP %d)", status);
            }
        } else {
            snprintf(reason, sizeof(reason), "chat photo upload failed");
        }
        set_err(err, err_cap, reason);
        ESP_LOGW(TAG, "POST /chat/stream photo failed: %s (status=%d, %u b64 bytes, %d ms)",
                 reason, status, (unsigned)len, elapsed_ms);
    } else {
        ESP_LOGI(TAG, "POST /chat/stream photo ok: HTTP %d (%u b64 bytes, %d ms)",
                 status, (unsigned)len, elapsed_ms);
    }
    return ok;
}

#else

bool camera_chat_upload_jpeg(const char *node_id, const char *jpeg_base64, size_t len,
                             int timeout_ms, char *err, size_t err_cap)
{
    (void)node_id;
    (void)jpeg_base64;
    (void)len;
    (void)timeout_ms;
    if (err && err_cap) {
        snprintf(err, err_cap, "daemon requests not enabled");
    }
    return false;
}

#endif
