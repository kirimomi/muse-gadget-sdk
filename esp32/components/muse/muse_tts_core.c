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

#include "muse_tts_core.h"

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum {
    J_SCAN = 0,
    J_STR_KEY,
    J_STR_MIME,
    J_STR_DATA,
    J_STR_ERR_STATUS,
    J_STR_SKIP,
};

enum {
    KEY_NONE = 0,
    KEY_MIME,
    KEY_DATA,
    KEY_ERR_STATUS,
};

enum {
    WAV_PROBE = 0,
    WAV_CHUNK_HDR,
    WAV_FMT,
    WAV_SKIP,
    WAV_PASSTHROUGH,
};

bool muse_tts_validate_key(const char *s, size_t max_len)
{
    if (!s) {
        return false;
    }
    size_t n = 0;
    for (const unsigned char *p = (const unsigned char *)s; *p; p++, n++) {
        if (n >= max_len || *p < 0x21 || *p > 0x7e) {
            return false;
        }
    }
    return true;
}

bool muse_tts_validate_ident(const char *s, size_t max_len)
{
    if (!s) {
        return false;
    }
    if (!s[0]) {
        return true;
    }
    if (s[0] == '.' || s[0] == '-') {
        return false;
    }
    size_t n = 0;
    char prev = 0;
    for (const char *p = s; *p; p++, n++) {
        unsigned char c = (unsigned char)*p;
        bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                  (c >= '0' && c <= '9') || c == '.' || c == '_' || c == '-';
        if (n >= max_len || !ok || (prev == '.' && c == '.')) {
            return false;
        }
        prev = *p;
    }
    return true;
}

bool muse_tts_build_url(const char *model, char *out, size_t cap)
{
    if (!model || !model[0] || !out || !cap || !muse_tts_validate_ident(model, 63)) {
        return false;
    }
    int n = snprintf(out, cap,
                     "https://generativelanguage.googleapis.com/v1beta/models/%s:streamGenerateContent?alt=sse",
                     model);
    return n > 0 && (size_t)n < cap;
}

static bool append_raw(char *out, size_t cap, size_t *pos, const char *s, size_t n)
{
    if (*pos + n >= cap) {
        return false;
    }
    memcpy(out + *pos, s, n);
    *pos += n;
    out[*pos] = '\0';
    return true;
}

static bool append_json_escaped(char *out, size_t cap, size_t *pos, const char *s)
{
    static const char hex[] = "0123456789abcdef";
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        unsigned char c = *p;
        if (c == '"' || c == '\\') {
            char esc[2] = { '\\', (char)c };
            if (!append_raw(out, cap, pos, esc, 2)) return false;
        } else if (c == '\b') {
            if (!append_raw(out, cap, pos, "\\b", 2)) return false;
        } else if (c == '\f') {
            if (!append_raw(out, cap, pos, "\\f", 2)) return false;
        } else if (c == '\n') {
            if (!append_raw(out, cap, pos, "\\n", 2)) return false;
        } else if (c == '\r') {
            if (!append_raw(out, cap, pos, "\\r", 2)) return false;
        } else if (c == '\t') {
            if (!append_raw(out, cap, pos, "\\t", 2)) return false;
        } else if (c < 0x20) {
            char u[6] = { '\\', 'u', '0', '0', hex[c >> 4], hex[c & 0x0f] };
            if (!append_raw(out, cap, pos, u, 6)) return false;
        } else {
            char ch = (char)c;
            if (!append_raw(out, cap, pos, &ch, 1)) return false;
        }
    }
    return true;
}

