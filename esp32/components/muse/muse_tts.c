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
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_crt_bundle.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "esp_tls.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/semphr.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include "mbedtls/platform_util.h"
#include "network_proxy_tls.h"
#include "sdkconfig.h"

#include "muse_settings.h"
#include "muse_tts_core.h"

static const char *TAG = "muse_tts";

#define TTS_TEXT_MAX 1024                 /* matches CAPTION_TEXT in muse_chat_session.cpp */
#define TTS_REQ_MAX (TTS_TEXT_MAX * 4 + 512)
#define TTS_RX_BUF 1024
#define TTS_SSE_RX_SLICE 512              /* <= TTS_RX_BUF: low-latency SSE read slice (~8 ms @ 24 kHz) */
#if defined(CONFIG_MUSE_HATCH_COMPACT_BUFFERS) && CONFIG_MUSE_HATCH_COMPACT_BUFFERS
#define TTS_PCM_BUF_BYTES (64 * 1024)     /* ~1.36 s of 24 kHz / ~2.0 s of 16 kHz mono PCM16 */
#else
#define TTS_PCM_BUF_BYTES (256 * 1024)    /* ~5.46 s of 24 kHz / ~8.19 s of 16 kHz mono PCM16 */
#endif
#define TTS_PCM_BUF_FALLBACK_BYTES (16 * 1024)
#define TTS_TASK_STACK (16 * 1024)
#define TTS_CONNECT_TIMEOUT_MS 15000
#define TTS_READ_SLICE_MS 50
#define TTS_STALL_TIMEOUT_US (25LL * 1000000LL)
#define TTS_TOTAL_TIMEOUT_US (120LL * 1000000LL)
#define CARTESIA_WS_HDR_MAX 4096
#define CARTESIA_WS_UPGRADE_REQ_MAX 512
#define ELEVENLABS_WS_UPGRADE_REQ_MAX 768
#define CARTESIA_WS_IO_TIMEOUT_US (15LL * 1000000LL)
#define CARTESIA_WS_PING_INTERVAL_US (30LL * 1000000LL)
#define CARTESIA_WS_IDLE_CLOSE_US (300LL * 1000000LL)
#define CARTESIA_WS_IDLE_POLL_MS 500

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
        int n = esp_http_client_read(client, (char *)rx_buf, TTS_SSE_RX_SLICE);
        if (n > 0) {
            if (!muse_tts_parser_feed(parser, rx_buf, (size_t)n)) {
                break;
            }
            if (parser->has_error && parser->depth == 0) {
                ESP_LOGW(TAG, "Gemini TTS SSE error (%s)",
                         parser->err_status[0] ? parser->err_status : "error");
                close_http_conn(client, conn_open);
                return false;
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
    if (parser->has_error) {
        ESP_LOGW(TAG, "Gemini TTS SSE error (%s)",
                 parser->err_status[0] ? parser->err_status : "error");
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
        esp_http_client_set_header(client, "Accept", "text/event-stream") != ESP_OK ||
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

/* ---- Cartesia Sonic persistent WebSocket client (worker task only) ---- */

typedef struct {
    esp_tls_t *tls;
    uint32_t key_gen;
    bool use_proxy;
    int64_t last_use_us;
    int64_t last_ping_us;
} cartesia_ws_t;

static cartesia_ws_t s_cartesia_ws;

static void cartesia_ws_close(void)
{
    if (s_cartesia_ws.tls) {
        esp_tls_conn_destroy(s_cartesia_ws.tls);
        s_cartesia_ws.tls = NULL;
    }
    s_cartesia_ws.key_gen = 0;
    s_cartesia_ws.use_proxy = false;
    s_cartesia_ws.last_use_us = 0;
    s_cartesia_ws.last_ping_us = 0;
}

static bool ws_write_all(esp_tls_t *tls, const void *buf, size_t len, uint32_t gen, int64_t deadline_us)
{
    const uint8_t *p = (const uint8_t *)buf;
    while (len > 0) {
        if (gen && job_cancelled(gen)) {
            return false;
        }
        if (esp_timer_get_time() >= deadline_us) {
            return false;
        }
        ssize_t n = esp_tls_conn_write(tls, p, len);
        if (n > 0) {
            p += n;
            len -= (size_t)n;
        } else if (n == ESP_TLS_ERR_SSL_WANT_READ || n == ESP_TLS_ERR_SSL_WANT_WRITE) {
            vTaskDelay(pdMS_TO_TICKS(5));
        } else {
            return false;
        }
    }
    return true;
}

static bool ws_read_exact(esp_tls_t *tls, uint8_t *buf, size_t len, uint32_t gen, int64_t deadline_us)
{
    while (len > 0) {
        if (gen && job_cancelled(gen)) {
            return false;
        }
        if (esp_timer_get_time() >= deadline_us) {
            return false;
        }
        ssize_t n = esp_tls_conn_read(tls, buf, len);
        if (n > 0) {
            buf += n;
            len -= (size_t)n;
        } else if (n == ESP_TLS_ERR_SSL_WANT_READ || n == ESP_TLS_ERR_SSL_WANT_WRITE) {
            vTaskDelay(pdMS_TO_TICKS(5));
        } else {
            return false;
        }
    }
    return true;
}

static bool ws_send_frame(esp_tls_t *tls, uint8_t opcode, const uint8_t *payload, size_t len,
                          uint32_t gen, int64_t deadline_us)
{
    uint8_t hdr[14];
    size_t hl = 0;
    hdr[0] = (uint8_t)(0x80u | (opcode & 0x0fu));
    if (len < 126) {
        hdr[1] = (uint8_t)(0x80u | len);
        hl = 2;
    } else if (len <= 65535) {
        hdr[1] = 0x80u | 126u;
        hdr[2] = (uint8_t)(len >> 8);
        hdr[3] = (uint8_t)(len & 0xffu);
        hl = 4;
    } else {
        hdr[1] = 0x80u | 127u;
        for (int i = 0; i < 8; i++) {
            hdr[2 + i] = (uint8_t)((uint64_t)len >> (56 - 8 * i));
        }
        hl = 10;
    }
    uint32_t mask_key = esp_random();
    memcpy(hdr + hl, &mask_key, 4);
    hl += 4;
    if (!ws_write_all(tls, hdr, hl, gen, deadline_us)) {
        return false;
    }
    const uint8_t *mk = (const uint8_t *)&mask_key;
    uint8_t chunk[512];
    for (size_t off = 0; off < len;) {
        size_t take = len - off < sizeof(chunk) ? len - off : sizeof(chunk);
        for (size_t i = 0; i < take; i++) {
            chunk[i] = payload[off + i] ^ mk[(off + i) & 3u];
        }
        if (!ws_write_all(tls, chunk, take, gen, deadline_us)) {
            return false;
        }
        off += take;
    }
    return true;
}

static void format_uuid(char out[37])
{
    uint32_t r0 = esp_random();
    uint32_t r1 = esp_random();
    uint32_t r2 = esp_random();
    uint32_t r3 = esp_random();
    uint16_t a = (uint16_t)(r1 >> 16);
    uint16_t b = (uint16_t)((r1 & 0x0fffu) | 0x4000u);   /* version 4 */
    uint16_t c = (uint16_t)(((r2 >> 16) & 0x3fffu) | 0x8000u);   /* RFC 4122 variant */
    uint16_t d = (uint16_t)(r2 & 0xffffu);
    snprintf(out, 37, "%08lx-%04x-%04x-%04x-%04x%08lx",
             (unsigned long)r0, (unsigned)a, (unsigned)b, (unsigned)c, (unsigned)d, (unsigned long)r3);
}

static bool cartesia_ws_connect(uint32_t gen, const char *api_key, uint32_t key_gen, bool use_proxy)
{
    cartesia_ws_close();
    if (job_cancelled(gen)) {
        return false;
    }
    esp_tls_t *tls = esp_tls_init();
    if (!tls) {
        ESP_LOGW(TAG, "Cartesia WS tls init failed");
        return false;
    }
    esp_tls_cfg_t cfg = {
        .crt_bundle_attach = esp_crt_bundle_attach,
        .timeout_ms = TTS_CONNECT_TIMEOUT_MS,
    };
    int64_t t0 = esp_timer_get_time();
    if (network_proxy_tls_connect(MUSE_CARTESIA_HOST, sizeof(MUSE_CARTESIA_HOST) - 1,
                                  MUSE_CARTESIA_PORT, &cfg, tls) != 1) {
        ESP_LOGW(TAG, "Cartesia WS TLS connect failed");
        esp_tls_conn_destroy(tls);
        return false;
    }
    if (job_cancelled(gen)) {
        esp_tls_conn_destroy(tls);
        return false;
    }
    int fd = -1;
    if (esp_tls_get_conn_sockfd(tls, &fd) != ESP_OK || fd < 0) {
        ESP_LOGW(TAG, "Cartesia WS sockfd unavailable");
        esp_tls_conn_destroy(tls);
        return false;
    }
    lwip_fcntl(fd, F_SETFL, lwip_fcntl(fd, F_GETFL, 0) | O_NONBLOCK);

    char *req = (char *)psram_alloc(CARTESIA_WS_UPGRADE_REQ_MAX);
    char *hdr = (char *)psram_alloc(CARTESIA_WS_HDR_MAX);
    if (!req || !hdr) {
        ESP_LOGW(TAG, "Cartesia WS out of memory");
        free(req);
        free(hdr);
        esp_tls_conn_destroy(tls);
        return false;
    }

    uint8_t nonce[16];
    for (int i = 0; i < 4; i++) {
        uint32_t r = esp_random();
        memcpy(nonce + i * 4, &r, 4);
    }
    char ws_key[25];
    muse_tts_b64_encode_16(nonce, ws_key);
    size_t req_len = muse_tts_cartesia_build_ws_upgrade(api_key, ws_key, req, CARTESIA_WS_UPGRADE_REQ_MAX);
    int64_t deadline = esp_timer_get_time() + CARTESIA_WS_IO_TIMEOUT_US;
    bool sent = req_len > 0 && ws_write_all(tls, req, req_len, gen, deadline);
    mbedtls_platform_zeroize(req, CARTESIA_WS_UPGRADE_REQ_MAX);
    free(req);
    if (!sent) {
        ESP_LOGW(TAG, "Cartesia WS upgrade write failed");
        free(hdr);
        esp_tls_conn_destroy(tls);
        return false;
    }

    /* Read upgrade headers 1 byte at a time so we never over-read past \r\n\r\n
     * into the first WebSocket frame. */
    size_t have = 0;
    bool hdr_done = false;
    while (have < CARTESIA_WS_HDR_MAX) {
        if (job_cancelled(gen) || esp_timer_get_time() >= deadline) {
            break;
        }
        uint8_t ch = 0;
        ssize_t n = esp_tls_conn_read(tls, &ch, 1);
        if (n == 1) {
            hdr[have++] = (char)ch;
            if (have >= 4 && memcmp(hdr + have - 4, "\r\n\r\n", 4) == 0) {
                hdr_done = true;
                break;
            }
        } else if (n == ESP_TLS_ERR_SSL_WANT_READ || n == ESP_TLS_ERR_SSL_WANT_WRITE) {
            vTaskDelay(pdMS_TO_TICKS(5));
        } else {
            break;
        }
    }
    int status = hdr_done ? muse_tts_ws_parse_status(hdr, have) : 0;
    free(hdr);
    if (status != 101) {
        if (!job_cancelled(gen)) {
            ESP_LOGW(TAG, "Cartesia WS upgrade rejected (HTTP %d)", status);
        }
        esp_tls_conn_destroy(tls);
        return false;
    }
    int64_t now = esp_timer_get_time();
    s_cartesia_ws.tls = tls;
    s_cartesia_ws.key_gen = key_gen;
    s_cartesia_ws.use_proxy = use_proxy;
    s_cartesia_ws.last_use_us = now;
    s_cartesia_ws.last_ping_us = now;
    ESP_LOGI(TAG, "Cartesia WS connected in %lld ms", (long long)((now - t0) / 1000));
    return true;
}

typedef enum {
    WS_RES_MSG = 0,
    WS_RES_EMPTY,       /* non-blocking poll saw no pending frame */
    WS_RES_CANCELLED,   /* cancelled cleanly at a frame boundary */
    WS_RES_ABORTED,     /* cancelled or parser aborted mid-frame (stream desynced) */
    WS_RES_CLOSED,      /* peer closed cleanly */
    WS_RES_ERROR,       /* protocol/TLS/timeout error */
} ws_read_res_t;

typedef struct {
    void (*begin_msg)(void *ctx);
    bool (*feed)(void *ctx, const uint8_t *data, size_t len);
    bool (*end_msg)(void *ctx);
    void *ctx;
} ws_msg_sink_t;

static void cartesia_sink_begin(void *ctx) { muse_tts_cartesia_parser_begin_msg((muse_tts_cartesia_parser_t *)ctx); }
static bool cartesia_sink_feed(void *ctx, const uint8_t *d, size_t n) {
    return muse_tts_cartesia_parser_feed((muse_tts_cartesia_parser_t *)ctx, d, n);
}
static bool cartesia_sink_end(void *ctx) { return muse_tts_cartesia_parser_end_msg((muse_tts_cartesia_parser_t *)ctx); }

static void elevenlabs_sink_begin(void *ctx) { muse_tts_elevenlabs_parser_begin_msg((muse_tts_elevenlabs_parser_t *)ctx); }
static bool elevenlabs_sink_feed(void *ctx, const uint8_t *d, size_t n) {
    return muse_tts_elevenlabs_parser_feed((muse_tts_elevenlabs_parser_t *)ctx, d, n);
}
static bool elevenlabs_sink_end(void *ctx) { return muse_tts_elevenlabs_parser_end_msg((muse_tts_elevenlabs_parser_t *)ctx); }

static ws_read_res_t ws_read_message(esp_tls_t *tls, const ws_msg_sink_t *sink,
                                     uint8_t *rx_buf, uint32_t gen,
                                     int64_t job_started_us, int64_t *last_rx_us, bool wait,
                                     const char *log_name, uint16_t *close_code)
{
    bool in_msg = false;
    bool is_text = false;
    if (close_code) {
        *close_code = 0;
    }

    for (;;) {
        uint8_t hdr[2];
        for (;;) {
            if (gen && job_cancelled(gen)) {
                return in_msg ? WS_RES_ABORTED : WS_RES_CANCELLED;
            }
            int64_t now = esp_timer_get_time();
            if (wait && now - job_started_us > TTS_TOTAL_TIMEOUT_US) {
                ESP_LOGW(TAG, "%s TTS total timeout", log_name);
                return WS_RES_ERROR;
            }
            if (wait && now - *last_rx_us > TTS_STALL_TIMEOUT_US) {
                ESP_LOGW(TAG, "%s TTS stream stalled", log_name);
                return WS_RES_ERROR;
            }
            ssize_t n = esp_tls_conn_read(tls, hdr, 1);
            if (n == 1) {
                break;
            }
            if (n == ESP_TLS_ERR_SSL_WANT_READ || n == ESP_TLS_ERR_SSL_WANT_WRITE) {
                if (!wait && !in_msg) {
                    return WS_RES_EMPTY;
                }
                if (!wait && in_msg && now - *last_rx_us > CARTESIA_WS_IO_TIMEOUT_US) {
                    return WS_RES_ERROR;
                }
                vTaskDelay(pdMS_TO_TICKS(5));
                continue;
            }
            return n == 0 ? WS_RES_CLOSED : WS_RES_ERROR;
        }

        int64_t frame_deadline = esp_timer_get_time() + CARTESIA_WS_IO_TIMEOUT_US;
        if (!ws_read_exact(tls, hdr + 1, 1, gen, frame_deadline)) {
            return (gen && job_cancelled(gen)) ? WS_RES_ABORTED : WS_RES_ERROR;
        }

        bool fin = (hdr[0] & 0x80u) != 0;
        uint8_t opcode = hdr[0] & 0x0fu;
        bool masked = (hdr[1] & 0x80u) != 0;
        uint64_t plen = hdr[1] & 0x7fu;
        uint8_t ext[8];
        if (plen == 126) {
            if (!ws_read_exact(tls, ext, 2, gen, frame_deadline)) {
                return (gen && job_cancelled(gen)) ? WS_RES_ABORTED : WS_RES_ERROR;
            }
            plen = ((uint64_t)ext[0] << 8) | ext[1];
        } else if (plen == 127) {
            if (!ws_read_exact(tls, ext, 8, gen, frame_deadline)) {
                return (gen && job_cancelled(gen)) ? WS_RES_ABORTED : WS_RES_ERROR;
            }
            plen = 0;
            for (int i = 0; i < 8; i++) {
                plen = (plen << 8) | ext[i];
            }
        }
        uint8_t mask[4] = { 0 };
        if (masked && !ws_read_exact(tls, mask, 4, gen, frame_deadline)) {
            return (gen && job_cancelled(gen)) ? WS_RES_ABORTED : WS_RES_ERROR;
        }

        /* RFC 6455 §5.5: control frames may be interleaved inside fragmented messages. */
        if (opcode >= 0x8u) {
            if (!fin || plen > 125) {
                return WS_RES_ERROR;
            }
            uint8_t ctrl[125];
            if (plen > 0 && !ws_read_exact(tls, ctrl, (size_t)plen, gen, frame_deadline)) {
                return (gen && job_cancelled(gen)) ? WS_RES_ABORTED : WS_RES_ERROR;
            }
            if (masked) {
                for (size_t i = 0; i < (size_t)plen; i++) {
                    ctrl[i] ^= mask[i & 3u];
                }
            }
            *last_rx_us = esp_timer_get_time();
            if (opcode == 0x8u) {
                if (close_code && plen >= 2) {
                    *close_code = (uint16_t)(((uint16_t)ctrl[0] << 8) | ctrl[1]);
                }
                return WS_RES_CLOSED;
            }
            if (opcode == 0x9u) {
                if (!ws_send_frame(tls, 0xAu, ctrl, (size_t)plen, gen,
                                   esp_timer_get_time() + CARTESIA_WS_IO_TIMEOUT_US)) {
                    return WS_RES_ERROR;
                }
            }
            continue;
        }

        if (!in_msg) {
            if (opcode != 0x1u && opcode != 0x2u) {
                return WS_RES_ERROR;
            }
            in_msg = true;
            is_text = (opcode == 0x1u);
            if (is_text && sink && sink->begin_msg) {
                sink->begin_msg(sink->ctx);
            }
        } else if (opcode != 0x0u) {
            return WS_RES_ERROR;
        }

        uint64_t rem = plen;
        size_t mask_off = 0;
        while (rem > 0) {
            if (gen && job_cancelled(gen)) {
                return WS_RES_ABORTED;
            }
            int64_t now = esp_timer_get_time();
            if (wait && now - job_started_us > TTS_TOTAL_TIMEOUT_US) {
                ESP_LOGW(TAG, "%s TTS total timeout", log_name);
                return WS_RES_ERROR;
            }
            if (now - *last_rx_us > TTS_STALL_TIMEOUT_US) {
                ESP_LOGW(TAG, "%s TTS frame stalled", log_name);
                return WS_RES_ERROR;
            }
            size_t want = rem < TTS_RX_BUF ? (size_t)rem : TTS_RX_BUF;
            ssize_t n = esp_tls_conn_read(tls, rx_buf, want);
            if (n > 0) {
                if (masked) {
                    for (ssize_t i = 0; i < n; i++) {
                        rx_buf[i] ^= mask[(mask_off + (size_t)i) & 3u];
                    }
                    mask_off += (size_t)n;
                }
                rem -= (uint64_t)n;
                if (is_text && sink && sink->feed && !sink->feed(sink->ctx, rx_buf, (size_t)n)) {
                    return WS_RES_ABORTED;
                }
                /* Update after feeding so playback backpressure in on_pcm() never
                 * counts toward the network stall timeout. */
                *last_rx_us = esp_timer_get_time();
            } else if (n == ESP_TLS_ERR_SSL_WANT_READ || n == ESP_TLS_ERR_SSL_WANT_WRITE) {
                vTaskDelay(pdMS_TO_TICKS(5));
            } else {
                return n == 0 ? WS_RES_CLOSED : WS_RES_ERROR;
            }
        }

        if (fin) {
            if (is_text && sink && sink->end_msg && !sink->end_msg(sink->ctx)) {
                return WS_RES_ABORTED;
            }
            return WS_RES_MSG;
        }
    }
}

static void cartesia_ws_idle_tick(void)
{
    if (!s_cartesia_ws.tls) {
        return;
    }
    int64_t now = esp_timer_get_time();
    if (muse_settings_tts_provider() != MUSE_TTS_PROVIDER_CARTESIA ||
        !muse_settings_cartesia_key_len() ||
        muse_settings_cartesia_key_gen() != s_cartesia_ws.key_gen ||
        now - s_cartesia_ws.last_use_us > CARTESIA_WS_IDLE_CLOSE_US) {
        cartesia_ws_close();
        return;
    }

    uint8_t *rx_buf = (uint8_t *)psram_alloc(TTS_RX_BUF);
    if (rx_buf) {
        int64_t last_rx = now;
        for (int i = 0; i < 4 && s_cartesia_ws.tls; i++) {
            ws_read_res_t r = ws_read_message(s_cartesia_ws.tls, NULL, rx_buf, 0, now, &last_rx,
                                              false, "Cartesia", NULL);
            if (r == WS_RES_EMPTY) {
                break;
            }
            if (r != WS_RES_MSG) {
                ESP_LOGI(TAG, "Cartesia WS closed while idle");
                cartesia_ws_close();
                break;
            }
        }
        free(rx_buf);
    }

    if (s_cartesia_ws.tls && now - s_cartesia_ws.last_ping_us >= CARTESIA_WS_PING_INTERVAL_US) {
        if (!ws_send_frame(s_cartesia_ws.tls, 0x9u, NULL, 0, 0, now + CARTESIA_WS_IO_TIMEOUT_US)) {
            ESP_LOGW(TAG, "Cartesia WS keepalive ping failed");
            cartesia_ws_close();
        } else {
            s_cartesia_ws.last_ping_us = esp_timer_get_time();
        }
    }
}

static bool run_cartesia_tts_chunk(uint32_t gen, const char *api_key, uint32_t key_gen, bool use_proxy,
                                   const char *text_slice, size_t slice_len,
                                   const char *model, const char *voice,
                                   char *body, uint8_t *rx_buf,
                                   muse_tts_cartesia_parser_t *parser, pcm_ctx_t *pctx,
                                   int64_t job_started_us)
{
    for (int attempt = 0; attempt < 2; attempt++) {
        if (job_cancelled(gen)) {
            return false;
        }
        bool reused = s_cartesia_ws.tls != NULL;
        if (!reused) {
            if (!cartesia_ws_connect(gen, api_key, key_gen, use_proxy)) {
                return false;
            }
        }

        char context_id[37];
        format_uuid(context_id);
        size_t body_len = muse_tts_cartesia_build_request_n(text_slice, slice_len, model, voice, "ja",
                                                            context_id, false, body, TTS_REQ_MAX);
        if (!body_len) {
            ESP_LOGW(TAG, "Cartesia TTS request build failed");
            return false;
        }

        int64_t write_deadline = esp_timer_get_time() + CARTESIA_WS_IO_TIMEOUT_US;
        if (!ws_send_frame(s_cartesia_ws.tls, 0x1u, (const uint8_t *)body, body_len, gen, write_deadline)) {
            ESP_LOGW(TAG, "Cartesia WS send failed%s", reused ? " (retrying fresh)" : "");
            cartesia_ws_close();
            if (reused) {
                continue;
            }
            return false;
        }

        muse_tts_cartesia_parser_init(parser, on_pcm, pctx);
        ws_msg_sink_t sink = { cartesia_sink_begin, cartesia_sink_feed, cartesia_sink_end, parser };
        int64_t last_rx_us = esp_timer_get_time();
        bool done = false;
        bool retry_fresh = false;

        while (!job_cancelled(gen)) {
            ws_read_res_t r = ws_read_message(s_cartesia_ws.tls, &sink, rx_buf, gen,
                                              job_started_us, &last_rx_us, true, "Cartesia", NULL);
            if (r == WS_RES_CANCELLED) {
                char cancel_buf[96];
                size_t clen = muse_tts_cartesia_build_cancel(context_id, cancel_buf, sizeof(cancel_buf));
                if (clen > 0) {
                    (void)ws_send_frame(s_cartesia_ws.tls, 0x1u, (const uint8_t *)cancel_buf, clen,
                                        0, esp_timer_get_time() + 1000000LL);
                }
                cartesia_ws_close();
                return false;
            }
            if (r == WS_RES_ABORTED) {
                cartesia_ws_close();
                return false;
            }
            if (r != WS_RES_MSG) {
                bool can_retry = reused && parser->total_samples == 0 && !job_cancelled(gen);
                ESP_LOGW(TAG, "Cartesia WS %s%s",
                         r == WS_RES_CLOSED ? "closed" : "read error",
                         can_retry ? " (retrying fresh)" : "");
                cartesia_ws_close();
                if (can_retry) {
                    retry_fresh = true;
                }
                break;
            }

            s_cartesia_ws.last_use_us = esp_timer_get_time();
            if (parser->context_id[0] && strcmp(parser->context_id, context_id) != 0) {
                continue;
            }
            if (parser->msg_type == MUSE_CARTESIA_MSG_ERROR) {
                ESP_LOGW(TAG, "Cartesia TTS error %d (%s)", parser->status_code,
                         parser->err_msg[0] ? parser->err_msg : "error");
                cartesia_ws_close();
                return false;
            }
            if (parser->msg_type == MUSE_CARTESIA_MSG_DONE ||
                (parser->msg_type == MUSE_CARTESIA_MSG_CHUNK && parser->msg_done)) {
                done = true;
                break;
            }
        }

        if (retry_fresh) {
            continue;
        }
        if (!done || job_cancelled(gen)) {
            if (job_cancelled(gen) && s_cartesia_ws.tls) {
                char cancel_buf[96];
                size_t clen = muse_tts_cartesia_build_cancel(context_id, cancel_buf, sizeof(cancel_buf));
                if (clen > 0) {
                    (void)ws_send_frame(s_cartesia_ws.tls, 0x1u, (const uint8_t *)cancel_buf, clen,
                                        0, esp_timer_get_time() + 1000000LL);
                }
                cartesia_ws_close();
            }
            return false;
        }
        if (parser->total_samples == 0) {
            ESP_LOGW(TAG, "Cartesia TTS chunk returned no audio");
            return false;
        }
        return true;
    }
    return false;
}

static bool run_cartesia_tts(uint32_t gen, const char *text)
{
    char api_key[MUSE_CARTESIA_KEY_MAX + 1];
    char voice[MUSE_CARTESIA_VOICE_MAX + 1];
    char model[MUSE_TTS_MODEL_MAX + 1];

    uint32_t key_gen = muse_settings_cartesia_key_gen();
    muse_settings_cartesia_key(api_key);
    muse_settings_cartesia_voice(voice);
    muse_settings_cartesia_model(model);

    if (!api_key[0]) {
        cartesia_ws_close();
        mbedtls_platform_zeroize(api_key, sizeof(api_key));
        return false;
    }

    network_proxy_config_t proxy;
    network_proxy_get_active(&proxy);
    bool use_proxy = proxy.type != NETWORK_PROXY_OFF;
    network_proxy_wipe(&proxy, sizeof(proxy));

    if (s_cartesia_ws.tls &&
        (s_cartesia_ws.key_gen != key_gen || s_cartesia_ws.use_proxy != use_proxy)) {
        cartesia_ws_close();
    }

    char *body = (char *)psram_alloc(TTS_REQ_MAX);
    uint8_t *rx_buf = (uint8_t *)psram_alloc(TTS_RX_BUF);
    muse_tts_cartesia_parser_t *parser = (muse_tts_cartesia_parser_t *)psram_alloc(sizeof(*parser));
    if (!body || !rx_buf || !parser) {
        ESP_LOGW(TAG, "Cartesia TTS out of memory");
        mbedtls_platform_zeroize(api_key, sizeof(api_key));
        free(body);
        free(rx_buf);
        free(parser);
        return false;
    }

    bool ok = false;
    int64_t job_started_us = esp_timer_get_time();
    size_t text_len = strlen(text);
    size_t cursor = 0;
    int chunk_idx = 0;
    size_t total_samples = 0;
    bool all_ok = true;
    pcm_ctx_t pctx = { .gen = gen, .first_pcm = false, .started_us = job_started_us };
    muse_tts_chunk_t chunk;

    while (muse_tts_next_chunk(text, text_len, &cursor, chunk_idx == 0, &chunk)) {
        if (job_cancelled(gen)) {
            all_ok = false;
            break;
        }
        if (esp_timer_get_time() - job_started_us > TTS_TOTAL_TIMEOUT_US) {
            ESP_LOGW(TAG, "Cartesia TTS total timeout before chunk %d", chunk_idx);
            all_ok = false;
            break;
        }
        ESP_LOGI(TAG, "Cartesia TTS chunk %d (%s, voice %s, %u bytes%s)", chunk_idx, model,
                 muse_tts_cartesia_voice_display(voice), (unsigned)chunk.len,
                 s_cartesia_ws.tls ? ", ws reused" : "");
        if (!run_cartesia_tts_chunk(gen, api_key, key_gen, use_proxy,
                                    text + chunk.start, chunk.len, model, voice,
                                    body, rx_buf, parser, &pctx, job_started_us)) {
            if (!job_cancelled(gen)) {
                ESP_LOGW(TAG, "Cartesia TTS stopped at chunk %d (%u/%u bytes spoken)", chunk_idx,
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
        ESP_LOGI(TAG, "Cartesia TTS done: %d chunk(s), %u samples @ %d Hz (%.2fs) in %lld ms",
                 chunk_idx, (unsigned)total_samples, MUSE_CARTESIA_SAMPLE_RATE,
                 (double)total_samples / MUSE_CARTESIA_SAMPLE_RATE,
                 (long long)((esp_timer_get_time() - job_started_us) / 1000));
    }

    mbedtls_platform_zeroize(api_key, sizeof(api_key));
    free(body);
    free(rx_buf);
    free(parser);
    return ok;
}

/* ---- ElevenLabs Flash WebSocket TTS client (worker task only) ---- */

static esp_tls_t *elevenlabs_ws_connect(uint32_t gen, const char *api_key,
                                        const char *voice, const char *model)
{
    if (job_cancelled(gen)) {
        return NULL;
    }
    esp_tls_t *tls = esp_tls_init();
    if (!tls) {
        ESP_LOGW(TAG, "ElevenLabs WS tls init failed");
        return NULL;
    }
    esp_tls_cfg_t cfg = {
        .crt_bundle_attach = esp_crt_bundle_attach,
        .timeout_ms = TTS_CONNECT_TIMEOUT_MS,
    };
    int64_t t0 = esp_timer_get_time();
    if (network_proxy_tls_connect(MUSE_ELEVENLABS_HOST, sizeof(MUSE_ELEVENLABS_HOST) - 1,
                                  MUSE_ELEVENLABS_PORT, &cfg, tls) != 1) {
        ESP_LOGW(TAG, "ElevenLabs WS TLS connect failed");
        esp_tls_conn_destroy(tls);
        return NULL;
    }
    if (job_cancelled(gen)) {
        esp_tls_conn_destroy(tls);
        return NULL;
    }
    int fd = -1;
    if (esp_tls_get_conn_sockfd(tls, &fd) != ESP_OK || fd < 0) {
        ESP_LOGW(TAG, "ElevenLabs WS sockfd unavailable");
        esp_tls_conn_destroy(tls);
        return NULL;
    }
    lwip_fcntl(fd, F_SETFL, lwip_fcntl(fd, F_GETFL, 0) | O_NONBLOCK);

    char *req = (char *)psram_alloc(ELEVENLABS_WS_UPGRADE_REQ_MAX);
    char *hdr = (char *)psram_alloc(CARTESIA_WS_HDR_MAX);
    if (!req || !hdr) {
        ESP_LOGW(TAG, "ElevenLabs WS out of memory");
        free(req);
        free(hdr);
        esp_tls_conn_destroy(tls);
        return NULL;
    }

    uint8_t nonce[16];
    for (int i = 0; i < 4; i++) {
        uint32_t r = esp_random();
        memcpy(nonce + i * 4, &r, 4);
    }
    char ws_key[25];
    muse_tts_b64_encode_16(nonce, ws_key);
    size_t req_len = muse_tts_elevenlabs_build_ws_upgrade(api_key, ws_key, voice, model, "ja",
                                                          req, ELEVENLABS_WS_UPGRADE_REQ_MAX);
    int64_t deadline = esp_timer_get_time() + CARTESIA_WS_IO_TIMEOUT_US;
    bool sent = req_len > 0 && ws_write_all(tls, req, req_len, gen, deadline);
    mbedtls_platform_zeroize(req, ELEVENLABS_WS_UPGRADE_REQ_MAX);
    free(req);
    if (!sent) {
        ESP_LOGW(TAG, "ElevenLabs WS upgrade write failed");
        free(hdr);
        esp_tls_conn_destroy(tls);
        return NULL;
    }

    /* Read upgrade headers 1 byte at a time so we never over-read past \r\n\r\n
     * into the first WebSocket frame. */
    size_t have = 0;
    bool hdr_done = false;
    while (have < CARTESIA_WS_HDR_MAX) {
        if (job_cancelled(gen) || esp_timer_get_time() >= deadline) {
            break;
        }
        uint8_t ch = 0;
        ssize_t n = esp_tls_conn_read(tls, &ch, 1);
        if (n == 1) {
            hdr[have++] = (char)ch;
            if (have >= 4 && memcmp(hdr + have - 4, "\r\n\r\n", 4) == 0) {
                hdr_done = true;
                break;
            }
        } else if (n == ESP_TLS_ERR_SSL_WANT_READ || n == ESP_TLS_ERR_SSL_WANT_WRITE) {
            vTaskDelay(pdMS_TO_TICKS(5));
        } else {
            break;
        }
    }
    int status = hdr_done ? muse_tts_ws_parse_status(hdr, have) : 0;
    free(hdr);
    if (status != 101) {
        if (!job_cancelled(gen)) {
            ESP_LOGW(TAG, "ElevenLabs WS upgrade rejected (HTTP %d)", status);
        }
        esp_tls_conn_destroy(tls);
        return NULL;
    }
    ESP_LOGI(TAG, "ElevenLabs WS connected in %lld ms", (long long)((esp_timer_get_time() - t0) / 1000));
    return tls;
}

static bool run_elevenlabs_tts(uint32_t gen, const char *text)
{
    char api_key[MUSE_ELEVENLABS_KEY_MAX + 1];
    char voice[MUSE_ELEVENLABS_VOICE_MAX + 1];
    char model[MUSE_TTS_MODEL_MAX + 1];

    muse_settings_elevenlabs_key(api_key);
    muse_settings_elevenlabs_voice(voice);
    muse_settings_elevenlabs_model(model);

    if (!api_key[0]) {
        mbedtls_platform_zeroize(api_key, sizeof(api_key));
        return false;
    }

    char *body = (char *)psram_alloc(TTS_REQ_MAX);
    uint8_t *rx_buf = (uint8_t *)psram_alloc(TTS_RX_BUF);
    muse_tts_elevenlabs_parser_t *parser = (muse_tts_elevenlabs_parser_t *)psram_alloc(sizeof(*parser));
    if (!body || !rx_buf || !parser) {
        ESP_LOGW(TAG, "ElevenLabs TTS out of memory");
        mbedtls_platform_zeroize(api_key, sizeof(api_key));
        free(body);
        free(rx_buf);
        free(parser);
        return false;
    }

    bool ok = false;
    int64_t job_started_us = esp_timer_get_time();
    esp_tls_t *tls = elevenlabs_ws_connect(gen, api_key, voice, model);
    /* Key was sent in the upgrade header; wipe our stack copy immediately. */
    mbedtls_platform_zeroize(api_key, sizeof(api_key));
    if (!tls) {
        goto cleanup;
    }

    /* Send BOS, sentence chunks (flush on chunk 0 for minimal TTFB), then EOS. */
    int64_t write_deadline = esp_timer_get_time() + CARTESIA_WS_IO_TIMEOUT_US;
    size_t bos_len = muse_tts_elevenlabs_build_bos(body, TTS_REQ_MAX);
    if (!bos_len || !ws_send_frame(tls, 0x1u, (const uint8_t *)body, bos_len, gen, write_deadline)) {
        ESP_LOGW(TAG, "ElevenLabs WS BOS write failed");
        goto cleanup;
    }

    size_t text_len = strlen(text);
    size_t cursor = 0;
    int chunk_idx = 0;
    muse_tts_chunk_t chunk;
    while (muse_tts_next_chunk(text, text_len, &cursor, chunk_idx == 0, &chunk)) {
        if (job_cancelled(gen)) {
            goto cleanup;
        }
        bool trailing_space = cursor < text_len &&
                              (unsigned char)text[chunk.start + chunk.len - 1] < 0x80;
        size_t clen = muse_tts_elevenlabs_build_chunk_n(text + chunk.start, chunk.len,
                                                        chunk_idx == 0, trailing_space,
                                                        body, TTS_REQ_MAX);
        if (!clen) {
            ESP_LOGW(TAG, "ElevenLabs TTS chunk %d build failed", chunk_idx);
            goto cleanup;
        }
        ESP_LOGI(TAG, "ElevenLabs TTS chunk %d (%s, voice %s, %u bytes)", chunk_idx, model,
                 muse_tts_elevenlabs_voice_display(voice), (unsigned)chunk.len);
        write_deadline = esp_timer_get_time() + CARTESIA_WS_IO_TIMEOUT_US;
        if (!ws_send_frame(tls, 0x1u, (const uint8_t *)body, clen, gen, write_deadline)) {
            ESP_LOGW(TAG, "ElevenLabs WS chunk %d write failed", chunk_idx);
            goto cleanup;
        }
        chunk_idx++;
    }
    if (chunk_idx == 0) {
        goto cleanup;
    }

    size_t eos_len = muse_tts_elevenlabs_build_eos(body, TTS_REQ_MAX);
    write_deadline = esp_timer_get_time() + CARTESIA_WS_IO_TIMEOUT_US;
    if (!eos_len || !ws_send_frame(tls, 0x1u, (const uint8_t *)body, eos_len, gen, write_deadline)) {
        ESP_LOGW(TAG, "ElevenLabs WS EOS write failed");
        goto cleanup;
    }

    pcm_ctx_t pctx = { .gen = gen, .first_pcm = false, .started_us = job_started_us };
    muse_tts_elevenlabs_parser_init(parser, on_pcm, &pctx);
    ws_msg_sink_t sink = { elevenlabs_sink_begin, elevenlabs_sink_feed, elevenlabs_sink_end, parser };
    int64_t last_rx_us = esp_timer_get_time();
    bool done = false;

    while (!job_cancelled(gen)) {
        uint16_t close_code = 0;
        ws_read_res_t r = ws_read_message(tls, &sink, rx_buf, gen,
                                          job_started_us, &last_rx_us, true, "ElevenLabs", &close_code);
        if (r == WS_RES_CANCELLED || r == WS_RES_ABORTED) {
            break;
        }
        if (r == WS_RES_CLOSED) {
            if ((close_code == 0 || close_code == 1000) && parser->total_samples > 0 && !parser->is_error) {
                done = true;
            } else if (!job_cancelled(gen)) {
                ESP_LOGW(TAG, "ElevenLabs WS closed (%u)", (unsigned)close_code);
            }
            break;
        }
        if (r != WS_RES_MSG) {
            if (!job_cancelled(gen)) {
                ESP_LOGW(TAG, "ElevenLabs WS read error");
            }
            break;
        }
        if (parser->is_error) {
            ESP_LOGW(TAG, "ElevenLabs TTS error %d (%s)", parser->err_code,
                     parser->err_msg[0] ? parser->err_msg : "error");
            break;
        }
        if (parser->is_final) {
            done = true;
            break;
        }
    }

    if (done && parser->total_samples > 0 && !job_cancelled(gen)) {
        atomic_store(&s_spoken_bytes, text_len);
        ok = true;
        ESP_LOGI(TAG, "ElevenLabs TTS done: %d chunk(s), %u samples @ %d Hz (%.2fs) in %lld ms",
                 chunk_idx, (unsigned)parser->total_samples, MUSE_ELEVENLABS_SAMPLE_RATE,
                 (double)parser->total_samples / MUSE_ELEVENLABS_SAMPLE_RATE,
                 (long long)((esp_timer_get_time() - job_started_us) / 1000));
    } else if (done && parser->total_samples == 0 && !job_cancelled(gen)) {
        ESP_LOGW(TAG, "ElevenLabs TTS returned no audio");
    }

cleanup:
    if (tls) {
        esp_tls_conn_destroy(tls);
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
            if (s_cartesia_ws.tls) {
                if (ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(CARTESIA_WS_IDLE_POLL_MS)) == 0) {
                    cartesia_ws_idle_tick();
                }
            } else {
                ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
            }
            continue;
        }
        if (job_cancelled(gen)) {
            continue;
        }

        muse_tts_provider_t provider = muse_settings_tts_provider();

        /* Consumer only reads s_pcm_sb when s_stream_gen == s_active_gen, so
         * resetting here before publishing s_stream_gen has no concurrent reader. */
        xStreamBufferReset(s_pcm_sb);
        int init_rate = MUSE_TTS_DEFAULT_RATE;
        if (provider == MUSE_TTS_PROVIDER_CARTESIA) {
            init_rate = MUSE_CARTESIA_SAMPLE_RATE;
        } else if (provider == MUSE_TTS_PROVIDER_ELEVENLABS) {
            init_rate = MUSE_ELEVENLABS_SAMPLE_RATE;
        }
        atomic_store(&s_rate_hz, init_rate);
        atomic_store(&s_spoken_bytes, 0);
        atomic_store(&s_stream_gen, gen);

        bool ok;
        if (provider == MUSE_TTS_PROVIDER_CARTESIA) {
            ok = run_cartesia_tts(gen, s_worker_text);
        } else if (provider == MUSE_TTS_PROVIDER_ELEVENLABS) {
            cartesia_ws_close();
            ok = run_elevenlabs_tts(gen, s_worker_text);
        } else {
            cartesia_ws_close();
            ok = run_gemini_tts(gen, s_worker_text);
        }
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
    if (got > 0) {
        muse_tts_apply_gain_pcm(out, got, muse_settings_tts_gain_db());
    }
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
