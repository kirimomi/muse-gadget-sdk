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
"""Host unit tests for Gemini TTS core parser/builder, settings, BLE gate, and redaction."""

from __future__ import annotations

import base64
import json
import os
import shlex
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MUSE = ROOT / "components" / "muse"
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "tools"))
from host_sanitizers import sanitizer_flags  # noqa: E402
import redact  # noqa: E402


CORE_HARNESS = r"""
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "muse_tts_core.h"

typedef struct {
    int16_t *samples;
    size_t len;
    size_t cap;
    int last_rate;
    size_t abort_after;
} sink_t;

static bool on_pcm(const int16_t *pcm, size_t n, int rate, void *ctx)
{
    sink_t *s = (sink_t *)ctx;
    s->last_rate = rate;
    for (size_t i = 0; i < n; i++) {
        if (s->len < s->cap) {
            s->samples[s->len] = pcm[i];
        }
        s->len++;
        if (s->abort_after && s->len >= s->abort_after) {
            return false;
        }
    }
    return true;
}

static uint8_t *read_stdin_all(size_t *out_len)
{
    size_t cap = 4096, len = 0;
    uint8_t *buf = (uint8_t *)malloc(cap);
    assert(buf);
    for (;;) {
        if (len == cap) {
            cap *= 2;
            buf = (uint8_t *)realloc(buf, cap);
            assert(buf);
        }
        size_t n = fread(buf + len, 1, cap - len, stdin);
        len += n;
        if (!n) break;
    }
    *out_len = len;
    return buf;
}

int main(int argc, char **argv)
{
    if (argc >= 2 && strcmp(argv[1], "selftest") == 0) {
        /* Validators */
        assert(muse_tts_validate_key("", 128));
        assert(muse_tts_validate_key("AI" "za" "0" "00000000000000000000000000000000", 128));
        assert(!muse_tts_validate_key("bad key", 128));
        assert(!muse_tts_validate_key("bad\nkey", 128));
        assert(!muse_tts_validate_key("abcd", 3));

        assert(muse_tts_validate_ident("", 63));
        assert(muse_tts_validate_ident("gemini-3.8-flash-lite-tts", 63));
        assert(muse_tts_validate_ident("Kore", 31));
        assert(!muse_tts_validate_ident("../evil", 63));
        assert(!muse_tts_validate_ident("a/b", 63));
        assert(!muse_tts_validate_ident("a?key=x", 63));
        assert(!muse_tts_validate_ident(".hidden", 63));
        assert(!muse_tts_validate_ident("-flag", 63));
        assert(!muse_tts_validate_ident("a..b", 63));

        /* URL builder */
        char url[192];
        assert(muse_tts_build_url("gemini-3.8-flash-lite-tts", url, sizeof(url)));
        assert(strcmp(url,
            "https://generativelanguage.googleapis.com/v1beta/models/"
            "gemini-3.8-flash-lite-tts:streamGenerateContent?alt=sse") == 0);
        assert(!muse_tts_build_url("", url, sizeof(url)));
        assert(!muse_tts_build_url("../x", url, sizeof(url)));
        assert(!muse_tts_build_url("gemini-3.8-flash-lite-tts", url, 32));

        /* Tight request buffer rejection */
        char small[32];
        assert(muse_tts_build_request("hello", "Kore", small, sizeof(small)) == 0);
        assert(muse_tts_build_request("", "Kore", url, sizeof(url)) == 0);
        assert(muse_tts_build_request("hello", "../bad", url, sizeof(url)) == 0);
        assert(muse_tts_build_request_n("hello world", 0, "Kore", url, sizeof(url)) == 0);
        char req_n[256], req_s[256];
        size_t nn = muse_tts_build_request_n("hello world", 5, "Kore", req_n, sizeof(req_n));
        size_t ns = muse_tts_build_request("hello", "Kore", req_s, sizeof(req_s));
        assert(nn > 0 && nn == ns && memcmp(req_n, req_s, nn) == 0);
        return 0;
    }

    if (argc == 2 && strcmp(argv[1], "chunks") == 0) {
        size_t in_len = 0;
        uint8_t *in = read_stdin_all(&in_len);
        const char *text = (const char *)in;
        size_t cursor = 0;
        bool first = true;
        muse_tts_chunk_t c;
        while (muse_tts_next_chunk(text, in_len, &cursor, first, &c)) {
            assert(c.len > 0);
            assert(c.start + c.len <= in_len);
            assert(cursor >= c.start + c.len);
            assert(cursor <= in_len);
            printf("%zu:%zu:%zu:", c.start, c.len, cursor);
            /* Escape newlines so each chunk fits on one output line. */
            for (size_t i = 0; i < c.len; i++) {
                char ch = text[c.start + i];
                if (ch == '\n') {
                    fputs("\\n", stdout);
                } else if (ch == '\r') {
                    fputs("\\r", stdout);
                } else if (ch == '\\') {
                    fputs("\\\\", stdout);
                } else {
                    putchar((unsigned char)ch);
                }
            }
            putchar('\n');
            first = false;
        }
        free(in);
        return 0;
    }

    if (argc == 4 && strcmp(argv[1], "request") == 0) {
        char out[4096];
        size_t n = muse_tts_build_request(argv[2], argv[3], out, sizeof(out));
        assert(n > 0);
        fwrite(out, 1, n, stdout);
        return 0;
    }

    if (argc >= 3 && strcmp(argv[1], "parse") == 0) {
        size_t step = (size_t)strtoul(argv[2], NULL, 10);
        size_t abort_after = argc >= 4 ? (size_t)strtoul(argv[3], NULL, 10) : 0;
        size_t in_len = 0;
        uint8_t *in = read_stdin_all(&in_len);

        sink_t sink = {
            .samples = (int16_t *)malloc(16384 * sizeof(int16_t)),
            .len = 0,
            .cap = 16384,
            .last_rate = 0,
            .abort_after = abort_after,
        };
        assert(sink.samples);

        muse_tts_parser_t p;
        muse_tts_parser_init(&p, on_pcm, &sink);
        bool ok = true;
        for (size_t off = 0; off < in_len; ) {
            size_t chunk = step && off + step < in_len ? step : in_len - off;
            if (!muse_tts_parser_feed(&p, in + off, chunk)) {
                ok = false;
                break;
            }
            off += chunk;
        }
        if (ok) {
            ok = muse_tts_parser_finish(&p);
        }
        printf("ok=%d rate=%d total=%zu err=%s\n", ok ? 1 : 0, p.sample_rate, sink.len, p.err_status);
        for (size_t i = 0; i < sink.len && i < sink.cap; i++) {
            printf("%d%c", sink.samples[i], (i + 1 == sink.len) ? '\n' : ',');
        }
        free(sink.samples);
        free(in);
        return 0;
    }
    return 2;
}
"""