size_t muse_tts_build_request(const char *text, const char *voice, char *out, size_t cap)
{
    if (!text || !text[0] || !out || cap < 64) {
        return 0;
    }
    if (voice && voice[0] && !muse_tts_validate_ident(voice, 31)) {
        return 0;
    }
    size_t pos = 0;
    static const char head[] = "{\"contents\":[{\"role\":\"user\",\"parts\":[{\"text\":\"";
    static const char mid_voice[] =
        "\"}]}],\"generationConfig\":{\"responseModalities\":[\"AUDIO\"],"
        "\"speechConfig\":{\"voiceConfig\":{\"prebuiltVoiceConfig\":{\"voiceName\":\"";
    static const char tail_voice[] = "\"}}}}}";
    static const char tail_novoice[] =
        "\"}]}],\"generationConfig\":{\"responseModalities\":[\"AUDIO\"]}}";

    if (!append_raw(out, cap, &pos, head, sizeof(head) - 1)) return 0;
    if (!append_json_escaped(out, cap, &pos, text)) return 0;
    if (voice && voice[0]) {
        if (!append_raw(out, cap, &pos, mid_voice, sizeof(mid_voice) - 1)) return 0;
        if (!append_json_escaped(out, cap, &pos, voice)) return 0;
        if (!append_raw(out, cap, &pos, tail_voice, sizeof(tail_voice) - 1)) return 0;
    } else {
        if (!append_raw(out, cap, &pos, tail_novoice, sizeof(tail_novoice) - 1)) return 0;
    }
    return pos;
}

/* ---- Streaming SSE/JSON/base64/PCM parser ---- */

static bool flush_pcm(muse_tts_parser_t *p)
{
    if (!p->pcm_len) {
        return !p->aborted;
    }
    size_t n = p->pcm_len;
    p->pcm_len = 0;
    p->total_samples += n;
    if (p->cb && !p->cb(p->pcm_buf, n, p->sample_rate, p->cb_ctx)) {
        p->aborted = true;
        return false;
    }
    return true;
}

static bool push_pcm_byte(muse_tts_parser_t *p, uint8_t b)
{
    if (!p->has_odd_byte) {
        p->odd_byte = b;
        p->has_odd_byte = true;
        return true;
    }
    int16_t s = (int16_t)((uint16_t)p->odd_byte | ((uint16_t)b << 8));
    p->has_odd_byte = false;

    if (p->channels == 2) {
        if (!p->has_left) {
            p->left_sample = s;
            p->has_left = true;
            return true;
        }
        s = (int16_t)(((int32_t)p->left_sample + (int32_t)s) / 2);
        p->has_left = false;
    }
    p->pcm_buf[p->pcm_len++] = s;
    if (p->pcm_len == MUSE_TTS_PCM_BATCH) {
        return flush_pcm(p);
    }
    return true;
}

static bool flush_probe_as_pcm(muse_tts_parser_t *p)
{
    for (uint8_t i = 0; i < p->wav_pos; i++) {
        if (!push_pcm_byte(p, p->wav_hdr[i])) {
            return false;
        }
    }
    p->wav_pos = 0;
    p->wav_state = WAV_PASSTHROUGH;
    return true;
}

static uint16_t read_le16(const uint8_t *b)
{
    return (uint16_t)b[0] | ((uint16_t)b[1] << 8);
}

static uint32_t read_le32(const uint8_t *b)
{
    return (uint32_t)b[0] | ((uint32_t)b[1] << 8) | ((uint32_t)b[2] << 16) | ((uint32_t)b[3] << 24);
}

