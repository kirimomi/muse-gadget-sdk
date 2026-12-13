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
    J_SSE_SKIP_LINE,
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

static bool append_json_escaped_n(char *out, size_t cap, size_t *pos, const char *s, size_t n)
{
    static const char hex[] = "0123456789abcdef";
    for (size_t i = 0; i < n; i++) {
        unsigned char c = (unsigned char)s[i];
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

size_t muse_tts_build_request_n(const char *text, size_t text_len, const char *voice, char *out, size_t cap)
{
    if (!text || !text_len || !out || cap < 64) {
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
    if (!append_json_escaped_n(out, cap, &pos, text, text_len)) return 0;
    if (voice && voice[0]) {
        if (!append_raw(out, cap, &pos, mid_voice, sizeof(mid_voice) - 1)) return 0;
        if (!append_json_escaped_n(out, cap, &pos, voice, strlen(voice))) return 0;
        if (!append_raw(out, cap, &pos, tail_voice, sizeof(tail_voice) - 1)) return 0;
    } else {
        if (!append_raw(out, cap, &pos, tail_novoice, sizeof(tail_novoice) - 1)) return 0;
    }
    return pos;
}

size_t muse_tts_build_request(const char *text, const char *voice, char *out, size_t cap)
{
    if (!text || !text[0]) {
        return 0;
    }
    return muse_tts_build_request_n(text, strlen(text), voice, out, cap);
}

/* ---- Sentence/clause chunker ---- */

static uint32_t utf8_decode(const char *s, size_t rem, size_t *step)
{
    unsigned char b0 = (unsigned char)s[0];
    if (b0 < 0x80) {
        *step = 1;
        return b0;
    }
    if ((b0 & 0xe0) == 0xc0 && rem >= 2) {
        unsigned char b1 = (unsigned char)s[1];
        if ((b1 & 0xc0) == 0x80) {
            uint32_t cp = ((uint32_t)(b0 & 0x1f) << 6) | (b1 & 0x3f);
            if (cp >= 0x80) {
                *step = 2;
                return cp;
            }
        }
    } else if ((b0 & 0xf0) == 0xe0 && rem >= 3) {
        unsigned char b1 = (unsigned char)s[1];
        unsigned char b2 = (unsigned char)s[2];
        if ((b1 & 0xc0) == 0x80 && (b2 & 0xc0) == 0x80) {
            uint32_t cp = ((uint32_t)(b0 & 0x0f) << 12) | ((uint32_t)(b1 & 0x3f) << 6) | (b2 & 0x3f);
            if (cp >= 0x800 && !(cp >= 0xd800 && cp <= 0xdfff)) {
                *step = 3;
                return cp;
            }
        }
    } else if ((b0 & 0xf8) == 0xf0 && rem >= 4) {
        unsigned char b1 = (unsigned char)s[1];
        unsigned char b2 = (unsigned char)s[2];
        unsigned char b3 = (unsigned char)s[3];
        if ((b1 & 0xc0) == 0x80 && (b2 & 0xc0) == 0x80 && (b3 & 0xc0) == 0x80) {
            uint32_t cp = ((uint32_t)(b0 & 0x07) << 18) | ((uint32_t)(b1 & 0x3f) << 12) |
                          ((uint32_t)(b2 & 0x3f) << 6) | (b3 & 0x3f);
            if (cp >= 0x10000 && cp <= 0x10ffff) {
                *step = 4;
                return cp;
            }
        }
    }
    *step = 1;
    return 0xfffd;
}

static bool is_ws_cp(uint32_t cp)
{
    return cp == ' ' || cp == '\t' || cp == '\r' || cp == '\n' || cp == 0x3000;
}

static bool is_open_bracket_cp(uint32_t cp)
{
    return cp == 0x300c || cp == 0x300e || cp == 0xff08 || cp == '(';
}

static bool is_close_bracket_cp(uint32_t cp)
{
    return cp == 0x300d || cp == 0x300f || cp == 0xff09 || cp == ')';
}

static bool is_trailing_closer_cp(uint32_t cp)
{
    return is_close_bracket_cp(cp) || cp == 0x3011 || cp == 0x300b || cp == 0x3009 ||
           cp == 0x3015 || cp == 0xff5d || cp == 0x201d || cp == 0x2019 ||
           cp == ']' || cp == '}' || cp == '"' || cp == '\'';
}

static bool is_digit_cp(uint32_t cp)
{
    return (cp >= '0' && cp <= '9') || (cp >= 0xff10 && cp <= 0xff19);
}

static bool is_list_marker_dot(const char *text, size_t line_start, size_t dot_pos)
{
    size_t i = line_start;
    while (i < dot_pos && (text[i] == ' ' || text[i] == '\t' || text[i] == '-' || text[i] == '*')) {
        i++;
    }
    size_t digits = 0;
    while (i < dot_pos && text[i] >= '0' && text[i] <= '9') {
        i++;
        digits++;
    }
    return i == dot_pos && digits >= 1 && digits <= 3;
}

static bool is_raw_terminator_cp(uint32_t cp)
{
    return cp == 0x3002 || cp == 0xff01 || cp == 0xff1f || cp == 0xff0e ||
           cp == '!' || cp == '?' || cp == '.';
}

static bool is_sentence_punct(const char *text, size_t len, size_t pos, size_t step,
                              uint32_t cp, size_t line_start)
{
    if (cp == 0x3002 || cp == 0xff01 || cp == 0xff1f || cp == '!' || cp == '?') {
        return true;
    }
    if (cp == 0xff0e) {
        bool prev_d = pos > line_start && (unsigned char)text[pos - 1] >= '0' && (unsigned char)text[pos - 1] <= '9';
        if (pos >= 3 && (unsigned char)text[pos - 3] == 0xef && (unsigned char)text[pos - 2] == 0xbc &&
            (unsigned char)text[pos - 1] >= 0x90 && (unsigned char)text[pos - 1] <= 0x99) {
            prev_d = true;
        }
        if (prev_d && pos + step < len) {
            size_t ns = 0;
            if (is_digit_cp(utf8_decode(text + pos + step, len - (pos + step), &ns))) {
                return false;
            }
        }
        return true;
    }
    if (cp == '.') {
        if (is_list_marker_dot(text, line_start, pos)) {
            return false;
        }
        size_t after = pos + step;
        while (after < len && text[after] == '.') {
            after++;
        }
        if (after >= len) {
            return true;
        }
        size_t ns = 0;
        uint32_t ncp = utf8_decode(text + after, len - after, &ns);
        return is_ws_cp(ncp) || is_trailing_closer_cp(ncp) || ncp >= 0x80;
    }
    return false;
}

static bool is_clause_punct(const char *text, size_t len, size_t pos, size_t step, uint32_t cp)
{
    if (cp == 0x3001 || cp == 0xff0c || cp == 0xff1b || cp == ';' ||
        cp == 0xff1a || cp == ':' || cp == 0x30fb ||
        cp == ' ' || cp == '\t' || cp == 0x3000) {
        return true;
    }
    if (cp == ',') {
        if (pos > 0 && pos + step < len &&
            text[pos - 1] >= '0' && text[pos - 1] <= '9' &&
            text[pos + step] >= '0' && text[pos + step] <= '9') {
            return false;
        }
        return true;
    }
    return false;
}

static size_t skip_ws(const char *text, size_t len, size_t pos)
{
    while (pos < len) {
        size_t step = 0;
        uint32_t cp = utf8_decode(text + pos, len - pos, &step);
        if (!is_ws_cp(cp)) {
            break;
        }
        pos += step;
    }
    return pos;
}

static size_t trim_end(const char *text, size_t start, size_t end)
{
    while (end > start) {
        unsigned char c = (unsigned char)text[end - 1];
        if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
            end--;
        } else if (end - start >= 3 &&
                   (unsigned char)text[end - 3] == 0xe3 &&
                   (unsigned char)text[end - 2] == 0x80 &&
                   (unsigned char)text[end - 1] == 0x80) {
            end -= 3;
        } else {
            break;
        }
    }
    return end;
}

static size_t count_rem_chars(const char *text, size_t from, size_t len, size_t limit)
{
    size_t pos = skip_ws(text, len, from);
    size_t end = trim_end(text, pos, len);
    size_t count = 0;
    while (pos < end && count < limit) {
        size_t step = 0;
        uint32_t cp = utf8_decode(text + pos, end - pos, &step);
        pos += step;
        if (cp != '\r' && cp != '\n') {
            count++;
        }
    }
    return count;
}

static size_t consume_sentence_tail(const char *text, size_t len, size_t pos,
                                    size_t *chars_added, int *depth)
{
    while (pos < len) {
        size_t step = 0;
        uint32_t cp = utf8_decode(text + pos, len - pos, &step);
        if (is_raw_terminator_cp(cp)) {
            pos += step;
            (*chars_added)++;
        } else if (is_trailing_closer_cp(cp)) {
            if (is_close_bracket_cp(cp) && *depth > 0) {
                (*depth)--;
            }
            pos += step;
            (*chars_added)++;
        } else {
            break;
        }
    }
    return pos;
}

bool muse_tts_next_chunk(const char *text, size_t len, size_t *cursor, bool first, muse_tts_chunk_t *out)
{
    if (!text || !cursor || !out || *cursor >= len) {
        return false;
    }
    size_t start = skip_ws(text, len, *cursor);
    if (start >= len) {
        *cursor = len;
        return false;
    }

    const size_t min_chars = first ? MUSE_TTS_SPLIT_FIRST_MIN : MUSE_TTS_SPLIT_REST_MIN;
    const size_t max_chars = first ? MUSE_TTS_SPLIT_FIRST_MAX : MUSE_TTS_SPLIT_REST_MAX;
    const size_t tail_min = MUSE_TTS_SPLIT_TAIL_MIN;

    size_t pos = start;
    size_t line_start = start;
    size_t chars = 0;
    int depth = 0;

    size_t best_sent_end = 0;
    size_t best_clause_end = 0;
    size_t any_clause_end = 0;
    size_t hard_end = 0;
    size_t chosen_end = 0;

    while (pos < len) {
        size_t step = 0;
        uint32_t cp = utf8_decode(text + pos, len - pos, &step);

        if (cp == '\r' || cp == '\n') {
            size_t brk_end = trim_end(text, start, pos);
            /* Advance past consecutive line breaks. */
            while (pos < len && (text[pos] == '\r' || text[pos] == '\n')) {
                pos++;
            }
            line_start = pos;
            depth = 0;
            if (brk_end > start) {
                if (chars >= MUSE_TTS_SPLIT_FIRST_MIN && chars <= max_chars) {
                    best_sent_end = brk_end;
                }
                if (chars >= min_chars && chars <= max_chars) {
                    size_t rem = count_rem_chars(text, pos, len, tail_min + 1);
                    if (rem == 0 || rem >= tail_min || chars + rem > max_chars) {
                        chosen_end = brk_end;
                        break;
                    }
                }
            }
            continue;
        }

        if (chars >= max_chars) {
            hard_end = pos;
            /* If this char finishes the sentence right at the limit, keep it attached
             * rather than splitting earlier at a clause break or leaving orphan punctuation. */
            if (is_sentence_punct(text, len, pos, step, cp, line_start)) {
                size_t extra = 0;
                int tmp_depth = depth;
                chosen_end = consume_sentence_tail(text, len, pos + step, &extra, &tmp_depth);
            }
            break;
        }

        bool was_nested = depth > 0;
        if (is_open_bracket_cp(cp)) {
            depth++;
        } else if (is_close_bracket_cp(cp) && depth > 0) {
            depth--;
        }

        size_t next_pos = pos + step;
        chars++;

        if (is_sentence_punct(text, len, pos, step, cp, line_start)) {
            size_t added = 0;
            next_pos = consume_sentence_tail(text, len, next_pos, &added, &depth);
            chars += added;
            if (chars >= MUSE_TTS_SPLIT_FIRST_MIN) {
                best_sent_end = next_pos;
            }
            if (!was_nested && chars >= min_chars) {
                size_t rem = count_rem_chars(text, next_pos, len, tail_min + 1);
                if (rem == 0 || rem >= tail_min || chars + rem > max_chars) {
                    chosen_end = next_pos;
                    break;
                }
            }
            pos = next_pos;
            continue;
        }

        if (!was_nested && is_clause_punct(text, len, pos, step, cp)) {
            if (chars >= min_chars) {
                best_clause_end = next_pos;
            }
            if (chars >= MUSE_TTS_SPLIT_FIRST_MIN) {
                any_clause_end = next_pos;
            }
        }

        pos = next_pos;
    }

    if (!chosen_end) {
        if (pos >= len) {
            chosen_end = trim_end(text, start, len);
        } else if (best_sent_end) {
            chosen_end = best_sent_end;
        } else if (best_clause_end) {
            chosen_end = best_clause_end;
        } else if (any_clause_end) {
            chosen_end = any_clause_end;
        } else {
            chosen_end = hard_end ? hard_end : pos;
        }
    }

    size_t trimmed = trim_end(text, start, chosen_end);
    if (trimmed <= start) {
        /* Defensive: ensure forward progress on pathological whitespace inputs. */
        *cursor = len;
        return false;
    }

    out->start = start;
    out->len = trimmed - start;
    *cursor = skip_ws(text, len, chosen_end);
    return true;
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
    p->sse_line_start = true;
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
        case J_SSE_SKIP_LINE:
            if (c == '\n' || c == '\r') {
                p->state = J_SCAN;
                p->sse_line_start = true;
            }
            break;

        case J_SCAN:
            if (p->depth == 0) {
                if (c == '\n' || c == '\r') {
                    p->sse_line_start = true;
                    break;
                }
                if (p->sse_line_start) {
                    if (c == ':' || c == 'e' || c == 'i' || c == 'r') {
                        p->sse_line_start = false;
                        p->state = J_SSE_SKIP_LINE;
                        break;
                    }
                    if (c != ' ' && c != '\t') {
                        p->sse_line_start = false;
                    }
                }
            }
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
                    if (p->depth == p->error_depth) {
                        p->error_depth = 0;
                        p->has_error = true;
                    }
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
                    } else if (p->depth == 1 && strcmp(p->key_buf, "error") == 0) {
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
                p->has_error = true;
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

/* ---- Cartesia Sonic WebSocket TTS helpers ---- */

static const muse_tts_cartesia_voice_t CARTESIA_VOICES[] = {
    { "Aiko",   "Aiko (Female)",   "498e7f37-7fa3-4e2c-b8e2-8b6e9276f956" },
    { "Yuzuki", "Yuzuki (Female)", "cb21b4af-0e46-44f7-9128-51be7f898311" },
    { "Sakura", "Sakura (Female)", "579dc63a-1c19-4512-866a-1295dff18f0f" },
    { "Yuto",   "Yuto (Male)",     "7ca2afba-a719-4f06-9af2-ea2b8e3cf14c" },
    { "Naoki",  "Naoki (Male)",    "aa3ccc4a-cfd8-405c-acf5-1873a527b006" },
};

static bool ascii_ieq(const char *a, const char *b)
{
    while (*a && *b) {
        if (tolower((unsigned char)*a) != tolower((unsigned char)*b)) {
            return false;
        }
        a++;
        b++;
    }
    return *a == '\0' && *b == '\0';
}

size_t muse_tts_cartesia_voice_count(void)
{
    return sizeof(CARTESIA_VOICES) / sizeof(CARTESIA_VOICES[0]);
}

const muse_tts_cartesia_voice_t *muse_tts_cartesia_voice_at(size_t idx)
{
    if (idx >= muse_tts_cartesia_voice_count()) {
        return NULL;
    }
    return &CARTESIA_VOICES[idx];
}

const char *muse_tts_cartesia_resolve_voice(const char *voice)
{
    if (!voice || !voice[0]) {
        return CARTESIA_VOICES[0].id;
    }
    for (size_t i = 0; i < muse_tts_cartesia_voice_count(); i++) {
        if (ascii_ieq(voice, CARTESIA_VOICES[i].name) || ascii_ieq(voice, CARTESIA_VOICES[i].id)) {
            return CARTESIA_VOICES[i].id;
        }
    }
    return voice;
}

const char *muse_tts_cartesia_voice_display(const char *voice)
{
    if (!voice || !voice[0]) {
        return CARTESIA_VOICES[0].name;
    }
    for (size_t i = 0; i < muse_tts_cartesia_voice_count(); i++) {
        if (ascii_ieq(voice, CARTESIA_VOICES[i].name) || ascii_ieq(voice, CARTESIA_VOICES[i].id)) {
            return CARTESIA_VOICES[i].name;
        }
    }
    return voice;
}

void muse_tts_b64_encode_16(const uint8_t in[16], char out[25])
{
    static const char tbl[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    size_t o = 0;
    for (size_t i = 0; i < 15; i += 3) {
        uint32_t v = ((uint32_t)in[i] << 16) | ((uint32_t)in[i + 1] << 8) | in[i + 2];
        out[o++] = tbl[(v >> 18) & 0x3f];
        out[o++] = tbl[(v >> 12) & 0x3f];
        out[o++] = tbl[(v >> 6) & 0x3f];
        out[o++] = tbl[v & 0x3f];
    }
    uint32_t last = (uint32_t)in[15] << 16;
    out[o++] = tbl[(last >> 18) & 0x3f];
    out[o++] = tbl[(last >> 12) & 0x3f];
    out[o++] = '=';
    out[o++] = '=';
    out[o] = '\0';
}

size_t muse_tts_cartesia_build_ws_upgrade(const char *api_key, const char *ws_key_b64,
                                          char *out, size_t cap)
{
    if (!api_key || !api_key[0] || !ws_key_b64 || !ws_key_b64[0] || !out || cap < 128) {
        return 0;
    }
    if (!muse_tts_validate_key(api_key, 128) || !muse_tts_validate_key(ws_key_b64, 64)) {
        return 0;
    }
    int n = snprintf(out, cap,
                     "GET " MUSE_CARTESIA_WS_PATH "?cartesia_version=" MUSE_CARTESIA_API_VERSION " HTTP/1.1\r\n"
                     "Host: " MUSE_CARTESIA_HOST "\r\n"
                     "Upgrade: websocket\r\n"
                     "Connection: Upgrade\r\n"
                     "Sec-WebSocket-Version: 13\r\n"
                     "Sec-WebSocket-Key: %s\r\n"
                     "X-API-Key: %s\r\n"
                     "Cartesia-Version: " MUSE_CARTESIA_API_VERSION "\r\n"
                     "\r\n",
                     ws_key_b64, api_key);
    return (n > 0 && (size_t)n < cap) ? (size_t)n : 0;
}

int muse_tts_ws_parse_status(const char *hdr, size_t len)
{
    if (!hdr || len < 12 || memcmp(hdr, "HTTP/", 5) != 0) {
        return 0;
    }
    size_t i = 5;
    while (i < len && hdr[i] != ' ' && hdr[i] != '\r' && hdr[i] != '\n') {
        i++;
    }
    if (i + 4 > len || hdr[i] != ' ') {
        return 0;
    }
    const char *c = hdr + i + 1;
    if (c[0] < '0' || c[0] > '9' || c[1] < '0' || c[1] > '9' || c[2] < '0' || c[2] > '9') {
        return 0;
    }
    return (c[0] - '0') * 100 + (c[1] - '0') * 10 + (c[2] - '0');
}

size_t muse_tts_cartesia_build_request_n(const char *text, size_t text_len,
                                         const char *model, const char *voice,
                                         const char *language, const char *context_id,
                                         bool cont, char *out, size_t cap)
{
    if (!text || !text_len || !out || cap < 128) {
        return 0;
    }
    const char *m = (model && model[0]) ? model : MUSE_CARTESIA_DEFAULT_MODEL;
    if (!muse_tts_validate_ident(m, 63)) {
        return 0;
    }
    if (voice && voice[0] && !muse_tts_validate_ident(voice, 63)) {
        return 0;
    }
    const char *voice_id = muse_tts_cartesia_resolve_voice(voice);
    if (!voice_id || !voice_id[0] || !muse_tts_validate_ident(voice_id, 63)) {
        return 0;
    }
    if (language && language[0] && !muse_tts_validate_ident(language, 15)) {
        return 0;
    }
    if (!context_id || !context_id[0] || !muse_tts_validate_ident(context_id, 63)) {
        return 0;
    }

#define APPEND_LIT(lit) do { \
    if (!append_raw(out, cap, &pos, (lit), sizeof(lit) - 1)) return 0; \
} while (0)

    size_t pos = 0;
    APPEND_LIT("{\"model_id\":\"");
    if (!append_json_escaped_n(out, cap, &pos, m, strlen(m))) return 0;
    APPEND_LIT("\",\"transcript\":\"");
    if (!append_json_escaped_n(out, cap, &pos, text, text_len)) return 0;
    APPEND_LIT("\",\"voice\":{\"mode\":\"id\",\"id\":\"");
    if (!append_json_escaped_n(out, cap, &pos, voice_id, strlen(voice_id))) return 0;
    APPEND_LIT("\"},\"output_format\":{\"container\":\"raw\",\"encoding\":\"pcm_s16le\",\"sample_rate\":16000}");
    if (language && language[0]) {
        APPEND_LIT(",\"language\":\"");
        if (!append_json_escaped_n(out, cap, &pos, language, strlen(language))) return 0;
        APPEND_LIT("\"");
    }
    APPEND_LIT(",\"context_id\":\"");
    if (!append_json_escaped_n(out, cap, &pos, context_id, strlen(context_id))) return 0;
    if (cont) {
        APPEND_LIT("\",\"continue\":true}");
    } else {
        APPEND_LIT("\",\"continue\":false}");
    }
#undef APPEND_LIT
    return pos;
}

size_t muse_tts_cartesia_build_cancel(const char *context_id, char *out, size_t cap)
{
    if (!context_id || !context_id[0] || !out || cap < 32 || !muse_tts_validate_ident(context_id, 63)) {
        return 0;
    }
    int n = snprintf(out, cap, "{\"context_id\":\"%s\",\"cancel\":true}", context_id);
    return (n > 0 && (size_t)n < cap) ? (size_t)n : 0;
}

/* ---- Streaming Cartesia JSON/base64/PCM16 parser ---- */

enum {
    CJ_SCAN = 0,
    CJ_STR_KEY,
    CJ_STR_TYPE,
    CJ_STR_DATA,
    CJ_STR_CTX,
    CJ_STR_ERR,
    CJ_STR_SKIP,
    CJ_PRIM,
};

enum {
    CKEY_NONE = 0,
    CKEY_TYPE,
    CKEY_DATA,
    CKEY_DONE,
    CKEY_STATUS_CODE,
    CKEY_CTX,
    CKEY_ERR,
    CKEY_ERR_LOW,   /* title / error_code: used only if no error/message set yet */
};

static bool cartesia_flush_pcm(muse_tts_cartesia_parser_t *p)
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

static bool cartesia_push_byte(muse_tts_cartesia_parser_t *p, uint8_t b)
{
    if (!p->has_odd_byte) {
        p->odd_byte = b;
        p->has_odd_byte = true;
        return true;
    }
    int16_t s = (int16_t)((uint16_t)p->odd_byte | ((uint16_t)b << 8));
    p->has_odd_byte = false;
    p->pcm_buf[p->pcm_len++] = s;
    if (p->pcm_len == MUSE_TTS_PCM_BATCH) {
        return cartesia_flush_pcm(p);
    }
    return true;
}

static bool cartesia_feed_b64_char(muse_tts_cartesia_parser_t *p, uint8_t c)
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
    if (!cartesia_push_byte(p, (uint8_t)((v0 << 2) | (v1 >> 4)))) {
        return false;
    }
    if (p->b64_q[2] != '=') {
        int v2 = b64_val(p->b64_q[2]);
        if (v2 >= 0) {
            if (!cartesia_push_byte(p, (uint8_t)(((v1 & 0x0f) << 4) | (v2 >> 2)))) {
                return false;
            }
            if (p->b64_q[3] != '=') {
                int v3 = b64_val(p->b64_q[3]);
                if (v3 >= 0) {
                    if (!cartesia_push_byte(p, (uint8_t)(((v2 & 0x03) << 6) | v3))) {
                        return false;
                    }
                }
            }
        }
    }
    return true;
}

static bool cartesia_finish_data(muse_tts_cartesia_parser_t *p)
{
    if (p->b64_n >= 2) {
        while (p->b64_n < 4) {
            p->b64_q[p->b64_n++] = '=';
        }
        p->b64_n = 3;
        if (!cartesia_feed_b64_char(p, '=')) {
            return false;
        }
    }
    p->b64_n = 0;
    return cartesia_flush_pcm(p);
}

static void cartesia_finish_prim(muse_tts_cartesia_parser_t *p)
{
    p->val_buf[p->val_len] = '\0';
    if (p->cur_key == CKEY_DONE) {
        if (strcmp(p->val_buf, "true") == 0) {
            p->msg_done = true;
        } else if (strcmp(p->val_buf, "false") == 0) {
            p->msg_done = false;
        }
    } else if (p->cur_key == CKEY_STATUS_CODE && isdigit((unsigned char)p->val_buf[0])) {
        p->status_code = (int)strtol(p->val_buf, NULL, 10);
    }
    p->val_len = 0;
    p->expect_val = false;
    p->cur_key = CKEY_NONE;
    p->state = CJ_SCAN;
}

void muse_tts_cartesia_parser_init(muse_tts_cartesia_parser_t *p, muse_tts_pcm_cb_t cb, void *ctx)
{
    memset(p, 0, sizeof(*p));
    p->cb = cb;
    p->cb_ctx = ctx;
    p->sample_rate = MUSE_CARTESIA_SAMPLE_RATE;
}

void muse_tts_cartesia_parser_begin_msg(muse_tts_cartesia_parser_t *p)
{
    if (!p) {
        return;
    }
    p->state = CJ_SCAN;
    p->esc = false;
    p->expect_val = false;
    p->cur_key = CKEY_NONE;
    p->depth = 0;
    p->key_len = 0;
    p->key_overflow = false;
    p->val_len = 0;
    p->msg_type = MUSE_CARTESIA_MSG_NONE;
    p->msg_done = false;
    p->status_code = 0;
    p->context_id[0] = '\0';
    p->err_msg[0] = '\0';
    p->b64_n = 0;
}

bool muse_tts_cartesia_parser_feed(muse_tts_cartesia_parser_t *p, const uint8_t *data, size_t len)
{
    if (!p || p->aborted) {
        return false;
    }
    for (size_t i = 0; i < len; i++) {
        uint8_t c = data[i];
    rescan:
        switch (p->state) {
        case CJ_SCAN:
            if (c == '"') {
                p->esc = false;
                if (p->expect_val) {
                    if (p->depth == 1 && p->cur_key == CKEY_TYPE) {
                        p->val_len = 0;
                        p->state = CJ_STR_TYPE;
                    } else if (p->depth == 1 && p->cur_key == CKEY_DATA &&
                               p->msg_type != MUSE_CARTESIA_MSG_ERROR) {
                        p->b64_n = 0;
                        p->state = CJ_STR_DATA;
                    } else if (p->depth == 1 && p->cur_key == CKEY_CTX) {
                        p->val_len = 0;
                        p->state = CJ_STR_CTX;
                    } else if (p->depth == 1 &&
                               (p->cur_key == CKEY_ERR || (p->cur_key == CKEY_ERR_LOW && !p->err_msg[0]))) {
                        p->val_len = 0;
                        p->state = CJ_STR_ERR;
                    } else {
                        p->state = CJ_STR_SKIP;
                    }
                    p->expect_val = false;
                    p->cur_key = CKEY_NONE;
                } else {
                    p->key_len = 0;
                    p->key_overflow = false;
                    p->state = CJ_STR_KEY;
                }
            } else if (c == '{') {
                p->depth++;
                p->expect_val = false;
                p->cur_key = CKEY_NONE;
                p->key_len = 0;
            } else if (c == '}') {
                if (p->depth > 0) {
                    p->depth--;
                }
                p->expect_val = false;
                p->cur_key = CKEY_NONE;
                p->key_len = 0;
            } else if (c == '[' || c == ']' || c == ',') {
                p->expect_val = false;
                p->cur_key = CKEY_NONE;
                p->key_len = 0;
            } else if (c == ':') {
                p->expect_val = true;
                p->cur_key = CKEY_NONE;
                if (p->depth == 1 && !p->key_overflow && p->key_len > 0) {
                    p->key_buf[p->key_len] = '\0';
                    if (strcmp(p->key_buf, "type") == 0) {
                        p->cur_key = CKEY_TYPE;
                    } else if (strcmp(p->key_buf, "data") == 0) {
                        p->cur_key = CKEY_DATA;
                    } else if (strcmp(p->key_buf, "done") == 0) {
                        p->cur_key = CKEY_DONE;
                    } else if (strcmp(p->key_buf, "status_code") == 0) {
                        p->cur_key = CKEY_STATUS_CODE;
                    } else if (strcmp(p->key_buf, "context_id") == 0) {
                        p->cur_key = CKEY_CTX;
                    } else if (strcmp(p->key_buf, "error") == 0 || strcmp(p->key_buf, "message") == 0) {
                        p->cur_key = CKEY_ERR;
                    } else if (strcmp(p->key_buf, "error_code") == 0 || strcmp(p->key_buf, "title") == 0) {
                        p->cur_key = CKEY_ERR_LOW;
                    }
                }
                p->key_len = 0;
            } else if (p->expect_val && p->depth == 1 &&
                       (p->cur_key == CKEY_DONE || p->cur_key == CKEY_STATUS_CODE) &&
                       c != ' ' && c != '\t' && c != '\r' && c != '\n') {
                p->val_len = 0;
                if ((size_t)p->val_len + 1u < sizeof(p->val_buf)) {
                    p->val_buf[p->val_len++] = (char)c;
                }
                p->state = CJ_PRIM;
            }
            break;

        case CJ_PRIM:
            if (c == ',' || c == '}' || c == ']' || c == ' ' || c == '\t' || c == '\r' || c == '\n') {
                cartesia_finish_prim(p);
                goto rescan;
            }
            if ((size_t)p->val_len + 1u < sizeof(p->val_buf)) {
                p->val_buf[p->val_len++] = (char)c;
            }
            break;

        case CJ_STR_KEY:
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
                p->state = CJ_SCAN;
            } else if ((size_t)p->key_len + 1u < sizeof(p->key_buf)) {
                p->key_buf[p->key_len++] = (char)c;
            } else {
                p->key_overflow = true;
            }
            break;

        case CJ_STR_TYPE:
            if (p->esc) {
                p->esc = false;
                if ((size_t)p->val_len + 1u < sizeof(p->val_buf)) {
                    p->val_buf[p->val_len++] = (char)c;
                }
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->val_buf[p->val_len] = '\0';
                if (strcmp(p->val_buf, "chunk") == 0) {
                    p->msg_type = MUSE_CARTESIA_MSG_CHUNK;
                } else if (strcmp(p->val_buf, "done") == 0) {
                    p->msg_type = MUSE_CARTESIA_MSG_DONE;
                } else if (strcmp(p->val_buf, "error") == 0) {
                    p->msg_type = MUSE_CARTESIA_MSG_ERROR;
                } else {
                    p->msg_type = MUSE_CARTESIA_MSG_OTHER;
                }
                p->state = CJ_SCAN;
            } else if ((size_t)p->val_len + 1u < sizeof(p->val_buf)) {
                p->val_buf[p->val_len++] = (char)c;
            }
            break;

        case CJ_STR_DATA:
            if (p->esc) {
                p->esc = false;
                if (c == '/' && !cartesia_feed_b64_char(p, '/')) {
                    return false;
                }
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->state = CJ_SCAN;
                if (!cartesia_finish_data(p)) {
                    return false;
                }
            } else {
                if (!cartesia_feed_b64_char(p, c)) {
                    return false;
                }
            }
            break;

        case CJ_STR_CTX:
            if (p->esc) {
                p->esc = false;
                if ((size_t)p->val_len + 1u < sizeof(p->context_id)) {
                    p->context_id[p->val_len++] = (char)c;
                }
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->context_id[p->val_len] = '\0';
                p->state = CJ_SCAN;
            } else if ((size_t)p->val_len + 1u < sizeof(p->context_id)) {
                p->context_id[p->val_len++] = (char)c;
            }
            break;

        case CJ_STR_ERR:
            if (p->esc) {
                p->esc = false;
                if ((size_t)p->val_len + 1u < sizeof(p->err_msg)) {
                    p->err_msg[p->val_len++] = (char)c;
                }
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->err_msg[p->val_len] = '\0';
                p->state = CJ_SCAN;
            } else if ((size_t)p->val_len + 1u < sizeof(p->err_msg)) {
                p->err_msg[p->val_len++] = (char)c;
            }
            break;

        case CJ_STR_SKIP:
            if (p->esc) {
                p->esc = false;
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->state = CJ_SCAN;
            }
            break;
        }
    }
    return true;
}

bool muse_tts_cartesia_parser_end_msg(muse_tts_cartesia_parser_t *p)
{
    if (!p || p->aborted) {
        return false;
    }
    if (p->state == CJ_PRIM) {
        cartesia_finish_prim(p);
    }
    return cartesia_flush_pcm(p);
}

/* ---- ElevenLabs Flash WebSocket TTS helpers ---- */

/*
 * Verified ElevenLabs voice presets (20-char voice IDs):
 *   - Morioki, Otani, Ishibashi: native Japanese voices from ElevenLabs Voice
 *     Library (API access requires a paid ElevenLabs plan; Free tier returns 402).
 *   - Sarah, George: official built-in multilingual voices usable on all plans
 *     including the Free tier (speak Japanese via eleven_flash_v2_5 + language_code=ja).
 */
static const muse_tts_elevenlabs_voice_t ELEVENLABS_VOICES[] = {
    { "Morioki",   "Morioki (Female)",     "8EkOjt4xTPGMclNlh1pk" },
    { "Otani",     "Otani (Male)",         "3JDquces8E8bkmvbh6Bc" },
    { "Ishibashi", "Ishibashi (Male)",     "j210dv0vWm7fCknyQpbA" },
    { "Sarah",     "Sarah (Female, Free)", "EXAVITQu4vr4xnSDxMaL" },
    { "George",    "George (Male, Free)",  "JBFqnCBsd6RMkjVDRZzb" },
};

size_t muse_tts_elevenlabs_voice_count(void)
{
    return sizeof(ELEVENLABS_VOICES) / sizeof(ELEVENLABS_VOICES[0]);
}

const muse_tts_elevenlabs_voice_t *muse_tts_elevenlabs_voice_at(size_t idx)
{
    if (idx >= muse_tts_elevenlabs_voice_count()) {
        return NULL;
    }
    return &ELEVENLABS_VOICES[idx];
}

const char *muse_tts_elevenlabs_resolve_voice(const char *voice)
{
    if (!voice || !voice[0]) {
        return ELEVENLABS_VOICES[0].id;
    }
    for (size_t i = 0; i < muse_tts_elevenlabs_voice_count(); i++) {
        if (ascii_ieq(voice, ELEVENLABS_VOICES[i].name) || ascii_ieq(voice, ELEVENLABS_VOICES[i].id)) {
            return ELEVENLABS_VOICES[i].id;
        }
    }
    return voice;
}

const char *muse_tts_elevenlabs_voice_display(const char *voice)
{
    if (!voice || !voice[0]) {
        return ELEVENLABS_VOICES[0].name;
    }
    for (size_t i = 0; i < muse_tts_elevenlabs_voice_count(); i++) {
        if (ascii_ieq(voice, ELEVENLABS_VOICES[i].name) || ascii_ieq(voice, ELEVENLABS_VOICES[i].id)) {
            return ELEVENLABS_VOICES[i].name;
        }
    }
    return voice;
}

size_t muse_tts_elevenlabs_build_ws_upgrade(const char *api_key, const char *ws_key_b64,
                                            const char *voice, const char *model,
                                            const char *language, char *out, size_t cap)
{
    if (!api_key || !api_key[0] || !ws_key_b64 || !ws_key_b64[0] || !out || cap < 160) {
        return 0;
    }
    if (!muse_tts_validate_key(api_key, 128) || !muse_tts_validate_key(ws_key_b64, 64)) {
        return 0;
    }
    if (voice && voice[0] && !muse_tts_validate_ident(voice, 63)) {
        return 0;
    }
    const char *voice_id = muse_tts_elevenlabs_resolve_voice(voice);
    if (!voice_id || !voice_id[0] || !muse_tts_validate_ident(voice_id, 63)) {
        return 0;
    }
    const char *m = (model && model[0]) ? model : MUSE_ELEVENLABS_DEFAULT_MODEL;
    if (!muse_tts_validate_ident(m, 63)) {
        return 0;
    }
    if (language && language[0] && !muse_tts_validate_ident(language, 15)) {
        return 0;
    }
    const char *lang_pfx = (language && language[0]) ? "&language_code=" : "";
    const char *lang_val = (language && language[0]) ? language : "";
    int n = snprintf(out, cap,
                     "GET /v1/text-to-speech/%s/stream-input"
                     "?model_id=%s&output_format=pcm_16000&auto_mode=true%s%s HTTP/1.1\r\n"
                     "Host: " MUSE_ELEVENLABS_HOST "\r\n"
                     "Upgrade: websocket\r\n"
                     "Connection: Upgrade\r\n"
                     "Sec-WebSocket-Version: 13\r\n"
                     "Sec-WebSocket-Key: %s\r\n"
                     "xi-api-key: %s\r\n"
                     "\r\n",
                     voice_id, m, lang_pfx, lang_val, ws_key_b64, api_key);
    return (n > 0 && (size_t)n < cap) ? (size_t)n : 0;
}

size_t muse_tts_elevenlabs_build_bos(char *out, size_t cap)
{
    static const char bos[] = "{\"text\":\" \"}";
    if (!out || cap < sizeof(bos)) {
        return 0;
    }
    memcpy(out, bos, sizeof(bos));
    return sizeof(bos) - 1;
}

size_t muse_tts_elevenlabs_build_chunk_n(const char *text, size_t text_len,
                                         bool flush, bool trailing_space,
                                         char *out, size_t cap)
{
    if (!text || !text_len || !out || cap < 48) {
        return 0;
    }
    size_t pos = 0;
    static const char head[] = "{\"text\":\"";
    static const char tail_flush[] = "\",\"flush\":true}";
    static const char tail_trigger[] = "\",\"try_trigger_generation\":true}";

    if (!append_raw(out, cap, &pos, head, sizeof(head) - 1)) return 0;
    if (!append_json_escaped_n(out, cap, &pos, text, text_len)) return 0;
    if (trailing_space) {
        if (!append_raw(out, cap, &pos, " ", 1)) return 0;
    }
    if (flush) {
        if (!append_raw(out, cap, &pos, tail_flush, sizeof(tail_flush) - 1)) return 0;
    } else {
        if (!append_raw(out, cap, &pos, tail_trigger, sizeof(tail_trigger) - 1)) return 0;
    }
    return pos;
}

size_t muse_tts_elevenlabs_build_eos(char *out, size_t cap)
{
    static const char eos[] = "{\"text\":\"\"}";
    if (!out || cap < sizeof(eos)) {
        return 0;
    }
    memcpy(out, eos, sizeof(eos));
    return sizeof(eos) - 1;
}

/* ---- Streaming ElevenLabs JSON/base64/PCM16 parser ---- */

enum {
    EJ_SCAN = 0,
    EJ_STR_KEY,
    EJ_STR_AUDIO,
    EJ_STR_ERR,
    EJ_STR_SKIP,
    EJ_PRIM,
};

enum {
    EKEY_NONE = 0,
    EKEY_AUDIO,
    EKEY_IS_FINAL,
    EKEY_CODE,
    EKEY_ERR_MSG,    /* "message": always preferred for err_msg */
    EKEY_ERR_LOW,    /* "error" / detail."status": marks error, sets err_msg if empty */
    EKEY_DETAIL,     /* "detail": object or string error payload */
};

static bool elevenlabs_flush_pcm(muse_tts_elevenlabs_parser_t *p)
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

static bool elevenlabs_push_byte(muse_tts_elevenlabs_parser_t *p, uint8_t b)
{
    if (!p->has_odd_byte) {
        p->odd_byte = b;
        p->has_odd_byte = true;
        return true;
    }
    int16_t s = (int16_t)((uint16_t)p->odd_byte | ((uint16_t)b << 8));
    p->has_odd_byte = false;
    p->pcm_buf[p->pcm_len++] = s;
    if (p->pcm_len == MUSE_TTS_PCM_BATCH) {
        return elevenlabs_flush_pcm(p);
    }
    return true;
}

static bool elevenlabs_feed_b64_char(muse_tts_elevenlabs_parser_t *p, uint8_t c)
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
    if (!elevenlabs_push_byte(p, (uint8_t)((v0 << 2) | (v1 >> 4)))) {
        return false;
    }
    if (p->b64_q[2] != '=') {
        int v2 = b64_val(p->b64_q[2]);
        if (v2 >= 0) {
            if (!elevenlabs_push_byte(p, (uint8_t)(((v1 & 0x0f) << 4) | (v2 >> 2)))) {
                return false;
            }
            if (p->b64_q[3] != '=') {
                int v3 = b64_val(p->b64_q[3]);
                if (v3 >= 0) {
                    if (!elevenlabs_push_byte(p, (uint8_t)(((v2 & 0x03) << 6) | v3))) {
                        return false;
                    }
                }
            }
        }
    }
    return true;
}