SETTINGS_HARNESS = r"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CONFIG_MUSE_DEFAULT_VOLUME 100
#define CONFIG_MUSE_GEMINI_TTS 1
#define CONFIG_MUSE_GEMINI_TTS_MODEL "gemini-3.8-flash-lite-tts"
#define CONFIG_MUSE_GEMINI_TTS_VOICE "Kore"

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_ARG 0x102
#define ESP_ERR_INVALID_SIZE 0x104
#define ESP_ERR_NVS_NOT_FOUND 0x1102
#define ESP_ERR_NVS_NO_FREE_PAGES 0x110d
#define ESP_ERR_NVS_NEW_VERSION_FOUND 0x1110
#define ESP_ERR_NVS_REMOVE_FAILED 0x1117
static const char *esp_err_to_name(esp_err_t e) { (void)e; return "err"; }
#define ESP_LOGI(tag, ...) do { (void)(tag); if (0) printf(__VA_ARGS__); } while (0)
#define ESP_LOGW(tag, ...) do { (void)(tag); if (0) printf(__VA_ARGS__); } while (0)
#define ESP_LOGE(tag, ...) do { (void)(tag); if (0) printf(__VA_ARGS__); } while (0)
#define ESP_ERROR_CHECK(x) assert((x) == ESP_OK)

typedef int SemaphoreHandle_t;
#define portMAX_DELAY 0
static SemaphoreHandle_t xSemaphoreCreateMutex(void) { return 1; }
static void xSemaphoreTake(SemaphoreHandle_t s, int t) { (void)s; (void)t; }
static void xSemaphoreGive(SemaphoreHandle_t s) { (void)s; }

typedef struct { char key[32]; char val[256]; uint16_t u16; uint8_t u8; int kind; } kv_t;
static kv_t store[64];
static size_t store_n;

typedef int nvs_handle_t;
typedef int nvs_open_mode_t;
#define NVS_READWRITE 1
#define NVS_READONLY 0
static esp_err_t nvs_flash_init(void) { return ESP_OK; }
static esp_err_t nvs_flash_erase(void) { store_n = 0; return ESP_OK; }
static esp_err_t nvs_open(const char *ns, nvs_open_mode_t m, nvs_handle_t *h) { (void)ns; (void)m; *h = 1; return ESP_OK; }
static void nvs_close(nvs_handle_t h) { (void)h; }
static esp_err_t nvs_commit(nvs_handle_t h) { (void)h; return ESP_OK; }

static kv_t *find_kv(const char *k) {
    for (size_t i = 0; i < store_n; i++) if (strcmp(store[i].key, k) == 0) return &store[i];
    return NULL;
}
static kv_t *get_or_add(const char *k) {
    kv_t *e = find_kv(k);
    if (e) return e;
    assert(store_n < 64);
    e = &store[store_n++];
    memset(e, 0, sizeof(*e));
    snprintf(e->key, sizeof(e->key), "%s", k);
    return e;
}
static esp_err_t nvs_get_u8(nvs_handle_t h, const char *k, uint8_t *o) {
    (void)h; kv_t *e = find_kv(k); if (!e || e->kind != 1) return ESP_ERR_NVS_NOT_FOUND; *o = e->u8; return ESP_OK;
}
static esp_err_t nvs_set_u8(nvs_handle_t h, const char *k, uint8_t v) {
    (void)h; kv_t *e = get_or_add(k); e->kind = 1; e->u8 = v; return ESP_OK;
}
static esp_err_t nvs_get_u16(nvs_handle_t h, const char *k, uint16_t *o) {
    (void)h; kv_t *e = find_kv(k); if (!e || e->kind != 2) return ESP_ERR_NVS_NOT_FOUND; *o = e->u16; return ESP_OK;
}
static esp_err_t nvs_set_u16(nvs_handle_t h, const char *k, uint16_t v) {
    (void)h; kv_t *e = get_or_add(k); e->kind = 2; e->u16 = v; return ESP_OK;
}
static esp_err_t nvs_get_str(nvs_handle_t h, const char *k, char *o, size_t *len) {
    (void)h; kv_t *e = find_kv(k); if (!e || e->kind != 3) return ESP_ERR_NVS_NOT_FOUND;
    size_t need = strlen(e->val) + 1;
    if (!o) { *len = need; return ESP_OK; }
    if (*len < need) return ESP_ERR_INVALID_SIZE;
    memcpy(o, e->val, need); *len = need; return ESP_OK;
}
static esp_err_t nvs_set_str(nvs_handle_t h, const char *k, const char *v) {
    (void)h; kv_t *e = get_or_add(k); e->kind = 3; snprintf(e->val, sizeof(e->val), "%s", v); return ESP_OK;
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
    char key[MUSE_GEMINI_KEY_MAX + 1], voice[MUSE_TTS_VOICE_MAX + 1], model[MUSE_TTS_MODEL_MAX + 1];
    assert(muse_settings_gemini_key_len() == 0);
    muse_settings_gemini_key(key);
    assert(key[0] == '\0');
    muse_settings_tts_voice(voice);
    assert(strcmp(voice, "Kore") == 0);
    muse_settings_tts_model(model);
    assert(strcmp(model, "gemini-3.8-flash-lite-tts") == 0);

    /* Reject invalid inputs without mutating state */
    assert(muse_settings_set_gemini_key("bad key with space") == ESP_ERR_INVALID_ARG);
    assert(muse_settings_gemini_key_len() == 0);
    assert(muse_settings_set_tts_voice("../bad") == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_tts_model("bad/model") == ESP_ERR_INVALID_ARG);

    /* Save valid values and verify reload from NVS */
    assert(muse_settings_set_gemini_key("AI" "za" "0" "00000000000000000000000000000000") == ESP_OK);
    assert(muse_settings_set_tts_voice("Aoede") == ESP_OK);
    assert(muse_settings_set_tts_model("gemini-3.8-flash-tts") == ESP_OK);
    assert(muse_settings_gemini_key_len() == strlen("AI" "za" "0" "00000000000000000000000000000000"));

    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    muse_settings_gemini_key(key);
    muse_settings_tts_voice(voice);
    muse_settings_tts_model(model);
    assert(strcmp(key, "AI" "za" "0" "00000000000000000000000000000000") == 0);
    assert(strcmp(voice, "Aoede") == 0);
    assert(strcmp(model, "gemini-3.8-flash-tts") == 0);

    /* Owner wipe clears RAM key and resets defaults */
    muse_settings_forget_owner();
    assert(muse_settings_gemini_key_len() == 0);
    muse_settings_tts_voice(voice);
    muse_settings_tts_model(model);
    assert(strcmp(voice, "Kore") == 0);
    assert(strcmp(model, "gemini-3.8-flash-lite-tts") == 0);

    /* Clear via empty string */
    assert(muse_settings_set_gemini_key("AI" "za" "0" "00000000000000000000000000000000") == ESP_OK);
    assert(muse_settings_set_gemini_key("") == ESP_OK);
    assert(muse_settings_gemini_key_len() == 0);
    assert(muse_settings_set_tts_voice("Puck") == ESP_OK);
    assert(muse_settings_set_tts_voice("") == ESP_OK);
    muse_settings_tts_voice(voice);
    assert(strcmp(voice, "Kore") == 0);
    return 0;
}
"""


WORKER_HARNESS = r"""
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define CONFIG_MUSE_GEMINI_TTS 1
#define CONFIG_ESP_HTTP_CLIENT_ENABLE_CUSTOM_TRANSPORT 1