static bool push_decoded_byte(muse_tts_parser_t *p, uint8_t b)
{
    switch (p->wav_state) {
    case WAV_PASSTHROUGH:
        return push_pcm_byte(p, b);
    case WAV_PROBE:
        p->wav_hdr[p->wav_pos++] = b;
        if (p->wav_pos == 4 && memcmp(p->wav_hdr, "RIFF", 4) != 0) {
            return flush_probe_as_pcm(p);
        }
        if (p->wav_pos == 12) {
            if (memcmp(p->wav_hdr, "RIFF", 4) == 0 && memcmp(p->wav_hdr + 8, "WAVE", 4) == 0) {
                p->wav_state = WAV_CHUNK_HDR;
                p->wav_pos = 0;
                p->has_odd_byte = false;
                p->has_left = false;
                return true;
            }
            return flush_probe_as_pcm(p);
        }
        return true;
    case WAV_CHUNK_HDR:
        p->wav_hdr[p->wav_pos++] = b;
        if (p->wav_pos == 8) {
            uint32_t sz = read_le32(p->wav_hdr + 4);
            uint32_t padded = (sz & 1u) && sz < UINT32_MAX ? sz + 1u : sz;
            if (memcmp(p->wav_hdr, "data", 4) == 0) {
                p->wav_state = WAV_PASSTHROUGH;
            } else if (memcmp(p->wav_hdr, "fmt ", 4) == 0 && sz >= 16) {
                p->wav_state = WAV_FMT;
                p->wav_pos = 0;
                p->wav_skip = padded;
            } else {
                p->wav_skip = padded;
                p->wav_state = p->wav_skip ? WAV_SKIP : WAV_CHUNK_HDR;
            }
            p->wav_pos = 0;
        }
        return true;
    case WAV_FMT:
        if (p->wav_pos < 16) {
            p->wav_hdr[p->wav_pos++] = b;
            if (p->wav_pos == 16) {
                uint16_t fmt = read_le16(p->wav_hdr);
                uint16_t ch = read_le16(p->wav_hdr + 2);
                uint32_t sr = read_le32(p->wav_hdr + 4);
                if (fmt == 1) {
                    if (ch == 1 || ch == 2) {
                        p->channels = (int)ch;
                    }
                    if (sr >= MUSE_TTS_RATE_MIN && sr <= MUSE_TTS_RATE_MAX) {
                        p->sample_rate = (int)sr;
                    }
                }
            }
        }
        if (p->wav_skip > 0) {
            p->wav_skip--;
        }
        if (p->wav_skip == 0) {
            p->wav_state = WAV_CHUNK_HDR;
            p->wav_pos = 0;
        }
        return true;
    case WAV_SKIP:
        if (p->wav_skip > 0) {
            p->wav_skip--;
        }
        if (p->wav_skip == 0) {
            p->wav_state = WAV_CHUNK_HDR;
            p->wav_pos = 0;
        }
        return true;
    default:
        return true;
    }
}

static int b64_val(uint8_t c)
{
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+' || c == '-') return 62;
    if (c == '/' || c == '_') return 63;
    return -1;
}

static bool feed_b64_char(muse_tts_parser_t *p, uint8_t c)
{
    if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
        return true;
    }
    if (c != '=' && b64_val(c) < 0) {
        return true;
    }
    p->b64_q[p->b64_n++] = c;
    if (p->b64_n < 4) {
        return true;
    }
    p->b64_n = 0;
    int v0 = b64_val(p->b64_q[0]);
    int v1 = b64_val(p->b64_q[1]);
    if (v0 < 0 || v1 < 0) {
        return true;
    }
    if (!push_decoded_byte(p, (uint8_t)((v0 << 2) | (v1 >> 4)))) {
        return false;
    }
    if (p->b64_q[2] != '=') {
        int v2 = b64_val(p->b64_q[2]);
        if (v2 >= 0) {
            if (!push_decoded_byte(p, (uint8_t)(((v1 & 0x0f) << 4) | (v2 >> 2)))) {
                return false;
            }
            if (p->b64_q[3] != '=') {
                int v3 = b64_val(p->b64_q[3]);
                if (v3 >= 0) {
                    if (!push_decoded_byte(p, (uint8_t)(((v2 & 0x03) << 6) | v3))) {
                        return false;
                    }
                }
            }
        }
    }
    return true;
}