static bool elevenlabs_finish_audio(muse_tts_elevenlabs_parser_t *p)
{
    if (p->b64_n >= 2) {
        while (p->b64_n < 4) {
            p->b64_q[p->b64_n++] = '=';
        }
        p->b64_n = 3;
        if (!elevenlabs_feed_b64_char(p, '=')) {
            return false;
        }
    }
    p->b64_n = 0;
    return elevenlabs_flush_pcm(p);
}

static void elevenlabs_finish_prim(muse_tts_elevenlabs_parser_t *p)
{
    p->val_buf[p->val_len] = '\0';
    if (p->cur_key == EKEY_IS_FINAL) {
        if (strcmp(p->val_buf, "true") == 0) {
            p->is_final = true;
        } else if (strcmp(p->val_buf, "false") == 0) {
            p->is_final = false;
        }
    } else if (p->cur_key == EKEY_CODE && isdigit((unsigned char)p->val_buf[0])) {
        p->err_code = (int)strtol(p->val_buf, NULL, 10);
        if (p->err_code >= 400) {
            p->is_error = true;
        }
    }
    p->val_len = 0;
    p->expect_val = false;
    p->cur_key = EKEY_NONE;
    p->state = EJ_SCAN;
}

void muse_tts_elevenlabs_parser_init(muse_tts_elevenlabs_parser_t *p, muse_tts_pcm_cb_t cb, void *ctx)
{
    memset(p, 0, sizeof(*p));
    p->cb = cb;
    p->cb_ctx = ctx;
    p->sample_rate = MUSE_ELEVENLABS_SAMPLE_RATE;
}