/* ---- Minimal ESP-IDF & FreeRTOS host shims for muse_tts.c ---- */

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_HTTP_EAGAIN 0x7007
static const char *esp_err_to_name(esp_err_t e) { return e == ESP_OK ? "ESP_OK" : "ESP_FAIL"; }
#define ESP_LOGI(tag, ...) do { (void)(tag); if (0) printf(__VA_ARGS__); } while (0)
#define ESP_LOGW(tag, ...) do { (void)(tag); if (0) printf(__VA_ARGS__); } while (0)
#define ESP_LOGE(tag, ...) do { (void)(tag); if (0) printf(__VA_ARGS__); } while (0)

#define MALLOC_CAP_SPIRAM 1
#define MALLOC_CAP_8BIT 2
#define MALLOC_CAP_DEFAULT 4
static void *heap_caps_malloc_prefer(size_t n, size_t cnt, ...) { (void)cnt; return malloc(n); }
static esp_err_t esp_crt_bundle_attach(void *conf) { (void)conf; return ESP_OK; }
static void mbedtls_platform_zeroize(void *buf, size_t len) { memset(buf, 0, len); }

static int64_t esp_timer_get_time(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000LL + ts.tv_nsec / 1000LL;
}

typedef int BaseType_t;
typedef uint32_t TickType_t;
#define pdPASS 1
#define pdTRUE 1
#define pdFALSE 0
#define portMAX_DELAY 0xffffffffu
#define pdMS_TO_TICKS(ms) ((TickType_t)(ms))
static void vTaskDelay(TickType_t ticks) {
    struct timespec ts = { .tv_sec = ticks / 1000, .tv_nsec = (long)(ticks % 1000) * 1000000L };
    nanosleep(&ts, NULL);
}

typedef struct {
    pthread_mutex_t mu;
} *SemaphoreHandle_t;

static SemaphoreHandle_t xSemaphoreCreateMutex(void) {
    SemaphoreHandle_t s = (SemaphoreHandle_t)calloc(1, sizeof(*s));
    pthread_mutex_init(&s->mu, NULL);
    return s;
}
static void xSemaphoreTake(SemaphoreHandle_t s, TickType_t t) { (void)t; pthread_mutex_lock(&s->mu); }
static void xSemaphoreGive(SemaphoreHandle_t s) { pthread_mutex_unlock(&s->mu); }

typedef struct {
    pthread_mutex_t mu;
    uint8_t *buf;
    size_t cap;
    size_t head;
    size_t tail;
    size_t count;
} *StreamBufferHandle_t;

static StreamBufferHandle_t xStreamBufferCreateWithCaps(size_t cap, size_t trig, int caps) {
    (void)trig; (void)caps;
    StreamBufferHandle_t sb = (StreamBufferHandle_t)calloc(1, sizeof(*sb));
    pthread_mutex_init(&sb->mu, NULL);
    sb->buf = (uint8_t *)malloc(cap);
    sb->cap = cap - 1;   /* match FreeRTOS usable capacity */
    return sb;
}
static StreamBufferHandle_t xStreamBufferCreate(size_t cap, size_t trig) {
    return xStreamBufferCreateWithCaps(cap, trig, 0);
}
static void xStreamBufferReset(StreamBufferHandle_t sb) {
    pthread_mutex_lock(&sb->mu);
    sb->head = sb->tail = sb->count = 0;
    pthread_mutex_unlock(&sb->mu);
}
static size_t xStreamBufferSpacesAvailable(StreamBufferHandle_t sb) {
    pthread_mutex_lock(&sb->mu);
    size_t sp = sb->cap - sb->count;
    pthread_mutex_unlock(&sb->mu);
    return sp;
}
static size_t xStreamBufferSend(StreamBufferHandle_t sb, const void *data, size_t len, TickType_t t) {
    (void)t;
    pthread_mutex_lock(&sb->mu);
    size_t sp = sb->cap - sb->count;
    size_t take = len < sp ? len : sp;
    const uint8_t *src = (const uint8_t *)data;
    for (size_t i = 0; i < take; i++) {
        sb->buf[sb->tail] = src[i];
        sb->tail = (sb->tail + 1) % sb->cap;
    }
    sb->count += take;
    pthread_mutex_unlock(&sb->mu);
    return take;
}
static size_t xStreamBufferReceive(StreamBufferHandle_t sb, void *out, size_t len, TickType_t t) {
    (void)t;
    pthread_mutex_lock(&sb->mu);
    size_t take = len < sb->count ? len : sb->count;
    uint8_t *dst = (uint8_t *)out;
    for (size_t i = 0; i < take; i++) {
        dst[i] = sb->buf[sb->head];
        sb->head = (sb->head + 1) % sb->cap;
    }
    sb->count -= take;
    pthread_mutex_unlock(&sb->mu);
    return take;
}

typedef struct {
    pthread_t thr;
    pthread_mutex_t mu;
    pthread_cond_t cv;
    int notified;
    void (*fn)(void *);
    void *arg;
} *TaskHandle_t;

static TaskHandle_t s_worker_handle;
static void *task_trampoline(void *p) {
    TaskHandle_t h = (TaskHandle_t)p;
    h->fn(h->arg);
    return NULL;
}
static BaseType_t xTaskCreatePinnedToCoreWithCaps(void (*fn)(void *), const char *name, uint32_t stack,
                                                  void *arg, int prio, TaskHandle_t *out, int core, int caps) {
    (void)name; (void)stack; (void)prio; (void)core; (void)caps;
    TaskHandle_t h = (TaskHandle_t)calloc(1, sizeof(*h));
    pthread_mutex_init(&h->mu, NULL);
    pthread_cond_init(&h->cv, NULL);
    h->fn = fn;
    h->arg = arg;
    s_worker_handle = h;
    *out = h;
    pthread_create(&h->thr, NULL, task_trampoline, h);
    pthread_detach(h->thr);
    return pdPASS;
}
static void xTaskNotifyGive(TaskHandle_t h) {
    pthread_mutex_lock(&h->mu);
    h->notified++;
    pthread_cond_signal(&h->cv);
    pthread_mutex_unlock(&h->mu);
}
static uint32_t ulTaskNotifyTake(BaseType_t clear, TickType_t wait) {
    (void)clear; (void)wait;
    TaskHandle_t h = s_worker_handle;
    pthread_mutex_lock(&h->mu);
    while (h->notified == 0) {
        pthread_cond_wait(&h->cv, &h->mu);
    }
    uint32_t n = (uint32_t)h->notified;
    h->notified = 0;
    pthread_mutex_unlock(&h->mu);
    return n;
}

