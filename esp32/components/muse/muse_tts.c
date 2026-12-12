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

#include "muse_tts.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

#include "esp_crt_bundle.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/semphr.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include "mbedtls/platform_util.h"
#include "network_proxy_tls.h"
#include "sdkconfig.h"

#include "muse_settings.h"
#include "muse_tts_core.h"

static const char *TAG = "muse_tts";

#define TTS_TEXT_MAX 1024                 /* matches CAPTION_TEXT in muse_chat_session.cpp */
#define TTS_REQ_MAX (TTS_TEXT_MAX * 4 + 512)
#define TTS_RX_BUF 1024
#if defined(CONFIG_MUSE_HATCH_COMPACT_BUFFERS) && CONFIG_MUSE_HATCH_COMPACT_BUFFERS
#define TTS_PCM_BUF_BYTES (64 * 1024)     /* ~1.36 s of 24 kHz mono PCM16 in PSRAM */
#else
#define TTS_PCM_BUF_BYTES (256 * 1024)    /* ~5.46 s of 24 kHz mono PCM16 in PSRAM */
#endif
#define TTS_PCM_BUF_FALLBACK_BYTES (16 * 1024)
#define TTS_TASK_STACK (12 * 1024)
#define TTS_CONNECT_TIMEOUT_MS 15000
#define TTS_READ_SLICE_MS 250
#define TTS_STALL_TIMEOUT_US (25LL * 1000000LL)
#define TTS_TOTAL_TIMEOUT_US (120LL * 1000000LL)

static TaskHandle_t s_task;
static SemaphoreHandle_t s_job_lock;
static StreamBufferHandle_t s_pcm_sb;
static char *s_pending_text;
static char *s_worker_text;
static uint32_t s_pending_gen;

static atomic_uint_fast32_t s_job_gen;      /* incremented on start and cancel */
static atomic_uint_fast32_t s_active_gen;   /* current job awaited by consumer (0 = idle) */
static atomic_uint_fast32_t s_stream_gen;   /* job currently owning s_pcm_sb */
static atomic_uint_fast32_t s_done_gen;     /* job whose worker run finished */
static atomic_bool s_done_ok;
static atomic_int s_rate_hz = MUSE_TTS_DEFAULT_RATE;
static atomic_size_t s_spoken_bytes;

static void *psram_alloc(size_t n)
{
    return heap_caps_malloc_prefer(n, 2, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT, MALLOC_CAP_DEFAULT);
}

static bool job_cancelled(uint32_t gen)
{
    return atomic_load(&s_job_gen) != gen;
}

typedef struct {
    uint32_t gen;
    bool first_pcm;
    int64_t started_us;
} pcm_ctx_t;