void muse_tts_elevenlabs_parser_begin_msg(muse_tts_elevenlabs_parser_t *p)
{
    if (!p) {
        return;
    }
    p->state = EJ_SCAN;
    p->esc = false;
    p->expect_val = false;
    p->expect_detail_obj = false;
    p->cur_key = EKEY_NONE;
    p->depth = 0;
    p->detail_depth = 0;
    p->key_len = 0;
    p->key_overflow = false;
    p->val_len = 0;
    p->is_final = false;
    p->is_error = false;
    p->err_code = 0;
    p->err_msg[0] = '\0';
    p->b64_n = 0;
}

bool muse_tts_elevenlabs_parser_feed(muse_tts_elevenlabs_parser_t *p, const uint8_t *data, size_t len)
{
    if (!p || p->aborted) {
        return false;
    }
    for (size_t i = 0; i < len; i++) {
        uint8_t c = data[i];
    rescan:
        switch (p->state) {
        case EJ_SCAN:
            if (c == '"') {
                p->esc = false;
                if (p->expect_val) {
                    bool in_detail = p->detail_depth && p->depth == p->detail_depth;
                    if (p->depth == 1 && p->cur_key == EKEY_AUDIO && !p->is_error) {
                        p->b64_n = 0;
                        p->state = EJ_STR_AUDIO;
                    } else if ((p->depth == 1 || in_detail) && p->cur_key == EKEY_ERR_MSG) {
                        if (in_detail) {
                            p->is_error = true;
                        }
                        p->val_len = 0;
                        p->state = EJ_STR_ERR;
                    } else if ((p->depth == 1 || in_detail) && p->cur_key == EKEY_ERR_LOW) {
                        p->is_error = true;
                        if (!p->err_msg[0]) {
                            p->val_len = 0;
                            p->state = EJ_STR_ERR;
                        } else {
                            p->state = EJ_STR_SKIP;
                        }
                    } else if (p->depth == 1 && p->cur_key == EKEY_DETAIL) {
                        p->is_error = true;
                        p->val_len = 0;
                        p->state = EJ_STR_ERR;
                    } else {
                        p->state = EJ_STR_SKIP;
                    }
                    p->expect_val = false;
                    p->expect_detail_obj = false;
                    p->cur_key = EKEY_NONE;
                } else {
                    p->key_len = 0;
                    p->key_overflow = false;
                    p->state = EJ_STR_KEY;
                }
            } else if (c == '{') {
                p->depth++;
                if (p->expect_detail_obj && !p->detail_depth) {
                    p->detail_depth = p->depth;
                }
                p->expect_detail_obj = false;
                p->expect_val = false;
                p->cur_key = EKEY_NONE;
                p->key_len = 0;
            } else if (c == '}') {
                if (p->depth > 0) {
                    if (p->depth == p->detail_depth) {
                        p->detail_depth = 0;
                    }
                    p->depth--;
                }
                p->expect_detail_obj = false;
                p->expect_val = false;
                p->cur_key = EKEY_NONE;
                p->key_len = 0;
            } else if (c == '[' || c == ']' || c == ',') {
                p->expect_detail_obj = false;
                p->expect_val = false;
                p->cur_key = EKEY_NONE;
                p->key_len = 0;
            } else if (c == ':') {
                p->expect_val = true;
                p->expect_detail_obj = false;
                p->cur_key = EKEY_NONE;
                if (!p->key_overflow && p->key_len > 0) {
                    p->key_buf[p->key_len] = '\0';
                    if (p->depth == 1) {
                        if (strcmp(p->key_buf, "audio") == 0) {
                            p->cur_key = EKEY_AUDIO;
                        } else if (strcmp(p->key_buf, "isFinal") == 0 || strcmp(p->key_buf, "is_final") == 0) {
                            p->cur_key = EKEY_IS_FINAL;
                        } else if (strcmp(p->key_buf, "code") == 0) {
                            p->cur_key = EKEY_CODE;
                        } else if (strcmp(p->key_buf, "message") == 0) {
                            p->cur_key = EKEY_ERR_MSG;
                        } else if (strcmp(p->key_buf, "error") == 0) {
                            p->cur_key = EKEY_ERR_LOW;
                        } else if (strcmp(p->key_buf, "detail") == 0) {
                            p->cur_key = EKEY_DETAIL;
                            p->expect_detail_obj = true;
                        }
                    } else if (p->detail_depth && p->depth == p->detail_depth) {
                        if (strcmp(p->key_buf, "message") == 0) {
                            p->cur_key = EKEY_ERR_MSG;
                        } else if (strcmp(p->key_buf, "status") == 0) {
                            p->cur_key = EKEY_ERR_LOW;
                        }
                    }
                }
                p->key_len = 0;
            } else if (p->expect_val && p->depth == 1 &&
                       (p->cur_key == EKEY_IS_FINAL || p->cur_key == EKEY_CODE) &&
                       c != ' ' && c != '\t' && c != '\r' && c != '\n') {
                p->val_len = 0;
                if ((size_t)p->val_len + 1u < sizeof(p->val_buf)) {
                    p->val_buf[p->val_len++] = (char)c;
                }
                p->state = EJ_PRIM;
            } else if (p->expect_val && c != ' ' && c != '\t' && c != '\r' && c != '\n') {
                /* Primitive (e.g. "audio": null) for another key: clear expect_val. */
                p->expect_val = false;
                p->expect_detail_obj = false;
                p->cur_key = EKEY_NONE;
            }
            break;

        case EJ_PRIM:
            if (c == ',' || c == '}' || c == ']' || c == ' ' || c == '\t' || c == '\r' || c == '\n') {
                elevenlabs_finish_prim(p);
                goto rescan;
            }
            if ((size_t)p->val_len + 1u < sizeof(p->val_buf)) {
                p->val_buf[p->val_len++] = (char)c;
            }
            break;

        case EJ_STR_KEY:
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
                p->state = EJ_SCAN;
            } else if ((size_t)p->key_len + 1u < sizeof(p->key_buf)) {
                p->key_buf[p->key_len++] = (char)c;
            } else {
                p->key_overflow = true;
            }
            break;

        case EJ_STR_AUDIO:
            if (p->esc) {
                p->esc = false;
                if (c == '/' && !elevenlabs_feed_b64_char(p, '/')) {
                    return false;
                }
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->state = EJ_SCAN;
                if (!elevenlabs_finish_audio(p)) {
                    return false;
                }
            } else {
                if (!elevenlabs_feed_b64_char(p, c)) {
                    return false;
                }
            }
            break;

        case EJ_STR_ERR:
            if (p->esc) {
                p->esc = false;
                if ((size_t)p->val_len + 1u < sizeof(p->err_msg)) {
                    p->err_msg[p->val_len++] = (char)c;
                }
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->err_msg[p->val_len] = '\0';
                p->state = EJ_SCAN;
            } else if ((size_t)p->val_len + 1u < sizeof(p->err_msg)) {
                p->err_msg[p->val_len++] = (char)c;
            }
            break;

        case EJ_STR_SKIP:
            if (p->esc) {
                p->esc = false;
            } else if (c == '\\') {
                p->esc = true;
            } else if (c == '"') {
                p->state = EJ_SCAN;
            }
            break;
        }
    }
    return true;
}