/* ---- Network proxy & settings stubs ---- */
typedef enum { NETWORK_PROXY_OFF = 0 } network_proxy_type_t;
typedef struct { network_proxy_type_t type; } network_proxy_config_t;
typedef void *esp_transport_handle_t;
static void network_proxy_get_active(network_proxy_config_t *p) { p->type = NETWORK_PROXY_OFF; }
static void network_proxy_wipe(void *p, size_t n) { memset(p, 0, n); }
static esp_transport_handle_t network_proxy_http_transport(bool tls) { (void)tls; return NULL; }
static void esp_transport_destroy(esp_transport_handle_t t) { (void)t; }

#include "muse_settings.h"
void muse_settings_gemini_key(char out[MUSE_GEMINI_KEY_MAX + 1]) { strcpy(out, "dummy-test-key"); }
void muse_settings_tts_voice(char out[MUSE_TTS_VOICE_MAX + 1]) { strcpy(out, "Kore"); }
void muse_settings_tts_model(char out[MUSE_TTS_MODEL_MAX + 1]) { strcpy(out, "gemini-3.8-flash-lite-tts"); }

/* ---- Programmable mock esp_http_client ---- */
typedef enum { HTTP_METHOD_GET = 0, HTTP_METHOD_POST = 1 } esp_http_client_method_t;
typedef struct {
    const char *url;
    esp_http_client_method_t method;
    int timeout_ms;
    int buffer_size;
    int buffer_size_tx;
    esp_err_t (*crt_bundle_attach)(void *);
    bool disable_auto_redirect;
    bool keep_alive_enable;
    esp_transport_handle_t transport;
} esp_http_client_config_t;

typedef struct {
    int status;
    char body[4096];
    size_t body_len;
    bool fail_open_once;        /* simulate stale keep-alive open failure */
    bool fail_headers_zero_once;/* simulate server closing idle keep-alive (status 0) */
    bool block_on_read;         /* return -ESP_ERR_HTTP_EAGAIN repeatedly until cancelled */
    bool wait_gate;             /* block open until consumer sets s_gate_open */
    bool complete;              /* esp_http_client_is_complete_data_received */
} mock_resp_t;

static pthread_mutex_t s_mock_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t s_mock_cv = PTHREAD_COND_INITIALIZER;
static mock_resp_t s_resps[8];
static int s_resp_count;
static int s_req_count;
static int s_open_calls;
static int s_close_calls;
static int s_clear_calls;
static char s_req_bodies[8][2048];
static bool s_gate_open;
static bool s_chunk1_entered;

struct mock_http_client {
    bool connected;
    int cur_resp;
    size_t rx_off;
    size_t tx_off;
    int status;
    bool eof_complete;
    bool resp_cleared;
};
typedef struct mock_http_client *esp_http_client_handle_t;

static esp_http_client_handle_t esp_http_client_init(const esp_http_client_config_t *cfg) {
    assert(cfg->keep_alive_enable);
    struct mock_http_client *c = (struct mock_http_client *)calloc(1, sizeof(*c));
    c->cur_resp = -1;
    return c;
}
static esp_err_t esp_http_client_set_header(esp_http_client_handle_t c, const char *k, const char *v) {
    (void)c; (void)k; (void)v; return ESP_OK;
}
static esp_err_t esp_http_client_set_timeout_ms(esp_http_client_handle_t c, int ms) { (void)c; (void)ms; return ESP_OK; }
static esp_err_t esp_http_client_clear_response_buffer(esp_http_client_handle_t c) {
    pthread_mutex_lock(&s_mock_mu);
    s_clear_calls++;
    c->resp_cleared = true;
    pthread_mutex_unlock(&s_mock_mu);
    return ESP_OK;
}
static esp_err_t esp_http_client_close(esp_http_client_handle_t c) {
    pthread_mutex_lock(&s_mock_mu);
    s_close_calls++;
    c->connected = false;
    pthread_mutex_unlock(&s_mock_mu);
    return ESP_OK;
}
static esp_err_t esp_http_client_cleanup(esp_http_client_handle_t c) { free(c); return ESP_OK; }

static esp_err_t esp_http_client_open(esp_http_client_handle_t c, int write_len) {
    (void)write_len;
    pthread_mutex_lock(&s_mock_mu);
    s_open_calls++;
    int idx = s_req_count;
    assert(idx < s_resp_count);
    mock_resp_t *r = &s_resps[idx];
    if (r->wait_gate) {
        s_chunk1_entered = true;
        pthread_cond_broadcast(&s_mock_cv);
        while (!s_gate_open) {
            pthread_cond_wait(&s_mock_cv, &s_mock_mu);
        }
    }
    if (r->fail_open_once) {
        r->fail_open_once = false;
        pthread_mutex_unlock(&s_mock_mu);
        return ESP_FAIL;
    }
    c->connected = true;
    c->cur_resp = idx;
    c->rx_off = 0;
    c->tx_off = 0;
    c->status = 0;
    c->eof_complete = false;
    s_req_bodies[idx][0] = '\0';
    pthread_mutex_unlock(&s_mock_mu);
    return ESP_OK;
}

static int esp_http_client_write(esp_http_client_handle_t c, const char *buf, int len) {
    pthread_mutex_lock(&s_mock_mu);
    int idx = c->cur_resp;
    size_t cap = sizeof(s_req_bodies[idx]) - 1;
    size_t take = c->tx_off + (size_t)len < cap ? (size_t)len : (cap - c->tx_off);
    memcpy(s_req_bodies[idx] + c->tx_off, buf, take);
    c->tx_off += take;
    s_req_bodies[idx][c->tx_off] = '\0';
    pthread_mutex_unlock(&s_mock_mu);
    return len;
}

static int64_t esp_http_client_fetch_headers(esp_http_client_handle_t c) {
    pthread_mutex_lock(&s_mock_mu);
    mock_resp_t *r = &s_resps[c->cur_resp];
    if (r->fail_headers_zero_once) {
        r->fail_headers_zero_once = false;
        c->status = 0;
        pthread_mutex_unlock(&s_mock_mu);
        return 0;
    }
    c->status = r->status;
    s_req_count++;
    pthread_cond_broadcast(&s_mock_cv);
    pthread_mutex_unlock(&s_mock_mu);
    return (int64_t)r->body_len;
}

static int esp_http_client_get_status_code(esp_http_client_handle_t c) { return c->status; }

static int esp_http_client_read(esp_http_client_handle_t c, char *buf, int len) {
    pthread_mutex_lock(&s_mock_mu);
    mock_resp_t *r = &s_resps[c->cur_resp];
    if (r->block_on_read) {
        s_chunk1_entered = true;
        pthread_cond_broadcast(&s_mock_cv);
        pthread_mutex_unlock(&s_mock_mu);
        vTaskDelay(10);
        return -ESP_ERR_HTTP_EAGAIN;
    }
    if (c->rx_off >= r->body_len) {
        c->eof_complete = r->complete;
        pthread_mutex_unlock(&s_mock_mu);
        return 0;
    }
    size_t rem = r->body_len - c->rx_off;
    size_t take = (size_t)len < rem ? (size_t)len : rem;
    memcpy(buf, r->body + c->rx_off, take);
    c->rx_off += take;
    pthread_mutex_unlock(&s_mock_mu);
    return (int)take;
}