static bool on_pcm(const int16_t *pcm, size_t samples, int sample_rate_hz, void *ctx)
{
    pcm_ctx_t *c = (pcm_ctx_t *)ctx;
    if (job_cancelled(c->gen)) {
        return false;
    }
    atomic_store(&s_rate_hz, sample_rate_hz);
    if (!c->first_pcm) {
        c->first_pcm = true;
        ESP_LOGI(TAG, "first PCM after %lld ms (%d Hz)",
                 (long long)((esp_timer_get_time() - c->started_us) / 1000), sample_rate_hz);
    }
    while (samples > 0) {
        if (job_cancelled(c->gen)) {
            return false;
        }
        size_t avail = xStreamBufferSpacesAvailable(s_pcm_sb) / sizeof(int16_t);
        if (!avail) {
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        size_t take = samples < avail ? samples : avail;
        size_t sent = xStreamBufferSend(s_pcm_sb, pcm, take * sizeof(int16_t), 0) / sizeof(int16_t);
        pcm += sent;
        samples -= sent;
        if (!sent) {
            vTaskDelay(pdMS_TO_TICKS(10));
        }
    }
    return true;
}

static void close_http_conn(esp_http_client_handle_t client, bool *conn_open)
{
    esp_http_client_close(client);
    esp_http_client_clear_response_buffer(client);
    *conn_open = false;
}

static bool run_gemini_tts_chunk(esp_http_client_handle_t client, uint32_t gen,
                                 const char *body, size_t body_len,
                                 uint8_t *rx_buf, muse_tts_parser_t *parser,
                                 pcm_ctx_t *pctx, int64_t job_started_us,
                                 bool *conn_open)
{
    int status = 0;
    for (int attempt = 0; attempt < 2; attempt++) {
        if (job_cancelled(gen)) {
            return false;
        }
        bool reused = *conn_open;
        if (reused) {
            esp_http_client_clear_response_buffer(client);
        }
        esp_http_client_set_timeout_ms(client, TTS_CONNECT_TIMEOUT_MS);
        esp_err_t err = esp_http_client_open(client, (int)body_len);
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "Gemini TTS connect failed: %s%s", esp_err_to_name(err),
                     reused ? " (retrying fresh)" : "");
            close_http_conn(client, conn_open);
            if (reused) {
                continue;
            }
            return false;
        }
        *conn_open = true;

        size_t sent = 0;
        bool write_ok = true;
        while (sent < body_len) {
            if (job_cancelled(gen)) {
                close_http_conn(client, conn_open);
                return false;
            }
            int w = esp_http_client_write(client, body + sent, (int)(body_len - sent));
            if (w <= 0) {
                ESP_LOGW(TAG, "Gemini TTS write failed (%d)%s", w,
                         reused ? " (retrying fresh)" : "");
                write_ok = false;
                break;
            }
            sent += (size_t)w;
        }
        if (!write_ok) {
            close_http_conn(client, conn_open);
            if (reused) {
                continue;
            }
            return false;
        }

        if (job_cancelled(gen)) {
            close_http_conn(client, conn_open);
            return false;
        }

        int64_t hdr = esp_http_client_fetch_headers(client);
        if (hdr < 0) {
            ESP_LOGW(TAG, "Gemini TTS response headers failed%s",
                     reused ? " (retrying fresh)" : "");
            close_http_conn(client, conn_open);
            if (reused) {
                continue;
            }
            return false;
        }
        status = esp_http_client_get_status_code(client);
        if (status <= 0 && reused) {
            ESP_LOGW(TAG, "Gemini TTS closed reused conn before headers (retrying fresh)");
            close_http_conn(client, conn_open);
            continue;
        }
        break;
    }

    muse_tts_parser_init(parser, status == 200 ? on_pcm : NULL, pctx);

    if (status != 200) {
        esp_http_client_set_timeout_ms(client, 2000);
        int n = esp_http_client_read(client, (char *)rx_buf, TTS_RX_BUF);
        if (n > 0) {
            muse_tts_parser_feed(parser, rx_buf, (size_t)n);
        }
        ESP_LOGW(TAG, "Gemini TTS HTTP %d (%s)", status,
                 parser->err_status[0] ? parser->err_status : "error");
        close_http_conn(client, conn_open);
        return false;
    }

    esp_http_client_set_timeout_ms(client, TTS_READ_SLICE_MS);
    int64_t last_rx_us = esp_timer_get_time();
    bool eof = false;
    while (!job_cancelled(gen)) {
        int64_t now = esp_timer_get_time();
        if (now - job_started_us > TTS_TOTAL_TIMEOUT_US) {
            ESP_LOGW(TAG, "Gemini TTS total timeout");
            break;
        }
        if (now - last_rx_us > TTS_STALL_TIMEOUT_US) {
            ESP_LOGW(TAG, "Gemini TTS stream stalled");
            break;
        }
        int n = esp_http_client_read(client, (char *)rx_buf, TTS_RX_BUF);
        if (n > 0) {
            if (!muse_tts_parser_feed(parser, rx_buf, (size_t)n)) {
                break;
            }
            /* Update after feeding so playback backpressure in on_pcm() never
             * counts toward the network stall timeout. */
            last_rx_us = esp_timer_get_time();
        } else if (n == 0) {
            if (esp_http_client_is_complete_data_received(client)) {
                eof = true;
            } else {
                ESP_LOGW(TAG, "Gemini TTS stream ended early");
            }
            break;
        } else if (n != -ESP_ERR_HTTP_EAGAIN) {
            ESP_LOGW(TAG, "Gemini TTS read failed (%d)", n);
            break;
        }
    }

    if (!eof || job_cancelled(gen)) {
        close_http_conn(client, conn_open);
        return false;
    }
    if (!muse_tts_parser_finish(parser)) {
        close_http_conn(client, conn_open);
        return false;
    }
    if (parser->total_samples == 0) {
        ESP_LOGW(TAG, "Gemini TTS chunk returned no audio");
        return false;
    }
    return true;
}