bool muse_tts_elevenlabs_parser_end_msg(muse_tts_elevenlabs_parser_t *p)
{
    if (!p || p->aborted) {
        return false;
    }
    if (p->state == EJ_PRIM) {
        elevenlabs_finish_prim(p);
    }
    return elevenlabs_flush_pcm(p);
}

/* ---- PCM playback gain & soft clipping ---- */

/* Q12 linear gain factors: round(10^(db/20) * 4096) for db = 0..12. */
static const uint16_t TTS_GAIN_Q12[MUSE_TTS_GAIN_MAX + 1] = {
    4096,  /*  0 dB: 1.0000x */
    4596,  /*  1 dB: 1.1220x */
    5157,  /*  2 dB: 1.2589x */
    5786,  /*  3 dB: 1.4125x */
    6492,  /*  4 dB: 1.5849x */
    7284,  /*  5 dB: 1.7783x */
    8173,  /*  6 dB: 1.9953x */
    9170,  /*  7 dB: 2.2387x */
    10289, /*  8 dB: 2.5119x */
    11544, /*  9 dB: 2.8184x */
    12953, /* 10 dB: 3.1623x */
    14533, /* 11 dB: 3.5481x */
    16306, /* 12 dB: 3.9811x */
};

/* C1-continuous soft-knee limiter above -2.5 dBFS (24576 / 32768 = 0.75):
 *   |y| <= K: out = y (pure linear gain, zero harmonic distortion)
 *   |y| >  K: out = sign(y) * (K + H * (|y| - K) / (H + (|y| - K)))
 * where H = 32767 - K = 8191. Slope is 1.0 at the knee and asymptotically
 * approaches +/-32767 without flat-top hard clipping or int16 overflow. */
