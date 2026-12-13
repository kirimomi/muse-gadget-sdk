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
 * Pure-C TTS protocol helpers (Gemini HTTPS SSE, Cartesia Sonic WebSocket,
 * and ElevenLabs Flash WebSocket): request builders, URL/upgrade builders,
 * input validators, sentence chunker, and zero-allocation streaming
 * JSON/base64/PCM parsers. Free of ESP-IDF so the full suite runs on the host
 * under sanitizers.
 */

#define MUSE_TTS_DEFAULT_RATE 24000
#define MUSE_TTS_RATE_MIN 8000
#define MUSE_TTS_RATE_MAX 48000
#define MUSE_TTS_PCM_BATCH 256

#ifndef MUSE_TTS_GAIN_MIN
#define MUSE_TTS_GAIN_MIN 0
#define MUSE_TTS_GAIN_MAX 12
#define MUSE_TTS_GAIN_DEFAULT 6
#endif

/* Applies digital gain in dB (clamped to MUSE_TTS_GAIN_MIN..MUSE_TTS_GAIN_MAX)
 * with smooth soft clipping above the knee to mono 16-bit signed PCM in place.
 * 0 dB is a bit-exact no-op. */
void muse_tts_apply_gain_pcm(int16_t *pcm, size_t samples, int gain_db);

#define MUSE_CARTESIA_HOST "api.cartesia.ai"
#define MUSE_CARTESIA_PORT 443
#define MUSE_CARTESIA_WS_PATH "/tts/websocket"
#define MUSE_CARTESIA_API_VERSION "2026-08-14"
#define MUSE_CARTESIA_SAMPLE_RATE 16000
#define MUSE_CARTESIA_DEFAULT_MODEL "sonic-3.6"
#define MUSE_CARTESIA_DEFAULT_VOICE "Aiko"

#define MUSE_ELEVENLABS_HOST "api.elevenlabs.io"
#define MUSE_ELEVENLABS_PORT 443
#define MUSE_ELEVENLABS_SAMPLE_RATE 16000
#define MUSE_ELEVENLABS_DEFAULT_MODEL "eleven_flash_v2_5"
#define MUSE_ELEVENLABS_DEFAULT_VOICE "Morioki"

/* Validates an API key: empty (clears) or 1..max_len printable non-space ASCII. */
bool muse_tts_validate_key(const char *s, size_t max_len);

/* Validates a model or voice identifier: empty (default) or 1..max_len of [A-Za-z0-9._-],
 * not starting with '.' or '-' and containing no "..". */
bool muse_tts_validate_ident(const char *s, size_t max_len);

/* Builds the Gemini streamGenerateContent SSE endpoint URL for `model`. */
bool muse_tts_build_url(const char *model, char *out, size_t cap);

/* Builds the Gemini streamGenerateContent JSON request body for `text` and optional `voice`.
 * Preserves UTF-8 text verbatim while escaping JSON control/quote/backslash characters.
 * Returns the length written (excluding NUL), or 0 if invalid or it doesn't fit cap. */
size_t muse_tts_build_request(const char *text, const char *voice, char *out, size_t cap);

/* Length-bounded variant of muse_tts_build_request for chunk slices. */
size_t muse_tts_build_request_n(const char *text, size_t text_len, const char *voice, char *out, size_t cap);

/*
 * Sentence/clause chunker for low-latency streaming TTS.
 *
 * Splits UTF-8 reply text into natural chunks so chunk 0 can be synthesized
 * and played immediately while subsequent chunks are synthesized in parallel:
 *   - First chunk: ends at the first sentence boundary once at least
 *     MUSE_TTS_SPLIT_FIRST_MIN Unicode code points have been collected.
 *   - Subsequent chunks: merge sentences until at least MUSE_TTS_SPLIT_REST_MIN
 *     code points (reducing HTTP round-trips and keeping natural prosody),
 *     capped at MUSE_TTS_SPLIT_REST_MAX code points.
 *   - Short trailing remainders (< MUSE_TTS_SPLIT_TAIL_MIN code points) are
 *     absorbed into the current chunk when within its max limit.
 *   - Overlong sentences without sentence terminators fall back to clause
 *     breaks (、 ， , ； ; ： : ・ or space) before breaking on a UTF-8 char.
 */
#define MUSE_TTS_SPLIT_FIRST_MIN 8
#define MUSE_TTS_SPLIT_FIRST_MAX 80
#define MUSE_TTS_SPLIT_REST_MIN  45
#define MUSE_TTS_SPLIT_REST_MAX  120
#define MUSE_TTS_SPLIT_TAIL_MIN  12

typedef struct {
    size_t start;   /* byte offset into text (leading whitespace trimmed) */
    size_t len;     /* byte length of chunk (trailing whitespace trimmed) */
} muse_tts_chunk_t;