static bool esp_http_client_is_complete_data_received(esp_http_client_handle_t c) {
    return c->eof_complete;
}

#include "host_compat.h"
#include "muse_tts.c"

static void reset_mock(int count) {
    pthread_mutex_lock(&s_mock_mu);
    memset(s_resps, 0, sizeof(s_resps));
    memset(s_req_bodies, 0, sizeof(s_req_bodies));
    s_resp_count = count;
    s_req_count = 0;
    s_open_calls = 0;
    s_close_calls = 0;
    s_clear_calls = 0;
    s_gate_open = false;
    s_chunk1_entered = false;
    pthread_mutex_unlock(&s_mock_mu);
}

static void set_sse_pcm_resp(int idx, const char *b64_pcm) {
    mock_resp_t *r = &s_resps[idx];
    r->status = 200;
    r->complete = true;
    int n = snprintf(r->body, sizeof(r->body),
                     "data: {\"candidates\":[{\"content\":{\"parts\":[{\"inlineData\":"
                     "{\"mimeType\":\"audio/L16;rate=24000\",\"data\":\"%s\"}}]}}]}\r\n\r\n",
                     b64_pcm);
    assert(n > 0 && (size_t)n < sizeof(r->body));
    r->body_len = (size_t)n;
}

static size_t drain_until_done(int16_t *dst, size_t cap, muse_tts_status_t *out_st) {
    size_t total = 0;
    for (int iter = 0; iter < 5000; iter++) {
        muse_tts_status_t st = muse_tts_status();
        int rate = 0;
        size_t got = 0;
        while ((got = muse_tts_read_pcm(dst + total, cap - total, &rate)) > 0) {
            assert(rate == 24000);
            total += got;
            assert(total <= cap);
        }
        if (st != MUSE_TTS_RUNNING) {
            *out_st = st;
            return total;
        }
        vTaskDelay(2);
    }
    assert(0 && "timeout waiting for TTS job");
    return 0;
}