static bool run_gemini_tts(uint32_t gen, const char *text)
{
    char api_key[MUSE_GEMINI_KEY_MAX + 1];
    char voice[MUSE_TTS_VOICE_MAX + 1];
    char model[MUSE_TTS_MODEL_MAX + 1];
    char url[192];

    muse_settings_gemini_key(api_key);
    muse_settings_tts_voice(voice);
    muse_settings_tts_model(model);

    if (!api_key[0] || !muse_tts_build_url(model, url, sizeof(url))) {
        mbedtls_platform_zeroize(api_key, sizeof(api_key));
        return false;
    }

    char *body = (char *)psram_alloc(TTS_REQ_MAX);
    uint8_t *rx_buf = (uint8_t *)psram_alloc(TTS_RX_BUF);
    muse_tts_parser_t *parser = (muse_tts_parser_t *)psram_alloc(sizeof(*parser));
    if (!body || !rx_buf || !parser) {
        ESP_LOGW(TAG, "Gemini TTS out of memory");
        mbedtls_platform_zeroize(api_key, sizeof(api_key));
        free(body);
        free(rx_buf);
        free(parser);
        return false;
    }

    esp_http_client_config_t cfg = {
        .url = url,
        .method = HTTP_METHOD_POST,
        .timeout_ms = TTS_CONNECT_TIMEOUT_MS,
        .buffer_size = 2048,
        .buffer_size_tx = 2048,
        .crt_bundle_attach = esp_crt_bundle_attach,
        .disable_auto_redirect = true,
        .keep_alive_enable = true,
    };

    network_proxy_config_t proxy;
    network_proxy_get_active(&proxy);
    bool use_proxy = proxy.type != NETWORK_PROXY_OFF;
    network_proxy_wipe(&proxy, sizeof(proxy));
    esp_transport_handle_t transport = use_proxy ? network_proxy_http_transport(true) : NULL;
    if (use_proxy && !transport) {
        ESP_LOGW(TAG, "Gemini TTS proxy transport unavailable");
        mbedtls_platform_zeroize(api_key, sizeof(api_key));
        free(body);
        free(rx_buf);
        free(parser);
        return false;
    }
#if CONFIG_ESP_HTTP_CLIENT_ENABLE_CUSTOM_TRANSPORT
    cfg.transport = transport;
#else
    if (transport) {
        esp_transport_destroy(transport);
        ESP_LOGE(TAG, "proxy requires CONFIG_ESP_HTTP_CLIENT_ENABLE_CUSTOM_TRANSPORT=y");
        mbedtls_platform_zeroize(api_key, sizeof(api_key));
        free(body);
        free(rx_buf);
        free(parser);
        return false;
    }
#endif

    bool ok = false;
    int64_t job_started_us = esp_timer_get_time();
    esp_http_client_handle_t client = esp_http_client_init(&cfg);
    if (!client) {
        ESP_LOGW(TAG, "Gemini TTS client init failed");
        goto cleanup;
    }
    if (esp_http_client_set_header(client, "Content-Type", "application/json") != ESP_OK ||
        esp_http_client_set_header(client, "x-goog-api-key", api_key) != ESP_OK) {
        ESP_LOGW(TAG, "Gemini TTS header setup failed");
        goto cleanup;
    }
    /* Key is copied into the client's header store; wipe our stack copy now. */
    mbedtls_platform_zeroize(api_key, sizeof(api_key));

    size_t text_len = strlen(text);
    size_t cursor = 0;
    int chunk_idx = 0;
    size_t total_samples = 0;
    bool conn_open = false;
    bool all_ok = true;
    pcm_ctx_t pctx = { .gen = gen, .first_pcm = false, .started_us = job_started_us };
    muse_tts_chunk_t chunk;

    while (muse_tts_next_chunk(text, text_len, &cursor, chunk_idx == 0, &chunk)) {
        if (job_cancelled(gen)) {
            all_ok = false;
            break;
        }
        if (esp_timer_get_time() - job_started_us > TTS_TOTAL_TIMEOUT_US) {
            ESP_LOGW(TAG, "Gemini TTS total timeout before chunk %d", chunk_idx);
            all_ok = false;
            break;
        }
        size_t body_len = muse_tts_build_request_n(text + chunk.start, chunk.len, voice, body, TTS_REQ_MAX);
        if (!body_len) {
            ESP_LOGW(TAG, "Gemini TTS chunk %d request build failed", chunk_idx);
            all_ok = false;
            break;
        }
        ESP_LOGI(TAG, "Gemini TTS chunk %d (%s, voice %s, %u bytes)", chunk_idx, model,
                 voice[0] ? voice : "default", (unsigned)chunk.len);
        if (!run_gemini_tts_chunk(client, gen, body, body_len, rx_buf, parser, &pctx,
                                  job_started_us, &conn_open)) {
            if (!job_cancelled(gen)) {
                ESP_LOGW(TAG, "Gemini TTS stopped at chunk %d (%u/%u bytes spoken)", chunk_idx,
                         (unsigned)atomic_load(&s_spoken_bytes), (unsigned)text_len);
            }
            all_ok = false;
            break;
        }
        total_samples += parser->total_samples;
        atomic_store(&s_spoken_bytes, cursor);
        chunk_idx++;
    }

    if (all_ok && chunk_idx > 0 && total_samples > 0 && !job_cancelled(gen)) {
        ok = true;
        ESP_LOGI(TAG, "Gemini TTS done: %d chunk(s), %u samples @ %d Hz (%.2fs) in %lld ms",
                 chunk_idx, (unsigned)total_samples, parser->sample_rate,
                 parser->sample_rate ? (double)total_samples / parser->sample_rate : 0.0,
                 (long long)((esp_timer_get_time() - job_started_us) / 1000));
    }

cleanup:
    if (client) {
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
    }
    if (transport) {
        esp_transport_destroy(transport);
    }
    mbedtls_platform_zeroize(api_key, sizeof(api_key));
    free(body);
    free(rx_buf);
    free(parser);
    return ok;
}