static bool finish_data_field(muse_tts_parser_t *p)
{
    /* Flush any unpadded trailing base64 chars (2 or 3). */
    if (p->b64_n >= 2) {
        while (p->b64_n < 4) {
            p->b64_q[p->b64_n++] = '=';
        }
        p->b64_n = 3;
        if (!feed_b64_char(p, '=')) {
            return false;
        }
    }
    p->b64_n = 0;
    if (p->wav_state == WAV_PROBE && p->wav_pos > 0) {
        if (!flush_probe_as_pcm(p)) {
            return false;
        }
    }
    return flush_pcm(p);
}

static bool parse_param_int(const char *mime, const char *name, int *out)
{
    size_t nlen = strlen(name);
    for (const char *s = mime; *s; s++) {
        if (s != mime && s[-1] != ';' && s[-1] != ' ' && s[-1] != '\t') {
            continue;
        }
        size_t i = 0;
        while (i < nlen && tolower((unsigned char)s[i]) == (unsigned char)name[i]) {
            i++;
        }
        if (i == nlen && s[i] == '=') {
            const char *v = s + i + 1;
            if (!isdigit((unsigned char)*v)) {
                continue;
            }
            long val = strtol(v, NULL, 10);
            *out = (int)val;
            return true;
        }
    }
    return false;
}

static void parse_mime_type(muse_tts_parser_t *p)
{
    p->mime_buf[p->mime_len] = '\0';
    int rate = 0;
    if (parse_param_int(p->mime_buf, "rate", &rate) &&
        rate >= MUSE_TTS_RATE_MIN && rate <= MUSE_TTS_RATE_MAX) {
        p->sample_rate = rate;
    }
    int ch = 0;
    if (parse_param_int(p->mime_buf, "channels", &ch) && (ch == 1 || ch == 2)) {
        p->channels = ch;
    }
}

void muse_tts_parser_init(muse_tts_parser_t *p, muse_tts_pcm_cb_t cb, void *ctx)
{
    memset(p, 0, sizeof(*p));
    p->cb = cb;
    p->cb_ctx = ctx;
    p->sample_rate = MUSE_TTS_DEFAULT_RATE;
    p->channels = 1;
}