int main(int argc, char **argv) {
    assert(argc == 5);
    const char *b64_0 = argv[1];
    const char *b64_1 = argv[2];
    const char *b64_2 = argv[3];
    size_t chunk_samples = (size_t)strtoul(argv[4], NULL, 10);

    assert(muse_tts_init());

    /* 3-chunk Japanese reply */
    const char *reply =
        "はい、わかりました。"
        "明日の東京の天気は晴れで、最高気温は22度の予報です。午前中は少し風が冷たいかもしれません。"
        "午後は暖かくなり、外出にはちょうどいい天気になりそうです。";
    size_t reply_len = strlen(reply);

    /* Calculate expected chunk 0 end offset */
    size_t c0_cur = 0;
    muse_tts_chunk_t c0;
    assert(muse_tts_next_chunk(reply, reply_len, &c0_cur, true, &c0));
    assert(c0_cur < reply_len);

    /* ---- Test 1: Parallel playback (chunk 0 audio plays before chunk 1 finishes) ---- */
    reset_mock(3);
    set_sse_pcm_resp(0, b64_0);
    set_sse_pcm_resp(1, b64_1);
    set_sse_pcm_resp(2, b64_2);
    s_resps[1].wait_gate = true;  /* Block chunk 1 until consumer has read chunk 0 PCM! */

    assert(muse_tts_start(reply, reply_len));

    /* Wait until consumer receives chunk 0 PCM while chunk 1 is still blocked at gate. */
    int16_t buf[1024];
    size_t read0 = 0;
    for (int iter = 0; iter < 1000 && read0 < chunk_samples; iter++) {
        int rate = 0;
        read0 += muse_tts_read_pcm(buf + read0, chunk_samples - read0, &rate);
        if (read0 < chunk_samples) vTaskDelay(2);
    }
    assert(read0 == chunk_samples);
    assert(muse_tts_status() == MUSE_TTS_RUNNING);
    assert(muse_tts_spoken_bytes() == c0_cur);

    /* Verify worker already entered chunk 1 while we read chunk 0, then release gate. */
    pthread_mutex_lock(&s_mock_mu);
    while (!s_chunk1_entered) {
        pthread_cond_wait(&s_mock_cv, &s_mock_mu);
    }
    s_gate_open = true;
    pthread_cond_broadcast(&s_mock_cv);
    pthread_mutex_unlock(&s_mock_mu);

    muse_tts_status_t st = MUSE_TTS_IDLE;
    size_t read_rest = drain_until_done(buf + read0, 1024 - read0, &st);
    assert(st == MUSE_TTS_DONE_OK);
    assert(read0 + read_rest == chunk_samples * 3);
    assert(muse_tts_spoken_bytes() == reply_len);
    assert(s_req_count == 3);
    assert(s_open_calls == 3);  /* keep-alive reused cleanly, no extra retries */
    assert(strstr(s_req_bodies[0], "はい、わかりました。") != NULL);
    assert(strstr(s_req_bodies[0], "明日の東京") == NULL);
    assert(strstr(s_req_bodies[1], "明日の東京") != NULL);
    assert(strstr(s_req_bodies[2], "午後は暖かく") != NULL);

    /* ---- Test 2: Stale keep-alive connection recovery (status 0 -> close + retry once) ---- */
    reset_mock(3);
    set_sse_pcm_resp(0, b64_0);
    set_sse_pcm_resp(1, b64_1);
    set_sse_pcm_resp(2, b64_2);
    s_resps[1].fail_headers_zero_once = true;
    s_resps[2].fail_open_once = true;

    assert(muse_tts_start(reply, reply_len));
    size_t got2 = drain_until_done(buf, 1024, &st);
    assert(st == MUSE_TTS_DONE_OK);
    assert(got2 == chunk_samples * 3);
    assert(s_req_count == 3);
    assert(s_open_calls == 5);  /* 3 chunks + 2 stale-conn retries */
    assert(s_clear_calls >= 2);

    /* ---- Test 3: Mid-reply error (chunk 1 HTTP 500) -> stops cleanly, reports spoken bytes ---- */
    reset_mock(3);
    set_sse_pcm_resp(0, b64_0);
    s_resps[1].status = 500;
    strcpy(s_resps[1].body, "{\"error\":{\"code\":500,\"status\":\"INTERNAL\"}}");
    s_resps[1].body_len = strlen(s_resps[1].body);
    s_resps[1].complete = true;
    set_sse_pcm_resp(2, b64_2);

    assert(muse_tts_start(reply, reply_len));
    size_t got3 = drain_until_done(buf, 1024, &st);
    assert(st == MUSE_TTS_DONE_ERROR);
    assert(got3 == chunk_samples);          /* chunk 0 audio was still delivered */
    assert(muse_tts_spoken_bytes() == c0_cur); /* exact byte offset for silent remainder */
    assert(s_req_count == 2);               /* chunk 2 was NOT requested */

    /* ---- Test 4: First-chunk error (chunk 0 HTTP 403) -> 0 audio, 0 spoken bytes ---- */
    reset_mock(3);
    s_resps[0].status = 403;
    strcpy(s_resps[0].body, "{\"error\":{\"code\":403,\"status\":\"PERMISSION_DENIED\"}}");
    s_resps[0].body_len = strlen(s_resps[0].body);
    s_resps[0].complete = true;
    set_sse_pcm_resp(1, b64_1);

    assert(muse_tts_start(reply, reply_len));
    size_t got4 = drain_until_done(buf, 1024, &st);
    assert(st == MUSE_TTS_DONE_ERROR);
    assert(got4 == 0);
    assert(muse_tts_spoken_bytes() == 0);
    assert(s_req_count == 1);               /* chunk 1 was NOT requested */

    /* ---- Test 5: Talk button barge-in / cancel while chunk 1 is streaming ---- */
    reset_mock(3);
    set_sse_pcm_resp(0, b64_0);
    s_resps[1].status = 200;
    s_resps[1].block_on_read = true;
    set_sse_pcm_resp(2, b64_2);

    assert(muse_tts_start(reply, reply_len));
    /* Wait until chunk 1 enters read loop, then cancel immediately. */
    pthread_mutex_lock(&s_mock_mu);
    while (!s_chunk1_entered) {
        pthread_cond_wait(&s_mock_cv, &s_mock_mu);
    }
    pthread_mutex_unlock(&s_mock_mu);

    muse_tts_cancel();
    assert(muse_tts_status() == MUSE_TTS_IDLE);
    assert(muse_tts_read_pcm(buf, 64, NULL) == 0);
    assert(muse_tts_spoken_bytes() == 0);

    /* Wait briefly for worker to unwind, then verify a fresh job works cleanly. */
    vTaskDelay(30);
    assert(s_req_count == 2); /* chunk 2 was never requested */

    reset_mock(1);
    set_sse_pcm_resp(0, b64_0);
    const char *short_reply = "了解しました。";
    assert(muse_tts_start(short_reply, strlen(short_reply)));
    size_t got5 = drain_until_done(buf, 1024, &st);
    assert(st == MUSE_TTS_DONE_OK);
    assert(got5 == chunk_samples);
    assert(muse_tts_spoken_bytes() == strlen(short_reply));

    /* ---- Test 6: Whitespace-only input rejected before waking worker ---- */
    reset_mock(1);
    const char *ws = "  \n\t\xe3\x80\x80 \r\n";
    assert(!muse_tts_start(ws, strlen(ws)));
    assert(s_req_count == 0);

    return 0;
}
"""


def make_wav(samples: list[int], rate: int = 24000, channels: int = 1, extra_chunk: bool = False) -> bytes:
    pcm = struct.pack(f"<{len(samples)}h", *samples)
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, channels, rate, rate * channels * 2, channels * 2, 16)
    extra = b""
    if extra_chunk:
        # Odd-sized JUNK chunk (5 bytes + 1 pad byte) to test word-alignment skipping
        extra = struct.pack("<4sI", b"JUNK", 5) + b"hello\x00"
    data = struct.pack("<4sI", b"data", len(pcm)) + pcm
    body = b"WAVE" + extra + fmt + data
    return struct.pack("<4sI", b"RIFF", len(body)) + body


class MuseTtsCoreTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        (d / "core_harness.c").write_text(CORE_HARNESS)
        cls.core_exe = d / "core_harness"
        cc = shlex.split(os.environ.get("CC", "cc"))
        san = sanitizer_flags("-fno-sanitize-recover=all")
        subprocess.run(
            cc + ["-std=c11", "-Wall", "-Wextra", "-Werror", *san,
                  "-I", str(MUSE), str(d / "core_harness.c"), str(MUSE / "muse_tts_core.c"),
                  "-o", str(cls.core_exe)],
            check=True,
        )

        # Build fake include stubs for muse_settings.c test
        inc = d / "inc"
        (inc / "freertos").mkdir(parents=True)
        for hdr in ("esp_err.h", "esp_log.h", "nvs.h", "nvs_flash.h", "sdkconfig.h",
                    "muse_link.h",
                    "freertos/FreeRTOS.h", "freertos/semphr.h"):
            (inc / hdr).write_text("/* host stub */\n")
        (d / "settings_harness.c").write_text(SETTINGS_HARNESS)
        cls.settings_exe = d / "settings_harness"
        subprocess.run(
            cc + ["-std=c11", "-Wall", "-Wextra", "-Werror", "-Wno-unused-function", *san,
                  "-I", str(inc), "-I", str(ROOT / "tests"), "-I", str(MUSE),
                  str(d / "settings_harness.c"), str(MUSE / "muse_tts_core.c"),
                  "-o", str(cls.settings_exe)],
            check=True,
        )

        # Build BLE gate helper for tts.key gating check
        cls.gate_exe = d / "gate_harness"
        (d / "gate_harness.c").write_text(r"""