static size_t utf8_whole_chars(const char *s, size_t n)
{
    size_t lead = n;
    while (lead && n - lead < 3 && ((unsigned char)s[lead - 1] & 0xc0) == 0x80) {
        lead--;
    }
    if (!lead) {
        return n;
    }
    unsigned char c = (unsigned char)s[lead - 1];
    size_t need = c >= 0xf0 ? 4 : c >= 0xe0 ? 3 : c >= 0xc0 ? 2 : 1;
    return c >= 0xc0 && n - (lead - 1) < need ? lead - 1 : n;
}

static void tts_worker_task(void *arg)
{
    (void)arg;
    for (;;) {
        uint32_t gen = 0;
        xSemaphoreTake(s_job_lock, portMAX_DELAY);
        if (s_pending_gen) {
            gen = s_pending_gen;
            s_pending_gen = 0;
            strlcpy(s_worker_text, s_pending_text, TTS_TEXT_MAX);
        }
        xSemaphoreGive(s_job_lock);

        if (!gen) {
            ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
            continue;
        }
        if (job_cancelled(gen)) {
            continue;
        }

        /* Consumer only reads s_pcm_sb when s_stream_gen == s_active_gen, so
         * resetting here before publishing s_stream_gen has no concurrent reader. */
        xStreamBufferReset(s_pcm_sb);
        atomic_store(&s_rate_hz, MUSE_TTS_DEFAULT_RATE);
        atomic_store(&s_spoken_bytes, 0);
        atomic_store(&s_stream_gen, gen);

        bool ok = run_gemini_tts(gen, s_worker_text);
        if (!job_cancelled(gen)) {
            atomic_store(&s_done_ok, ok);
            atomic_store(&s_done_gen, gen);
        }
    }
}