#define TTS_SOFTCLIP_KNEE     24576u
#define TTS_SOFTCLIP_HEADROOM (32767u - TTS_SOFTCLIP_KNEE)

void muse_tts_apply_gain_pcm(int16_t *pcm, size_t samples, int gain_db)
{
    if (!pcm || !samples || gain_db <= MUSE_TTS_GAIN_MIN) {
        return;
    }
    if (gain_db > MUSE_TTS_GAIN_MAX) {
        gain_db = MUSE_TTS_GAIN_MAX;
    }
    uint32_t gain_q12 = TTS_GAIN_Q12[gain_db];
    for (size_t i = 0; i < samples; i++) {
        int32_t x = pcm[i];
        bool neg = x < 0;
        uint32_t ax = neg ? (uint32_t)(-x) : (uint32_t)x;
        uint32_t ay = (ax * gain_q12 + 2048u) >> 12;
        if (ay > TTS_SOFTCLIP_KNEE) {
            uint32_t d = ay - TTS_SOFTCLIP_KNEE;
            uint32_t den = TTS_SOFTCLIP_HEADROOM + d;
            ay = TTS_SOFTCLIP_KNEE +
                 (uint32_t)(((uint64_t)TTS_SOFTCLIP_HEADROOM * d + den / 2u) / den);
            if (ay > 32767u) {
                ay = 32767u;
            }
        }
        pcm[i] = neg ? (int16_t)(-(int32_t)ay) : (int16_t)ay;
    }
}