#include <assert.h>
#include "muse_ble_gate.h"
int main(void) {
    assert(muse_ble_gate_is_provisioning("tts.key"));
    assert(!muse_ble_gate_is_provisioning("tts.voice"));
    assert(!muse_ble_gate_is_provisioning("tts.model"));
    assert(!muse_ble_gate_allows("tts.key", true, false, 5000000, 0));
    assert(muse_ble_gate_allows("tts.key", false, false, 5000000, 0));
    assert(muse_ble_gate_allows("tts.key", true, false, 5000000, 10000000));
    return 0;
}
""")
        subprocess.run(
            cc + ["-std=c11", "-Wall", "-Wextra", "-Werror", *san,
                  "-I", str(MUSE), str(d / "gate_harness.c"), str(MUSE / "muse_ble_gate.c"),
                  "-o", str(cls.gate_exe)],
            check=True,
        )

        # Build host harness compiling real muse_tts.c + muse_tts_core.c with mock HTTP/FreeRTOS
        winc = d / "winc"
        (winc / "freertos").mkdir(parents=True)
        (winc / "mbedtls").mkdir(parents=True)
        for hdr in (
            "esp_crt_bundle.h", "esp_err.h", "esp_heap_caps.h", "esp_http_client.h",
            "esp_log.h", "esp_timer.h", "network_proxy_tls.h", "sdkconfig.h",
            "freertos/FreeRTOS.h", "freertos/idf_additions.h",
            "freertos/semphr.h", "freertos/stream_buffer.h", "freertos/task.h",
            "mbedtls/platform_util.h",
        ):
            (winc / hdr).write_text("/* host stub */\n")
        (d / "worker_harness.c").write_text(WORKER_HARNESS)
        cls.worker_exe = d / "worker_harness"
        subprocess.run(
            cc + ["-std=c11", "-Wall", "-Wextra", "-Werror", "-pthread", *san,
                  "-I", str(winc), "-I", str(ROOT / "tests"), "-I", str(MUSE),
                  str(d / "worker_harness.c"), str(MUSE / "muse_tts_core.c"),
                  "-o", str(cls.worker_exe)],
            check=True,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def run_chunks(self, text: str | bytes) -> list[tuple[int, int, int, str]]:
        raw = text.encode("utf-8") if isinstance(text, str) else text
        proc = subprocess.run([str(self.core_exe), "chunks"], input=raw, capture_output=True, check=True)
        out: list[tuple[int, int, int, str]] = []
        for line in proc.stdout.decode("utf-8", errors="surrogateescape").splitlines():
            s_start, s_len, s_cur, body = line.split(":", 3)
            # Unescape \n, \r, \\ emitted by harness
            unesc = []
            i = 0
            while i < len(body):
                if body[i] == "\\" and i + 1 < len(body):
                    nxt = body[i + 1]
                    if nxt == "n":
                        unesc.append("\n")
                    elif nxt == "r":
                        unesc.append("\r")
                    else:
                        unesc.append(nxt)
                    i += 2
                else:
                    unesc.append(body[i])
                    i += 1
            out.append((int(s_start), int(s_len), int(s_cur), "".join(unesc)))
        return out

    def run_parse(self, payload: bytes, step: int = 0, abort_after: int = 0) -> tuple[bool, int, list[int], str]:
        args = [str(self.core_exe), "parse", str(step)]
        if abort_after:
            args.append(str(abort_after))
        proc = subprocess.run(args, input=payload, capture_output=True, check=True)
        lines = proc.stdout.decode().splitlines()
        hdr = dict(item.split("=", 1) for item in lines[0].split(" "))
        samples = [int(x) for x in lines[1].split(",") if x] if len(lines) > 1 and lines[1] else []
        return hdr["ok"] == "1", int(hdr["rate"]), samples, hdr["err"]

    def test_validators_and_url(self) -> None:
        subprocess.run([str(self.core_exe), "selftest"], check=True)

    def test_request_json_japanese_and_escaping(self) -> None:
        text = 'こんにちは、"世界"！\n改行と\\バックスラッシュ\tタブ\x01'
        proc = subprocess.run([str(self.core_exe), "request", text, "Kore"], capture_output=True, check=True)
        body = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(body["contents"][0]["parts"][0]["text"], text)
        self.assertEqual(body["generationConfig"]["responseModalities"], ["AUDIO"])
        self.assertEqual(body["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"], "Kore")

        # Without voice: omits speechConfig
        proc2 = subprocess.run([str(self.core_exe), "request", "テスト", ""], capture_output=True, check=True)
        body2 = json.loads(proc2.stdout.decode("utf-8"))
        self.assertEqual(body2["contents"][0]["parts"][0]["text"], "テスト")
        self.assertNotIn("speechConfig", body2["generationConfig"])

    def test_sse_raw_pcm_streaming_and_byte_by_byte(self) -> None:
        # 600 samples across two SSE chunks, including an odd-byte split between chunks
        samples = [((i * 137) % 65536) - 32768 for i in range(600)]
        raw = struct.pack(f"<{len(samples)}h", *samples)
        split = 333  # odd byte offset!
        c1 = base64.b64encode(raw[:split]).decode("ascii").replace("/", r"\/")
        c2 = base64.b64encode(raw[split:]).decode("ascii")
        sse = (
            'data: {"candidates":[{"content":{"parts":[{"inlineData":'
            '{"mimeType":"audio/L16;codec=pcm;rate=24000","data":"' + c1 + '"}}]}}]}\r\n\r\n'
            'data: {"candidates":[{"content":{"parts":[{"inlineData":'
            '{"mimeType":"audio/l16; rate=24000; channels=1","data":"' + c2 + '"}}]}}]}\r\n\r\n'
        ).encode("utf-8")

        for step in (0, 64, 1):
            ok, rate, got, err = self.run_parse(sse, step=step)
            self.assertTrue(ok, f"step={step}")
            self.assertEqual(rate, 24000)
            self.assertEqual(err, "")
            self.assertEqual(got, samples)

    def test_wav_container_and_extra_chunks(self) -> None:
        samples = [0, 1000, -1000, 32767, -32768, 42, -42, 12345]
        wav = make_wav(samples, rate=22050, channels=1, extra_chunk=True)
        b64 = base64.b64encode(wav).decode("ascii")
        payload = json.dumps({
            "candidates": [{
                "content": {
                    "parts": [{"inlineData": {"mimeType": "audio/wav", "data": b64}}]
                }
            }]
        }).encode("utf-8")

        for step in (0, 7, 1):
            ok, rate, got, _ = self.run_parse(payload, step=step)
            self.assertTrue(ok)
            self.assertEqual(rate, 22050)
            self.assertEqual(got, samples)

    def test_stereo_downmix(self) -> None:
        stereo = [1000, 3000, -2000, -4000, 32767, 32767]
        wav = make_wav(stereo, rate=24000, channels=2)
        b64 = base64.b64encode(wav).decode("ascii")
        payload = ('data: {"candidates":[{"content":{"parts":[{"inlineData":'
                   '{"mimeType":"audio/wav","data":"' + b64 + '"}}]}}]}\n\n').encode()
        ok, rate, got, _ = self.run_parse(payload, step=13)
        self.assertTrue(ok)
        self.assertEqual(rate, 24000)
        self.assertEqual(got, [2000, -3000, 32767])

    def test_abort_callback_stops_early(self) -> None:
        samples = list(range(1000))
        b64 = base64.b64encode(struct.pack(f"<{len(samples)}h", *samples)).decode("ascii")
        payload = ('data: {"candidates":[{"content":{"parts":[{"inlineData":'
                   '{"mimeType":"audio/L16;rate=24000","data":"' + b64 + '"}}]}}]}\n\n').encode()
        ok, _, got, _ = self.run_parse(payload, step=32, abort_after=300)
        self.assertFalse(ok)
        self.assertEqual(got, samples[:300])

    def test_error_status_extraction(self) -> None:
        payload = json.dumps({
            "error": {
                "code": 400,
                "message": "API key not valid. Please pass a valid API key.",
                "status": "INVALID_ARGUMENT",
            }
        }).encode("utf-8")
        ok, _, got, err = self.run_parse(payload, step=1)
        self.assertTrue(ok)
        self.assertEqual(got, [])
        self.assertEqual(err, "INVALID_ARGUMENT")

    def test_settings_persistence_and_owner_wipe(self) -> None:
        subprocess.run([str(self.settings_exe)], check=True)

    def test_redact_masks_tts_key_console_line(self) -> None:
        fake_key = "AI" + "za" + "0" * 35
        out = redact.redact_text(f">tts.key={fake_key}\n")
        self.assertNotIn(fake_key[:8], out)
        self.assertIn("<redacted:", out)

    def test_ble_gate_protects_tts_key(self) -> None:
        subprocess.run([str(self.gate_exe)], check=True)

    def test_chunk_japanese_first_fast_and_rest_grouped(self) -> None:
        text = (
            "はい、わかりました。"
            "明日の東京の天気は晴れで、最高気温は22度の予報です。"
            "午前中は少し風が冷たいかもしれません。"
            "午後は暖かくなり、外出にはちょうどいい天気になりそうです。"
        )
        chunks = [c[3] for c in self.run_chunks(text)]
        self.assertEqual(chunks, [
            "はい、わかりました。",
            "明日の東京の天気は晴れで、最高気温は22度の予報です。午前中は少し風が冷たいかもしれません。",
            "午後は暖かくなり、外出にはちょうどいい天気になりそうです。",
        ])

    def test_chunk_merges_short_first_and_short_tail(self) -> None:
        # Very short opener ("はい！", 3 chars < 8) merges with sentence 2
        text1 = "はい！明日の東京の天気は晴れです。最高気温は22度の予報なので過ごしやすいですよ。"
        chunks1 = [c[3] for c in self.run_chunks(text1)]
        self.assertEqual(chunks1, [
            "はい！明日の東京の天気は晴れです。",
            "最高気温は22度の予報なので過ごしやすいですよ。",
        ])

        # Short trailing sentence ("以上です。", 5 chars < 12) absorbed into preceding chunk
        text2 = "はい、わかりました。明日の天気は晴れで最高気温は22度、湿度も低く過ごしやすい一日になる予報です。以上です。"
        chunks2 = [c[3] for c in self.run_chunks(text2)]
        self.assertEqual(chunks2, [
            "はい、わかりました。",
            "明日の天気は晴れで最高気温は22度、湿度も低く過ごしやすい一日になる予報です。以上です。",
        ])

        # Very short reply stays single chunk
        text3 = "了解です。"
        self.assertEqual([c[3] for c in self.run_chunks(text3)], ["了解です。"])

    def test_chunk_newlines_and_numbered_list(self) -> None:
        text = (
            "手順は次の通りです。\n"
            "1. 電源ボタンを押して起動します。\n"
            "2. 設定画面からWi-Fiを接続してください。\n"
            "3. 最後にテスト発話を行って動作を確認します。"
        )
        chunks = [c[3] for c in self.run_chunks(text)]
        self.assertEqual(chunks[0], "手順は次の通りです。")
        # Verify "1." was NOT split away from its item text
        for ch in chunks:
            self.assertFalse(ch.endswith("1."))
            self.assertFalse(ch.endswith("2."))
            self.assertFalse(ch.endswith("3."))
        self.assertIn("1. 電源ボタンを押して起動します。", chunks[1])

    def test_chunk_quotes_decimals_and_consecutive_punct(self) -> None:
        # Sentence inside 「...」 followed by と言いました。 stays intact
        text1 = "彼は「こんにちは。」と言いました。そして次の話題について詳しく説明を始めました。"
        chunks1 = [c[3] for c in self.run_chunks(text1)]
        self.assertEqual(chunks1, [
            "彼は「こんにちは。」と言いました。",
            "そして次の話題について詳しく説明を始めました。",
        ])

        # Decimal numbers, versions, URLs, and consecutive punctuation (!?)
        text2 = "円周率は3.14で、価格は1,000円です！？バージョンv2.0の詳細はexample.comを確認してください。"
        chunks2 = [c[3] for c in self.run_chunks(text2)]
        self.assertEqual(chunks2, [
            "円周率は3.14で、価格は1,000円です！？",
            "バージョンv2.0の詳細はexample.comを確認してください。",
        ])

    def test_chunk_overlong_clause_and_hard_break_utf8(self) -> None:
        # Overlong first sentence without 。 splits on 、 before 80 chars
        long_clause = (
            "これは句点を含まない非常に長い日本語の返答テキストで、"
            "読点の位置で自然に区切られることを確認するためのテスト文字列になっていて、"
            "最初のチャンクが長くなりすぎないように分割されるはずです"
        )
        chunks = [c[3] for c in self.run_chunks(long_clause)]
        self.assertGreaterEqual(len(chunks), 2)
        self.assertTrue(chunks[0].endswith("、"))
        self.assertLessEqual(len(chunks[0]), 80)
        self.assertEqual("".join(chunks), long_clause)

        # 80 chars followed immediately by 。 keeps 。 attached (no orphan punctuation)
        exact80 = "あ" * 80 + "。" + "次の文もしっかり再生されることを確認します。"
        chunks80 = [c[3] for c in self.run_chunks(exact80)]
        self.assertEqual(chunks80[0], "あ" * 80 + "。")
        self.assertEqual(chunks80[1], "次の文もしっかり再生されることを確認します。")

        # Unpunctuated 150 Japanese chars hard-breaks cleanly on UTF-8 char boundaries
        unpunct = "漢" * 150
        chunks_hard = [c[3] for c in self.run_chunks(unpunct)]
        self.assertEqual(len(chunks_hard), 2)
        self.assertEqual(len(chunks_hard[0]), 80)
        self.assertEqual(len(chunks_hard[1]), 70)
        self.assertEqual("".join(chunks_hard), unpunct)

    def test_chunk_english_whitespace_and_invalid_utf8(self) -> None:
        en = (
            "Good morning! The weather in Tokyo is sunny today with a high of 22 degrees. "
            "You will not need an umbrella this afternoon."
        )
        chunks = [c[3] for c in self.run_chunks(en)]
        self.assertEqual(chunks, [
            "Good morning!",
            "The weather in Tokyo is sunny today with a high of 22 degrees.",
            "You will not need an umbrella this afternoon.",
        ])

        # Whitespace-only returns no chunks
        self.assertEqual(self.run_chunks("   \n\t\r\n\u3000  "), [])
        self.assertEqual(self.run_chunks(""), [])

        # Invalid UTF-8 bytes do not crash or loop under ASan/UBSan
        bad = b"\xff\xfe" + "テスト文です。".encode("utf-8") + b"\x80\x81"
        res = self.run_chunks(bad)
        self.assertEqual(len(res), 1)

    def test_worker_chunked_streaming_retry_errors_and_cancel(self) -> None:
        # 64 samples per chunk (3 distinct chunks)
        n = 64
        b64_0 = base64.b64encode(struct.pack(f"<{n}h", *[100 + i for i in range(n)])).decode("ascii")
        b64_1 = base64.b64encode(struct.pack(f"<{n}h", *[200 + i for i in range(n)])).decode("ascii")
        b64_2 = base64.b64encode(struct.pack(f"<{n}h", *[300 + i for i in range(n)])).decode("ascii")
        subprocess.run([str(self.worker_exe), b64_0, b64_1, b64_2, str(n)], check=True)


if __name__ == "__main__":
    unittest.main()