bool muse_tts_init(void)
{
    if (s_task) {
        return true;
    }
    if (!s_job_lock) {
        s_job_lock = xSemaphoreCreateMutex();
    }
    if (!s_pcm_sb) {
        /* One extra byte so TTS_PCM_BUF_BYTES (even) is usable without splitting a 16-bit sample. */
        s_pcm_sb = xStreamBufferCreateWithCaps(TTS_PCM_BUF_BYTES + 1, 1, MALLOC_CAP_SPIRAM);
        if (!s_pcm_sb) {
            s_pcm_sb = xStreamBufferCreate(TTS_PCM_BUF_FALLBACK_BYTES + 1, 1);
        }
    }
    if (!s_pending_text) {
        s_pending_text = (char *)psram_alloc(TTS_TEXT_MAX);
    }
    if (!s_worker_text) {
        s_worker_text = (char *)psram_alloc(TTS_TEXT_MAX);
    }
    if (!s_job_lock || !s_pcm_sb || !s_pending_text || !s_worker_text) {
        ESP_LOGE(TAG, "TTS buffer init failed");
        return false;
    }
    if (xTaskCreatePinnedToCoreWithCaps(tts_worker_task, "muse_tts", TTS_TASK_STACK, NULL, 4, &s_task, 0,
                                        MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT) != pdPASS) {
        ESP_LOGE(TAG, "TTS task create failed");
        s_task = NULL;
        return false;
    }
    return true;
}

bool muse_tts_start(const char *text, size_t len)
{
    if (!text || !len || !muse_tts_init()) {
        return false;
    }
    size_t copy = len < TTS_TEXT_MAX - 1 ? len : utf8_whole_chars(text, TTS_TEXT_MAX - 1);
    if (!copy) {
        return false;
    }
    size_t probe_cur = 0;
    muse_tts_chunk_t probe;
    if (!muse_tts_next_chunk(text, copy, &probe_cur, true, &probe)) {
        return false;
    }
    uint32_t gen = (uint32_t)atomic_fetch_add(&s_job_gen, 1) + 1;
    if (!gen) {
        gen = (uint32_t)atomic_fetch_add(&s_job_gen, 1) + 1;
    }
    atomic_store(&s_active_gen, gen);

    xSemaphoreTake(s_job_lock, portMAX_DELAY);
    memcpy(s_pending_text, text, copy);
    s_pending_text[copy] = '\0';
    s_pending_gen = gen;
    xSemaphoreGive(s_job_lock);

    xTaskNotifyGive(s_task);
    return true;
}

size_t muse_tts_read_pcm(int16_t *out, size_t max_samples, int *rate_hz)
{
    uint32_t gen = (uint32_t)atomic_load(&s_active_gen);
    if (!gen || !out || !max_samples || !s_pcm_sb) {
        return 0;
    }
    if ((uint32_t)atomic_load(&s_stream_gen) != gen) {
        return 0;
    }
    size_t got = xStreamBufferReceive(s_pcm_sb, out, max_samples * sizeof(int16_t), 0) / sizeof(int16_t);
    if (rate_hz) {
        *rate_hz = atomic_load(&s_rate_hz);
    }
    return got;
}

muse_tts_status_t muse_tts_status(void)
{
    uint32_t gen = (uint32_t)atomic_load(&s_active_gen);
    if (!gen) {
        return MUSE_TTS_IDLE;
    }
    if ((uint32_t)atomic_load(&s_done_gen) == gen) {
        return atomic_load(&s_done_ok) ? MUSE_TTS_DONE_OK : MUSE_TTS_DONE_ERROR;
    }
    return MUSE_TTS_RUNNING;
}

size_t muse_tts_spoken_bytes(void)
{
    uint32_t gen = (uint32_t)atomic_load(&s_active_gen);
    if (!gen || (uint32_t)atomic_load(&s_stream_gen) != gen) {
        return 0;
    }
    return atomic_load(&s_spoken_bytes);
}

void muse_tts_cancel(void)
{
    uint32_t gen = (uint32_t)atomic_fetch_add(&s_job_gen, 1) + 1;
    if (!gen) {
        (void)atomic_fetch_add(&s_job_gen, 1);
    }
    atomic_store(&s_active_gen, 0);
}
