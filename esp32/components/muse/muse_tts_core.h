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

#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/*
 * Pure-C Gemini TTS protocol helpers: request builder, URL builder, input
 * validators, and a zero-allocation streaming SSE/JSON/base64/PCM(or WAV)
 * parser. Free of ESP-IDF so the full suite runs on the host under sanitizers.
 */

#define MUSE_TTS_DEFAULT_RATE 24000
#define MUSE_TTS_RATE_MIN 8000
#define MUSE_TTS_RATE_MAX 48000
#define MUSE_TTS_PCM_BATCH 256

/* Validates an API key: empty (clears) or 1..max_len printable non-space ASCII. */
bool muse_tts_validate_key(const char *s, size_t max_len);

/* Validates a model or voice identifier: empty (default) or 1..max_len of [A-Za-z0-9._-],
 * not starting with '.' or '-' and containing no "..". */
bool muse_tts_validate_ident(const char *s, size_t max_len);

/* Builds the Gemini streamGenerateContent SSE endpoint URL for `model`. */
bool muse_tts_build_url(const char *model, char *out, size_t cap);

/* Builds the Gemini generateContent JSON request body for `text` and optional `voice`.
 * Preserves UTF-8 text verbatim while escaping JSON control/quote/backslash characters.
 * Returns the length written (excluding NUL), or 0 if invalid or it doesn't fit cap. */
size_t muse_tts_build_request(const char *text, const char *voice, char *out, size_t cap);

/* Callback invoked with decoded mono 16-bit signed PCM samples.
 * Return false to stop parsing early (e.g. on cancellation). */
typedef bool (*muse_tts_pcm_cb_t)(const int16_t *pcm, size_t samples, int sample_rate_hz, void *ctx);

typedef struct {
    muse_tts_pcm_cb_t cb;
    void *cb_ctx;

    /* JSON / SSE scanner state */
    uint8_t state;
    bool esc;
    bool expect_val;
    bool expect_inline_obj;
    bool expect_error_obj;
    uint8_t cur_key;
    uint16_t depth;
    uint16_t inline_depth;
    uint16_t error_depth;

    char key_buf[24];
    uint8_t key_len;
    bool key_overflow;

    char mime_buf[96];
    uint8_t mime_len;

    char err_status[48];
    uint8_t err_len;

    /* Audio format (from mimeType or WAV fmt chunk; defaults to 24 kHz mono) */
    int sample_rate;
    int channels;

    /* Streaming base64 state */
    uint8_t b64_q[4];
    uint8_t b64_n;

    /* WAV header detection / stripping per inlineData.data field */
    uint8_t wav_state;
    uint8_t wav_pos;
    uint8_t wav_hdr[16];
    uint32_t wav_skip;

    /* PCM16 assembly & optional stereo downmix */
    bool has_odd_byte;
    uint8_t odd_byte;
    bool has_left;
    int16_t left_sample;
    int16_t pcm_buf[MUSE_TTS_PCM_BATCH];
    size_t pcm_len;

    /* Stats */
    size_t total_samples;
    bool aborted;
} muse_tts_parser_t;

void muse_tts_parser_init(muse_tts_parser_t *p, muse_tts_pcm_cb_t cb, void *ctx);
bool muse_tts_parser_feed(muse_tts_parser_t *p, const uint8_t *data, size_t len);
bool muse_tts_parser_finish(muse_tts_parser_t *p);

#ifdef __cplusplus
}
#endif