bool muse_tts_parser_feed(muse_tts_parser_t *p, const uint8_t *data, size_t len)
{
    if (!p || p->aborted) {
        return false;
    }
    for (size_t i = 0; i < len; i++) {
        uint8_t c = data[i];
        switch (p->state) {
        case J_SCAN:
            if (c == '"') {
                p->esc = false;
                if (p->expect_val) {
                    if (p->inline_depth && p->depth == p->inline_depth && p->cur_key == KEY_MIME) {
                        p->mime_len = 0;
                        p->state = J_STR_MIME;
                    } else if (p->inline_depth && p->depth == p->inline_depth && p->cur_key == KEY_DATA) {
                        p->b64_n = 0;
                        p->wav_state = WAV_PROBE;
                        p->wav_pos = 0;
                        p->wav_skip = 0;
                        p->state = J_STR_DATA;
                    } else if (p->error_depth && p->depth == p->error_depth && p->cur_key == KEY_ERR_STATUS) {
                        p->err_len = 0;
                        p->state = J_STR_ERR_STATUS;
                    } else {
                        p->state = J_STR_SKIP;
                    }
                    p->expect_val = false;
                    p->cur_key = KEY_NONE;
                    p->expect_inline_obj = false;
                    p->expect_error_obj = false;
                } else {
                    p->key_len = 0;
                    p->key_overflow = false;
                    p->state = J_STR_KEY;
                }
            } else if (c == '{') {
                p->depth++;
                if (p->expect_inline_obj && !p->inline_depth) {
                    p->inline_depth = p->depth;
                }
                if (p->expect_error_obj && !p->error_depth) {
                    p->error_depth = p->depth;
                }
                p->expect_inline_obj = false;
                p->expect_error_obj = false;
                p->expect_val = false;
                p->cur_key = KEY_NONE;
                p->key_len = 0;
            } else if (c == '}') {
                if (p->depth > 0) {
                    if (p->depth == p->inline_depth) p->inline_depth = 0;
                    if (p->depth == p->error_depth) p->error_depth = 0;
                    p->depth--;
                }
                p->expect_val = false;
                p->cur_key = KEY_NONE;
                p->expect_inline_obj = false;
                p->expect_error_obj = false;
                p->key_len = 0;
            } else if (c == '[') {
                p->expect_val = false;
                p->cur_key = KEY_NONE;
                p->expect_inline_obj = false;
                p->expect_error_obj = false;
                p->key_len = 0;
            } else if (c == ',' || c == ']') {
                p->expect_val = false;
                p->cur_key = KEY_NONE;
                p->expect_inline_obj = false;
                p->expect_error_obj = false;
                p->key_len = 0;
            } else if (c == ':') {
                p->expect_val = true;
                p->cur_key = KEY_NONE;
                p->expect_inline_obj = false;
                p->expect_error_obj = false;
                if (!p->key_overflow && p->key_len > 0) {
                    p->key_buf[p->key_len] = '\0';
                    if (strcmp(p->key_buf, "inlineData") == 0) {
                        p->expect_inline_obj = true;
                    } else if (strcmp(p->key_buf, "error") == 0) {
                        p->expect_error_obj = true;
                    } else if (p->inline_depth && p->depth == p->inline_depth) {
                        if (strcmp(p->key_buf, "mimeType") == 0) {
                            p->cur_key = KEY_MIME;
                        } else if (strcmp(p->key_buf, "data") == 0) {
                            p->cur_key = KEY_DATA;
                        }
                    } else if (p->error_depth && p->depth == p->error_depth) {
                        if (strcmp(p->key_buf, "status") == 0) {
                            p->cur_key = KEY_ERR_STATUS;
                        }
                    }
                }
                p->key_len = 0;
            }
            break;

        case J_STR_KEY:
            if (p->esc) {
                p->esc = false;
                if ((size_t)p->key_len + 1u < sizeof(p->key_buf)) {
                    p->key_buf[p->key_len++] = (char)c;
                } else {
                    p->key_overflow = true;
                }
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->state = J_SCAN;
            } else if ((size_t)p->key_len + 1u < sizeof(p->key_buf)) {
                p->key_buf[p->key_len++] = (char)c;
            } else {
                p->key_overflow = true;
            }
            break;

        case J_STR_MIME:
            if (p->esc) {
                p->esc = false;
                if ((size_t)p->mime_len + 1u < sizeof(p->mime_buf)) {
                    p->mime_buf[p->mime_len++] = (char)c;
                }
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                parse_mime_type(p);
                p->state = J_SCAN;
            } else if ((size_t)p->mime_len + 1u < sizeof(p->mime_buf)) {
                p->mime_buf[p->mime_len++] = (char)c;
            }
            break;

        case J_STR_DATA:
            if (p->esc) {
                p->esc = false;
                if (c == '/' && !feed_b64_char(p, '/')) {
                    return false;
                }
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->state = J_SCAN;
                if (!finish_data_field(p)) {
                    return false;
                }
            } else {
                if (!feed_b64_char(p, c)) {
                    return false;
                }
            }
            break;

        case J_STR_ERR_STATUS:
            if (p->esc) {
                p->esc = false;
                if ((size_t)p->err_len + 1u < sizeof(p->err_status)) {
                    p->err_status[p->err_len++] = (char)c;
                }
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->err_status[p->err_len] = '\0';
                p->state = J_SCAN;
            } else if ((size_t)p->err_len + 1u < sizeof(p->err_status)) {
                p->err_status[p->err_len++] = (char)c;
            }
            break;

        case J_STR_SKIP:
            if (p->esc) {
                p->esc = false;
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->state = J_SCAN;
            }
            break;
        }
    }
    return true;
}

bool muse_tts_parser_finish(muse_tts_parser_t *p)
{
    if (!p || p->aborted) {
        return false;
    }
    return flush_pcm(p);
}