/*
 * Extracts the next non-empty chunk from UTF-8 `text` (`len` bytes), starting
 * at `*cursor`, and advances `*cursor` past the consumed span and any trailing
 * whitespace. Pass `first = true` for the opening chunk and `false` thereafter.
 * Returns true if a chunk was written to `*out`, false when no text remains.
 */
bool muse_tts_next_chunk(const char *text, size_t len, size_t *cursor, bool first, muse_tts_chunk_t *out);

/* Callback invoked with decoded mono 16-bit signed PCM samples.
 * Return false to stop parsing early (e.g. on cancellation). */
typedef bool (*muse_tts_pcm_cb_t)(const int16_t *pcm, size_t samples, int sample_rate_hz, void *ctx);

typedef struct {
    muse_tts_pcm_cb_t cb;
    void *cb_ctx;

    /* JSON / SSE scanner state */
    uint8_t state;
    bool esc;
    bool sse_line_start;
    bool expect_val;
    bool expect_inline_obj;
    bool expect_error_obj;
    bool has_error;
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

/* ---- Cartesia Sonic WebSocket TTS helpers ---- */

typedef struct {
    const char *name;     /* short identifier saved in NVS / serial (e.g. "Aiko") */
    const char *label;    /* UI label (e.g. "Aiko (Female)") */
    const char *id;       /* Cartesia voice UUID */
} muse_tts_cartesia_voice_t;

size_t muse_tts_cartesia_voice_count(void);
const muse_tts_cartesia_voice_t *muse_tts_cartesia_voice_at(size_t idx);

/* Resolves a preset name (case-insensitive) or custom UUID to a Cartesia voice UUID.
 * NULL or empty resolves to the default Japanese voice UUID. */
const char *muse_tts_cartesia_resolve_voice(const char *voice);

/* Returns the preset short name if `voice` matches a preset name or UUID;
 * otherwise returns `voice` (or the default preset name if NULL/empty). */
const char *muse_tts_cartesia_voice_display(const char *voice);

/* Base64-encodes a 16-byte nonce into a 24-char RFC 6455 Sec-WebSocket-Key (+ NUL). */
void muse_tts_b64_encode_16(const uint8_t in[16], char out[25]);

/* Builds the HTTP/1.1 WebSocket upgrade request for wss://api.cartesia.ai/tts/websocket.
 * Authenticates via X-API-Key header and pins Cartesia-Version (API key never in URL).
 * Returns length written (excluding NUL), or 0 on invalid input or buffer overflow. */
size_t muse_tts_cartesia_build_ws_upgrade(const char *api_key, const char *ws_key_b64,
                                          char *out, size_t cap);

/* Parses the 3-digit HTTP status code from a WebSocket upgrade response header, or 0. */
int muse_tts_ws_parse_status(const char *hdr, size_t len);

/* Builds a Cartesia WebSocket TTS JSON request for raw 16000 Hz pcm_s16le output.
 * `voice` may be a preset name, custom UUID, or NULL/empty (resolved to default).
 * `language` is optional (e.g. "ja"); NULL or empty omits the field.
 * Returns length written (excluding NUL), or 0 on invalid input or buffer overflow. */
size_t muse_tts_cartesia_build_request_n(const char *text, size_t text_len,
                                         const char *model, const char *voice,
                                         const char *language, const char *context_id,
                                         bool cont, char *out, size_t cap);

/* Builds a Cartesia context cancel JSON frame: {"context_id":"...","cancel":true}. */
size_t muse_tts_cartesia_build_cancel(const char *context_id, char *out, size_t cap);

typedef enum {
    MUSE_CARTESIA_MSG_NONE = 0,
    MUSE_CARTESIA_MSG_CHUNK,
    MUSE_CARTESIA_MSG_DONE,
    MUSE_CARTESIA_MSG_ERROR,
    MUSE_CARTESIA_MSG_OTHER,
} muse_cartesia_msg_type_t;

typedef struct {
    muse_tts_pcm_cb_t cb;
    void *cb_ctx;
    int sample_rate;

    /* Per-message JSON scanner state (reset by muse_tts_cartesia_parser_begin_msg) */
    uint8_t state;
    bool esc;
    bool expect_val;
    uint8_t cur_key;
    uint16_t depth;

    char key_buf[24];
    uint8_t key_len;
    bool key_overflow;

    char val_buf[64];
    uint8_t val_len;

    muse_cartesia_msg_type_t msg_type;
    bool msg_done;
    int status_code;
    char context_id[64];
    char err_msg[96];

    /* Streaming base64 state (per data field) */
    uint8_t b64_q[4];
    uint8_t b64_n;

    /* Raw PCM16 little-endian assembly (persists across chunks in the same context) */
    bool has_odd_byte;
    uint8_t odd_byte;
    int16_t pcm_buf[MUSE_TTS_PCM_BATCH];
    size_t pcm_len;

    /* Stats across the context */
    size_t total_samples;
    bool aborted;
} muse_tts_cartesia_parser_t;

void muse_tts_cartesia_parser_init(muse_tts_cartesia_parser_t *p, muse_tts_pcm_cb_t cb, void *ctx);
void muse_tts_cartesia_parser_begin_msg(muse_tts_cartesia_parser_t *p);
bool muse_tts_cartesia_parser_feed(muse_tts_cartesia_parser_t *p, const uint8_t *data, size_t len);
bool muse_tts_cartesia_parser_end_msg(muse_tts_cartesia_parser_t *p);

/* ---- ElevenLabs Flash WebSocket TTS helpers ---- */

typedef struct {
    const char *name;     /* short identifier saved in NVS / serial (e.g. "Morioki") */
    const char *label;    /* UI label (e.g. "Morioki (Female)") */
    const char *id;       /* ElevenLabs 20-char voice ID */
} muse_tts_elevenlabs_voice_t;

size_t muse_tts_elevenlabs_voice_count(void);
const muse_tts_elevenlabs_voice_t *muse_tts_elevenlabs_voice_at(size_t idx);

/* Resolves a preset name (case-insensitive) or custom voice ID to an ElevenLabs voice ID.
 * NULL or empty resolves to the default voice ID. */
const char *muse_tts_elevenlabs_resolve_voice(const char *voice);

/* Returns the preset short name if `voice` matches a preset name or ID;
 * otherwise returns `voice` (or the default preset name if NULL/empty). */
const char *muse_tts_elevenlabs_voice_display(const char *voice);

/* Builds the HTTP/1.1 WebSocket upgrade request for
 * wss://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream-input?model_id=...&output_format=pcm_16000&auto_mode=true
 * Authenticates via xi-api-key header (API key never in URL).
 * `voice` may be a preset name, custom voice ID, or NULL/empty (default).
 * `model` may be NULL/empty (default eleven_flash_v2_5).
 * `language` is optional (e.g. "ja"); NULL or empty omits language_code.
 * Returns length written (excluding NUL), or 0 on invalid input or buffer overflow. */
size_t muse_tts_elevenlabs_build_ws_upgrade(const char *api_key, const char *ws_key_b64,
                                            const char *voice, const char *model,
                                            const char *language, char *out, size_t cap);

/* Builds the ElevenLabs WebSocket BOS initialization frame: {"text":" "}. */
size_t muse_tts_elevenlabs_build_bos(char *out, size_t cap);

/* Builds an ElevenLabs WebSocket text chunk JSON frame.
 * Sets "flush":true when `flush` is true (lowest first-audio latency), or
 * "try_trigger_generation":true otherwise. If `trailing_space` is true, appends
 * a single ASCII space inside the JSON string to preserve word boundaries.
 * Returns length written (excluding NUL), or 0 on invalid input or buffer overflow. */
size_t muse_tts_elevenlabs_build_chunk_n(const char *text, size_t text_len,
                                         bool flush, bool trailing_space,
                                         char *out, size_t cap);

/* Builds the ElevenLabs WebSocket EOS termination frame: {"text":""}. */
size_t muse_tts_elevenlabs_build_eos(char *out, size_t cap);

typedef struct {
    muse_tts_pcm_cb_t cb;
    void *cb_ctx;
    int sample_rate;

    /* Per-message JSON scanner state (reset by muse_tts_elevenlabs_parser_begin_msg) */
    uint8_t state;
    bool esc;
    bool expect_val;
    bool expect_detail_obj;
    uint8_t cur_key;
    uint16_t depth;
    uint16_t detail_depth;

    char key_buf[24];
    uint8_t key_len;
    bool key_overflow;

    char val_buf[64];
    uint8_t val_len;

    bool is_final;
    bool is_error;
    int err_code;
    char err_msg[96];

    /* Streaming base64 state (per audio field) */
    uint8_t b64_q[4];
    uint8_t b64_n;

    /* Raw PCM16 little-endian assembly (persists across messages in the same stream) */
    bool has_odd_byte;
    uint8_t odd_byte;
    int16_t pcm_buf[MUSE_TTS_PCM_BATCH];
    size_t pcm_len;

    /* Stats across the stream */
    size_t total_samples;
    bool aborted;
} muse_tts_elevenlabs_parser_t;

void muse_tts_elevenlabs_parser_init(muse_tts_elevenlabs_parser_t *p, muse_tts_pcm_cb_t cb, void *ctx);
void muse_tts_elevenlabs_parser_begin_msg(muse_tts_elevenlabs_parser_t *p);
bool muse_tts_elevenlabs_parser_feed(muse_tts_elevenlabs_parser_t *p, const uint8_t *data, size_t len);
bool muse_tts_elevenlabs_parser_end_msg(muse_tts_elevenlabs_parser_t *p);

#ifdef __cplusplus
}
#endif
