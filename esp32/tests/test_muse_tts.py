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
"""Host unit tests for Gemini, Cartesia & ElevenLabs TTS core parser/builder, settings, BLE gate, and redaction."""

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

        /* Cartesia voice presets & resolver */
        assert(muse_tts_cartesia_voice_count() >= 5);
        const muse_tts_cartesia_voice_t *v0 = muse_tts_cartesia_voice_at(0);
        assert(v0 && strcmp(v0->name, "Aiko") == 0);
        assert(muse_tts_cartesia_voice_at(99) == NULL);
        assert(strcmp(muse_tts_cartesia_resolve_voice(""), v0->id) == 0);
        assert(strcmp(muse_tts_cartesia_resolve_voice(NULL), v0->id) == 0);
        assert(strcmp(muse_tts_cartesia_resolve_voice("aiko"), v0->id) == 0);
        assert(strcmp(muse_tts_cartesia_resolve_voice("YUZUKI"), "cb21b4af-0e46-44f7-9128-51be7f898311") == 0);
        assert(strcmp(muse_tts_cartesia_resolve_voice("11111111-2222-3333-4444-555555555555"),
                      "11111111-2222-3333-4444-555555555555") == 0);
        assert(strcmp(muse_tts_cartesia_voice_display(""), "Aiko") == 0);
        assert(strcmp(muse_tts_cartesia_voice_display(v0->id), "Aiko") == 0);
        assert(strcmp(muse_tts_cartesia_voice_display("naoki"), "Naoki") == 0);
        assert(strcmp(muse_tts_cartesia_voice_display("11111111-2222-3333-4444-555555555555"),
                      "11111111-2222-3333-4444-555555555555") == 0);

        /* RFC 6455 Sec-WebSocket-Key base64 encoding */
        const uint8_t sample_nonce[16] = "the sample nonce";
        char b64_key[25];
        muse_tts_b64_encode_16(sample_nonce, b64_key);
        assert(strcmp(b64_key, "dGhlIHNhbXBsZSBub25jZQ==") == 0);

        /* Cartesia WS upgrade request builder & HTTP status parser */
        char upg[512];
        const char *dummy_ckey = "sk" "_car_" "000000000000000000000000";
        size_t ulen = muse_tts_cartesia_build_ws_upgrade(dummy_ckey, b64_key, upg, sizeof(upg));
        assert(ulen > 0);
        assert(strstr(upg, "GET /tts/websocket?cartesia_version=" MUSE_CARTESIA_API_VERSION " HTTP/1.1\r\n") == upg);
        assert(strstr(upg, "Host: api.cartesia.ai\r\n") != NULL);
        assert(strstr(upg, "X-API-Key: sk" "_car_" "000000000000000000000000\r\n") != NULL);
        assert(strstr(upg, "Cartesia-Version: " MUSE_CARTESIA_API_VERSION "\r\n") != NULL);
        /* API key must never appear in the request line URL */
        const char *eol = strstr(upg, "\r\n");
        assert(eol && strstr(upg, dummy_ckey) > eol);
        assert(muse_tts_cartesia_build_ws_upgrade("", b64_key, upg, sizeof(upg)) == 0);
        assert(muse_tts_cartesia_build_ws_upgrade("bad\r\nkey", b64_key, upg, sizeof(upg)) == 0);
        assert(muse_tts_cartesia_build_ws_upgrade(dummy_ckey, b64_key, upg, 64) == 0);

        assert(muse_tts_ws_parse_status("HTTP/1.1 101 Switching Protocols\r\n\r\n", 36) == 101);
        assert(muse_tts_ws_parse_status("HTTP/1.1 401 Unauthorized\r\n\r\n", 29) == 401);
        assert(muse_tts_ws_parse_status("BAD", 3) == 0);
        assert(muse_tts_ws_parse_status("HTTP/1.1 abc\r\n", 14) == 0);

        /* Cartesia request & cancel builders edge checks */
        char creq[512];
        assert(muse_tts_cartesia_build_request_n("", 0, "sonic-3.6", "Aiko", "ja", "ctx-1", false, creq, sizeof(creq)) == 0);
        assert(muse_tts_cartesia_build_request_n("hi", 2, "../bad", "Aiko", "ja", "ctx-1", false, creq, sizeof(creq)) == 0);
        assert(muse_tts_cartesia_build_request_n("hi", 2, "sonic-3.6", "../bad", "ja", "ctx-1", false, creq, sizeof(creq)) == 0);
        assert(muse_tts_cartesia_build_request_n("hi", 2, "sonic-3.6", "Aiko", "ja", "", false, creq, sizeof(creq)) == 0);
        assert(muse_tts_cartesia_build_request_n("hi", 2, "sonic-3.6", "Aiko", "ja", "ctx-1", false, creq, 64) == 0);
        size_t clen = muse_tts_cartesia_build_cancel("ctx-1", creq, sizeof(creq));
        assert(clen > 0 && strcmp(creq, "{\"context_id\":\"ctx-1\",\"cancel\":true}") == 0);
        assert(muse_tts_cartesia_build_cancel("../bad", creq, sizeof(creq)) == 0);

        /* ElevenLabs voice presets & resolver */
        assert(muse_tts_elevenlabs_voice_count() >= 5);
        const muse_tts_elevenlabs_voice_t *ev0 = muse_tts_elevenlabs_voice_at(0);
        assert(ev0 && strcmp(ev0->name, "Morioki") == 0);
        assert(strcmp(ev0->id, "8EkOjt4xTPGMclNlh1pk") == 0);
        assert(muse_tts_elevenlabs_voice_at(99) == NULL);
        assert(strcmp(muse_tts_elevenlabs_resolve_voice(""), "EXAVITQu4vr4xnSDxMaL") == 0);
        assert(strcmp(muse_tts_elevenlabs_resolve_voice(NULL), "EXAVITQu4vr4xnSDxMaL") == 0);
        assert(strcmp(muse_tts_elevenlabs_resolve_voice("morioki"), ev0->id) == 0);
        assert(strcmp(muse_tts_elevenlabs_resolve_voice("OTANI"), "3JDquces8E8bkmvbh6Bc") == 0);
        assert(strcmp(muse_tts_elevenlabs_resolve_voice("sarah"), "EXAVITQu4vr4xnSDxMaL") == 0);
        assert(strcmp(muse_tts_elevenlabs_resolve_voice("customVoiceId1234567"), "customVoiceId1234567") == 0);
        assert(strcmp(muse_tts_elevenlabs_voice_display(""), "Sarah") == 0);
        assert(strcmp(muse_tts_elevenlabs_voice_display(NULL), "Sarah") == 0);
        assert(strcmp(muse_tts_elevenlabs_voice_display(ev0->id), "Morioki") == 0);
        assert(strcmp(muse_tts_elevenlabs_voice_display("george"), "George") == 0);
        assert(strcmp(muse_tts_elevenlabs_voice_display("customVoiceId1234567"), "customVoiceId1234567") == 0);

        /* ElevenLabs WS upgrade request builder */
        char eupg[768];
        const char *dummy_ekey = "sk" "_el_" "000000000000000000000000";
        size_t eulen = muse_tts_elevenlabs_build_ws_upgrade(dummy_ekey, b64_key, "Morioki",
                                                            "eleven_flash_v2_5", "ja", eupg, sizeof(eupg));
        assert(eulen > 0);
        assert(strstr(eupg,
            "GET /v1/text-to-speech/8EkOjt4xTPGMclNlh1pk/stream-input"
            "?model_id=eleven_flash_v2_5&output_format=pcm_16000&auto_mode=true&language_code=ja HTTP/1.1\r\n") == eupg);
        assert(strstr(eupg, "Host: api.elevenlabs.io\r\n") != NULL);
        assert(strstr(eupg, "xi-api-key: sk" "_el_" "000000000000000000000000\r\n") != NULL);
        /* API key must never appear in the request line URL */
        const char *eeol = strstr(eupg, "\r\n");
        assert(eeol && strstr(eupg, dummy_ekey) > eeol);
        /* Omitting language omits language_code, empty model/voice use defaults */
        size_t eulen2 = muse_tts_elevenlabs_build_ws_upgrade(dummy_ekey, b64_key, "", "", "", eupg, sizeof(eupg));
        assert(eulen2 > 0);
        assert(strstr(eupg, "model_id=eleven_flash_v2_5&output_format=pcm_16000&auto_mode=true HTTP/1.1\r\n") != NULL);
        assert(strstr(eupg, "language_code=") == NULL);
        /* Edge rejections */
        assert(muse_tts_elevenlabs_build_ws_upgrade("", b64_key, "Morioki", "eleven_flash_v2_5", "ja", eupg, sizeof(eupg)) == 0);
        assert(muse_tts_elevenlabs_build_ws_upgrade("bad\r\nkey", b64_key, "Morioki", "eleven_flash_v2_5", "ja", eupg, sizeof(eupg)) == 0);
        assert(muse_tts_elevenlabs_build_ws_upgrade(dummy_ekey, b64_key, "../bad", "eleven_flash_v2_5", "ja", eupg, sizeof(eupg)) == 0);
        assert(muse_tts_elevenlabs_build_ws_upgrade(dummy_ekey, b64_key, "Morioki", "../bad", "ja", eupg, sizeof(eupg)) == 0);
        assert(muse_tts_elevenlabs_build_ws_upgrade(dummy_ekey, b64_key, "Morioki", "eleven_flash_v2_5", "ja", eupg, 64) == 0);

        /* ElevenLabs BOS / chunk / EOS builders edge checks */
        char ereq[256];
        assert(muse_tts_elevenlabs_build_bos(ereq, sizeof(ereq)) == 12 && strcmp(ereq, "{\"text\":\" \"}") == 0);
        assert(muse_tts_elevenlabs_build_bos(ereq, 8) == 0);
        assert(muse_tts_elevenlabs_build_eos(ereq, sizeof(ereq)) == 11 && strcmp(ereq, "{\"text\":\"\"}") == 0);
        assert(muse_tts_elevenlabs_build_eos(ereq, 8) == 0);
        assert(muse_tts_elevenlabs_build_chunk_n("", 0, true, false, ereq, sizeof(ereq)) == 0);
        assert(muse_tts_elevenlabs_build_chunk_n("hi", 2, true, false, ereq, 16) == 0);

        /* PCM gain & soft clipping exhaustive invariants */
        muse_tts_apply_gain_pcm(NULL, 10, 6);
        int16_t edge[5] = { 0, 1000, -1000, 32767, -32768 };
        int16_t edge_copy[5];
        memcpy(edge_copy, edge, sizeof(edge));
        muse_tts_apply_gain_pcm(edge_copy, 0, 6);
        assert(memcmp(edge_copy, edge, sizeof(edge)) == 0);
        muse_tts_apply_gain_pcm(edge_copy, 5, 0);
        assert(memcmp(edge_copy, edge, sizeof(edge)) == 0);
        muse_tts_apply_gain_pcm(edge_copy, 5, -5);
        assert(memcmp(edge_copy, edge, sizeof(edge)) == 0);

        /* Out-of-range >12 dB clamps identically to 12 dB */
        int16_t clamp_a[5], clamp_b[5];
        memcpy(clamp_a, edge, sizeof(edge));
        memcpy(clamp_b, edge, sizeof(edge));
        muse_tts_apply_gain_pcm(clamp_a, 5, 12);
        muse_tts_apply_gain_pcm(clamp_b, 5, 99);
        assert(memcmp(clamp_a, clamp_b, sizeof(edge)) == 0);

        /* Exhaustive monotonicity, odd symmetry, zero preservation, and bounds for 0..12 dB */
        for (int db = MUSE_TTS_GAIN_MIN; db <= MUSE_TTS_GAIN_MAX; db++) {
            int16_t prev = 0;
            for (int32_t v = 0; v <= 32767; v++) {
                int16_t pair[2] = { (int16_t)v, (int16_t)(-v) };
                muse_tts_apply_gain_pcm(pair, 2, db);
                if (v == 0) {
                    assert(pair[0] == 0 && pair[1] == 0);
                } else {
                    assert(pair[0] >= prev);
                    assert(pair[0] >= 0 && pair[0] <= 32767);
                    assert(pair[1] == -pair[0]);
                }
                prev = pair[0];
            }
            int16_t min_s = -32768;
            muse_tts_apply_gain_pcm(&min_s, 1, db);
            if (db == 0) {
                assert(min_s == -32768);
            } else {
                assert(min_s < 0 && min_s >= -32767);
                assert(-min_s >= prev);
            }
        }
        return 0;
    }

    if (argc == 3 && strcmp(argv[1], "gain") == 0) {
        int db = atoi(argv[2]);
        size_t in_len = 0;
        uint8_t *in = read_stdin_all(&in_len);
        assert((in_len % sizeof(int16_t)) == 0);
        size_t n = in_len / sizeof(int16_t);
        int16_t *samples = (int16_t *)malloc(in_len ? in_len : 2);
        assert(samples);
        if (in_len) {
            memcpy(samples, in, in_len);
        }
        muse_tts_apply_gain_pcm(samples, n, db);
        for (size_t i = 0; i < n; i++) {
            printf("%d%c", samples[i], (i + 1 == n) ? '\n' : ',');
        }
        free(samples);
        free(in);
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

    if (argc == 8 && strcmp(argv[1], "cartesia_request") == 0) {
        char out[4096];
        bool cont = strcmp(argv[7], "1") == 0;
        size_t n = muse_tts_cartesia_build_request_n(argv[2], strlen(argv[2]),
                                                     argv[3], argv[4], argv[5], argv[6],
                                                     cont, out, sizeof(out));
        assert(n > 0);
        fwrite(out, 1, n, stdout);
        return 0;
    }

    if (argc >= 3 && strcmp(argv[1], "cartesia_parse") == 0) {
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

        /* Input is newline-separated JSON messages (one WS message per line). */
        muse_tts_cartesia_parser_t p;
        muse_tts_cartesia_parser_init(&p, on_pcm, &sink);
        bool ok = true;
        size_t pos = 0;
        while (pos < in_len && ok) {
            size_t end = pos;
            while (end < in_len && in[end] != '\n') end++;
            if (end > pos) {
                muse_tts_cartesia_parser_begin_msg(&p);
                for (size_t off = pos; off < end; ) {
                    size_t chunk = step && off + step < end ? step : end - off;
                    if (!muse_tts_cartesia_parser_feed(&p, in + off, chunk)) {
                        ok = false;
                        break;
                    }
                    off += chunk;
                }
                if (ok) {
                    ok = muse_tts_cartesia_parser_end_msg(&p);
                }
            }
            pos = end < in_len ? end + 1 : in_len;
        }
        printf("ok=%d rate=%d type=%d done=%d status=%d ctx=%s err=%s\n",
               ok ? 1 : 0, p.sample_rate, (int)p.msg_type, p.msg_done ? 1 : 0,
               p.status_code, p.context_id, p.err_msg);
        for (size_t i = 0; i < sink.len && i < sink.cap; i++) {
            printf("%d%c", sink.samples[i], (i + 1 == sink.len) ? '\n' : ',');
        }
        free(sink.samples);
        free(in);
        return 0;
    }

    if (argc == 5 && strcmp(argv[1], "elevenlabs_chunk") == 0) {
        char out[4096];
        bool flush = strcmp(argv[3], "1") == 0;
        bool trailing_space = strcmp(argv[4], "1") == 0;
        size_t n = muse_tts_elevenlabs_build_chunk_n(argv[2], strlen(argv[2]),
                                                     flush, trailing_space, out, sizeof(out));
        assert(n > 0);
        fwrite(out, 1, n, stdout);
        return 0;
    }

    if (argc >= 3 && strcmp(argv[1], "elevenlabs_parse") == 0) {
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

        muse_tts_elevenlabs_parser_t p;
        muse_tts_elevenlabs_parser_init(&p, on_pcm, &sink);
        bool ok = true;
        size_t pos = 0;
        while (pos < in_len && ok) {
            size_t end = pos;
            while (end < in_len && in[end] != '\n') end++;
            if (end > pos) {
                muse_tts_elevenlabs_parser_begin_msg(&p);
                for (size_t off = pos; off < end; ) {
                    size_t chunk = step && off + step < end ? step : end - off;
                    if (!muse_tts_elevenlabs_parser_feed(&p, in + off, chunk)) {
                        ok = false;
                        break;
                    }
                    off += chunk;
                }
                if (ok) {
                    ok = muse_tts_elevenlabs_parser_end_msg(&p);
                }
            }
            pos = end < in_len ? end + 1 : in_len;
        }
        printf("ok=%d rate=%d final=%d is_err=%d code=%d err=%s\n",
               ok ? 1 : 0, p.sample_rate, p.is_final ? 1 : 0, p.is_error ? 1 : 0,
               p.err_code, p.err_msg);
        for (size_t i = 0; i < sink.len && i < sink.cap; i++) {
            printf("%d%c", sink.samples[i], (i + 1 == sink.len) ? '\n' : ',');
        }
        free(sink.samples);
        free(in);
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
        printf("ok=%d rate=%d total=%zu err=%s has_err=%d\n",
               ok ? 1 : 0, p.sample_rate, sink.len, p.err_status, p.has_error ? 1 : 0);
        for (size_t i = 0; i < sink.len && i < sink.cap; i++) {
            printf("%d%c", sink.samples[i], (i + 1 == sink.len) ? '\n' : ',');
        }
        free(sink.samples);
        free(in);
        return 0;
    }

    if (argc == 2 && strcmp(argv[1], "parse_incremental") == 0) {
        size_t in_len = 0;
        uint8_t *in = read_stdin_all(&in_len);
        /* Input is an unclosed SSE inlineData.data string carrying > MUSE_TTS_PCM_BATCH samples.
         * Verify decoded PCM is delivered immediately during feed() before the closing quote. */
        sink_t sink = {
            .samples = (int16_t *)malloc(4096 * sizeof(int16_t)),
            .len = 0,
            .cap = 4096,
            .last_rate = 0,
            .abort_after = 0,
        };
        assert(sink.samples);

        muse_tts_parser_t p;
        muse_tts_parser_init(&p, on_pcm, &sink);
        assert(muse_tts_parser_feed(&p, in, in_len));
        /* Must have already flushed at least one MUSE_TTS_PCM_BATCH without finish() or closing quote */
        assert(sink.len >= MUSE_TTS_PCM_BATCH);
        assert(sink.last_rate == 24000);
        printf("emitted=%zu rate=%d\n", sink.len, sink.last_rate);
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
#define ESP_ERR_INVALID_STATE 0x103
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
static bool s_fail_commit;
static esp_err_t nvs_commit(nvs_handle_t h) { (void)h; return s_fail_commit ? ESP_FAIL : ESP_OK; }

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
    /* Pre-init safety: getters return defaults and setters fail cleanly when s_lock is NULL. */
    assert(muse_settings_tts_provider() == MUSE_TTS_PROVIDER_GEMINI);
    assert(muse_settings_tts_gain_db() == MUSE_TTS_GAIN_DEFAULT);
    assert(muse_settings_cartesia_idle_s() == MUSE_CARTESIA_IDLE_DEFAULT_S);
    assert(!muse_settings_tts_configured());
    assert(muse_settings_set_tts_gain_db(3) == ESP_ERR_INVALID_STATE);
    assert(muse_settings_set_cartesia_idle_s(30) == ESP_ERR_INVALID_STATE);
    assert(muse_settings_set_gemini_key("test-key") == ESP_ERR_INVALID_STATE);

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

    /* ---- Cartesia TTS & provider selection ---- */
    char ckey[MUSE_CARTESIA_KEY_MAX + 1], cvoice[MUSE_CARTESIA_VOICE_MAX + 1], cmodel[MUSE_TTS_MODEL_MAX + 1];
    assert(muse_settings_tts_provider() == MUSE_TTS_PROVIDER_GEMINI);
    assert(!muse_settings_tts_configured());
    assert(muse_settings_cartesia_key_len() == 0);
    muse_settings_cartesia_voice(cvoice);
    muse_settings_cartesia_model(cmodel);
    assert(strcmp(cvoice, "Aiko") == 0);
    assert(strcmp(cmodel, "sonic-3.6") == 0);

    /* Active provider determines tts_configured() */
    assert(muse_settings_set_gemini_key("AI" "za" "0" "00000000000000000000000000000000") == ESP_OK);
    assert(muse_settings_tts_configured());
    assert(muse_settings_set_tts_provider((muse_cloud_tts_provider_t)99) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_tts_provider(MUSE_TTS_PROVIDER_CARTESIA) == ESP_OK);
    assert(muse_settings_tts_provider() == MUSE_TTS_PROVIDER_CARTESIA);
    assert(!muse_settings_tts_configured());  /* Cartesia selected, but Cartesia key not set */

    /* Reject invalid Cartesia inputs */
    assert(muse_settings_set_cartesia_key("bad key") == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_cartesia_voice("../evil") == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_cartesia_model("bad/model") == ESP_ERR_INVALID_ARG);

    /* Save Cartesia key, voice (UUID), and model, verify gen bump and NVS reload */
    uint32_t gen0 = muse_settings_cartesia_key_gen();
    const char *dummy_ckey = "sk" "_car_" "000000000000000000000000";
    assert(muse_settings_set_cartesia_key(dummy_ckey) == ESP_OK);
    assert(muse_settings_cartesia_key_gen() != gen0);
    assert(muse_settings_tts_configured());
    assert(muse_settings_set_cartesia_voice("cb21b4af-0e46-44f7-9128-51be7f898311") == ESP_OK);
    assert(muse_settings_set_cartesia_model("sonic-3") == ESP_OK);

    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_tts_provider() == MUSE_TTS_PROVIDER_CARTESIA);
    assert(muse_settings_tts_configured());
    muse_settings_cartesia_key(ckey);
    muse_settings_cartesia_voice(cvoice);
    muse_settings_cartesia_model(cmodel);
    assert(strcmp(ckey, dummy_ckey) == 0);
    assert(strcmp(cvoice, "cb21b4af-0e46-44f7-9128-51be7f898311") == 0);
    assert(strcmp(cmodel, "sonic-3") == 0);

    /* Owner wipe clears Cartesia key & resets provider/voice/model */
    uint32_t gen1 = muse_settings_cartesia_key_gen();
    muse_settings_forget_owner();
    assert(muse_settings_tts_provider() == MUSE_TTS_PROVIDER_GEMINI);
    assert(muse_settings_cartesia_key_len() == 0);
    assert(muse_settings_cartesia_key_gen() != gen1);
    assert(!muse_settings_tts_configured());
    muse_settings_cartesia_voice(cvoice);
    muse_settings_cartesia_model(cmodel);
    assert(strcmp(cvoice, "Aiko") == 0);
    assert(strcmp(cmodel, "sonic-3.6") == 0);

    /* Clear via empty string */
    assert(muse_settings_set_cartesia_key(dummy_ckey) == ESP_OK);
    assert(muse_settings_set_cartesia_key("") == ESP_OK);
    assert(muse_settings_cartesia_key_len() == 0);
    assert(muse_settings_set_cartesia_voice("Naoki") == ESP_OK);
    assert(muse_settings_set_cartesia_voice("") == ESP_OK);
    muse_settings_cartesia_voice(cvoice);
    assert(strcmp(cvoice, "Aiko") == 0);

    /* ---- ElevenLabs TTS & 3-provider selection ---- */
    char ekey[MUSE_ELEVENLABS_KEY_MAX + 1], evoice[MUSE_ELEVENLABS_VOICE_MAX + 1], emodel[MUSE_TTS_MODEL_MAX + 1];
    assert(strcmp(muse_settings_tts_provider_name(MUSE_TTS_PROVIDER_GEMINI), "gemini") == 0);
    assert(strcmp(muse_settings_tts_provider_name(MUSE_TTS_PROVIDER_CARTESIA), "cartesia") == 0);
    assert(strcmp(muse_settings_tts_provider_name(MUSE_TTS_PROVIDER_ELEVENLABS), "elevenlabs") == 0);
    assert(muse_settings_elevenlabs_key_len() == 0);
    muse_settings_elevenlabs_voice(evoice);
    muse_settings_elevenlabs_model(emodel);
    assert(strcmp(evoice, "Sarah") == 0);
    assert(strcmp(emodel, "eleven_flash_v2_5") == 0);

    /* Switching to ElevenLabs reflects ElevenLabs key in tts_configured() */
    assert(muse_settings_set_tts_provider(MUSE_TTS_PROVIDER_ELEVENLABS) == ESP_OK);
    assert(muse_settings_tts_provider() == MUSE_TTS_PROVIDER_ELEVENLABS);
    assert(!muse_settings_tts_configured());

    /* Reject invalid ElevenLabs inputs */
    assert(muse_settings_set_elevenlabs_key("bad key") == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_elevenlabs_voice("../evil") == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_elevenlabs_model("bad/model") == ESP_ERR_INVALID_ARG);

    /* Save ElevenLabs key, voice (custom ID), and model, verify NVS reload */
    const char *dummy_ekey = "sk" "_el_" "000000000000000000000000";
    assert(muse_settings_set_elevenlabs_key(dummy_ekey) == ESP_OK);
    assert(muse_settings_tts_configured());
    assert(muse_settings_set_elevenlabs_voice("3JDquces8E8bkmvbh6Bc") == ESP_OK);
    assert(muse_settings_set_elevenlabs_model("eleven_multilingual_v2") == ESP_OK);

    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_tts_provider() == MUSE_TTS_PROVIDER_ELEVENLABS);
    assert(muse_settings_tts_configured());
    muse_settings_elevenlabs_key(ekey);
    muse_settings_elevenlabs_voice(evoice);
    muse_settings_elevenlabs_model(emodel);
    assert(strcmp(ekey, dummy_ekey) == 0);
    assert(strcmp(evoice, "3JDquces8E8bkmvbh6Bc") == 0);
    assert(strcmp(emodel, "eleven_multilingual_v2") == 0);

    /* Owner wipe clears ElevenLabs key & resets provider/voice/model */
    muse_settings_forget_owner();
    assert(muse_settings_tts_provider() == MUSE_TTS_PROVIDER_GEMINI);
    assert(muse_settings_elevenlabs_key_len() == 0);
    assert(!muse_settings_tts_configured());
    muse_settings_elevenlabs_voice(evoice);
    muse_settings_elevenlabs_model(emodel);
    assert(strcmp(evoice, "Sarah") == 0);
    assert(strcmp(emodel, "eleven_flash_v2_5") == 0);

    /* Clear via empty string */
    assert(muse_settings_set_elevenlabs_key(dummy_ekey) == ESP_OK);
    assert(muse_settings_set_elevenlabs_key("") == ESP_OK);
    assert(muse_settings_elevenlabs_key_len() == 0);
    assert(muse_settings_set_elevenlabs_voice("Otani") == ESP_OK);
    assert(muse_settings_set_elevenlabs_voice("") == ESP_OK);
    muse_settings_elevenlabs_voice(evoice);
    assert(strcmp(evoice, "Sarah") == 0);

    /* ---- TTS playback gain (0..12 dB, default +6 dB, NVS persistence & owner wipe) ---- */
    assert(muse_settings_tts_gain_db() == MUSE_TTS_GAIN_DEFAULT);
    assert(muse_settings_tts_gain_db() == 6);
    assert(muse_settings_set_tts_gain_db(-1) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_tts_gain_db(13) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_tts_gain_db(99) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_tts_gain_db() == 6);

    /* Explicit 0 dB persists across NVS reload (must not fall back to default 6 dB) */
    assert(muse_settings_set_tts_gain_db(0) == ESP_OK);
    assert(muse_settings_tts_gain_db() == 0);
    assert(find_kv(MUSE_SETTINGS_KEY_TTS_GAIN) != NULL);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_tts_gain_db() == 0);

    /* +12 dB persists across NVS reload */
    assert(muse_settings_set_tts_gain_db(12) == ESP_OK);
    assert(muse_settings_tts_gain_db() == 12);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_tts_gain_db() == 12);

    /* Setting back to default (6 dB) erases NVS key and reloads cleanly as 6 dB */
    assert(muse_settings_set_tts_gain_db(6) == ESP_OK);
    assert(muse_settings_tts_gain_db() == 6);
    assert(find_kv(MUSE_SETTINGS_KEY_TTS_GAIN) == NULL);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_tts_gain_db() == 6);

    /* Out-of-range NVS entry falls back safely to default 6 dB */
    assert(nvs_set_u8(1, MUSE_SETTINGS_KEY_TTS_GAIN, 99) == ESP_OK);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_tts_gain_db() == 6);

    /* Owner wipe resets gain back to default 6 dB */
    assert(muse_settings_set_tts_gain_db(11) == ESP_OK);
    assert(muse_settings_tts_gain_db() == 11);
    muse_settings_forget_owner();
    assert(muse_settings_tts_gain_db() == 6);

    /* NVS commit failure rolls back pending writes so later commits cannot leak rejected values */
    assert(muse_settings_set_tts_gain_db(9) == ESP_OK);
    assert(muse_settings_set_gemini_key("good-key-1") == ESP_OK);
    s_fail_commit = true;
    assert(muse_settings_set_tts_gain_db(2) == ESP_FAIL);
    assert(muse_settings_tts_gain_db() == 9);
    assert(find_kv(MUSE_SETTINGS_KEY_TTS_GAIN) != NULL && find_kv(MUSE_SETTINGS_KEY_TTS_GAIN)->u8 == 9);
    assert(muse_settings_set_gemini_key("rejected-key-2") == ESP_FAIL);
    muse_settings_gemini_key(key);
    assert(strcmp(key, "good-key-1") == 0);
    assert(find_kv(MUSE_SETTINGS_KEY_GEMINI_KEY) != NULL &&
           strcmp(find_kv(MUSE_SETTINGS_KEY_GEMINI_KEY)->val, "good-key-1") == 0);
    assert(muse_settings_set_gemini_key("") == ESP_FAIL);
    assert(find_kv(MUSE_SETTINGS_KEY_GEMINI_KEY) != NULL &&
           strcmp(find_kv(MUSE_SETTINGS_KEY_GEMINI_KEY)->val, "good-key-1") == 0);
    s_fail_commit = false;

    /* ---- Cartesia WS idle keepalive (0..600 s, default 60 s, NVS persistence & owner wipe) ---- */
    assert(muse_settings_cartesia_idle_s() == MUSE_CARTESIA_IDLE_DEFAULT_S);
    assert(muse_settings_cartesia_idle_s() == 60);
    assert(muse_settings_set_cartesia_idle_s(-1) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_cartesia_idle_s(601) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_set_cartesia_idle_s(9999) == ESP_ERR_INVALID_ARG);
    assert(muse_settings_cartesia_idle_s() == 60);

    /* Explicit 0 s (immediate close) persists across NVS reload */
    assert(muse_settings_set_cartesia_idle_s(0) == ESP_OK);
    assert(muse_settings_cartesia_idle_s() == 0);
    assert(find_kv(MUSE_SETTINGS_KEY_CARTESIA_IDLE_S) != NULL);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_cartesia_idle_s() == 0);

    /* 300 s and 600 s persist across NVS reload */
    assert(muse_settings_set_cartesia_idle_s(300) == ESP_OK);
    assert(muse_settings_cartesia_idle_s() == 300);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_cartesia_idle_s() == 300);

    assert(muse_settings_set_cartesia_idle_s(600) == ESP_OK);
    assert(muse_settings_cartesia_idle_s() == 600);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_cartesia_idle_s() == 600);

    /* Setting back to default (60 s) erases NVS key and reloads cleanly as 60 s */
    assert(muse_settings_set_cartesia_idle_s(60) == ESP_OK);
    assert(muse_settings_cartesia_idle_s() == 60);
    assert(find_kv(MUSE_SETTINGS_KEY_CARTESIA_IDLE_S) == NULL);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_cartesia_idle_s() == 60);

    /* Out-of-range NVS entry falls back safely to default 60 s */
    assert(nvs_set_u16(1, MUSE_SETTINGS_KEY_CARTESIA_IDLE_S, 9999) == ESP_OK);
    memset(&s, 0, sizeof(s));
    assert(muse_settings_init() == ESP_OK);
    assert(muse_settings_cartesia_idle_s() == 60);

    /* Owner wipe resets idle keepalive back to default 60 s */
    assert(muse_settings_set_cartesia_idle_s(180) == ESP_OK);
    assert(muse_settings_cartesia_idle_s() == 180);
    muse_settings_forget_owner();
    assert(muse_settings_cartesia_idle_s() == 60);

    /* NVS commit failure rolls back cartesia_idle_s */
    assert(muse_settings_set_cartesia_idle_s(120) == ESP_OK);
    s_fail_commit = true;
    assert(muse_settings_set_cartesia_idle_s(30) == ESP_FAIL);
    assert(muse_settings_cartesia_idle_s() == 120);
    assert(find_kv(MUSE_SETTINGS_KEY_CARTESIA_IDLE_S) != NULL &&
           find_kv(MUSE_SETTINGS_KEY_CARTESIA_IDLE_S)->u16 == 120);
    assert(muse_settings_set_cartesia_idle_s(60) == ESP_FAIL);
    assert(muse_settings_cartesia_idle_s() == 120);
    assert(find_kv(MUSE_SETTINGS_KEY_CARTESIA_IDLE_S) != NULL &&
           find_kv(MUSE_SETTINGS_KEY_CARTESIA_IDLE_S)->u16 == 120);
    s_fail_commit = false;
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

static atomic_int_fast64_t s_time_offset_us;
static int64_t esp_timer_get_time(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000LL + ts.tv_nsec / 1000LL + (int64_t)atomic_load(&s_time_offset_us);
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
    (void)clear;
    TaskHandle_t h = s_worker_handle;
    pthread_mutex_lock(&h->mu);
    if (h->notified == 0) {
        if (wait == portMAX_DELAY) {
            while (h->notified == 0) {
                pthread_cond_wait(&h->cv, &h->mu);
            }
        } else {
            struct timespec ts;
            clock_gettime(CLOCK_REALTIME, &ts);
            uint64_t ns = (uint64_t)ts.tv_nsec + (uint64_t)wait * 1000000ULL;
            ts.tv_sec += (time_t)(ns / 1000000000ULL);
            ts.tv_nsec = (long)(ns % 1000000000ULL);
            pthread_cond_timedwait(&h->cv, &h->mu, &ts);
        }
    }
    uint32_t n = (uint32_t)h->notified;
    h->notified = 0;
    pthread_mutex_unlock(&h->mu);
    return n;
}

/* ---- Mock esp_random / lwip / esp_tls for Cartesia WS ---- */
static uint32_t s_rng = 0x12345678u;
static uint32_t esp_random(void) {
    s_rng = s_rng * 1664525u + 1013904223u;
    return s_rng;
}

#define F_GETFL 3
#define F_SETFL 4
#define O_NONBLOCK 0x800
static int lwip_fcntl(int fd, int cmd, int val) { (void)fd; (void)cmd; return val; }

#define ESP_TLS_ERR_SSL_WANT_READ -0x6900
#define ESP_TLS_ERR_SSL_WANT_WRITE -0x6880
typedef struct {
    esp_err_t (*crt_bundle_attach)(void *);
    int timeout_ms;
} esp_tls_cfg_t;

typedef struct mock_tls {
    bool connected;
    bool upgraded;
    bool closed;
    bool is_elevenlabs;
    uint8_t tx_buf[16384];
    size_t tx_len;
    size_t tx_parsed;
    uint8_t rx_buf[32768];
    size_t rx_len;
    size_t rx_off;
} esp_tls_t;

static pthread_mutex_t s_ws_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t s_ws_cv = PTHREAD_COND_INITIALIZER;
static int s_ws_connect_calls;
static int s_ws_destroy_calls;
static int s_ws_upgrade_status = 101;
static int s_ws_req_count;
static int s_ws_pong_count;
static int s_ws_cancel_count;
static char s_ws_last_host[64];
static char s_ws_last_upgrade[768];
static char s_ws_req_bodies[8][2048];
static char s_ws_chunk_b64[8][256];
static int s_ws_script_n;
static bool s_ws_stale_close_once;
static bool s_ws_send_ping_first;
static bool s_ws_fragment_chunk;
static bool s_ws_error_mode;
static uint16_t s_ws_close_code;
static bool s_ws_block_on_req;
static bool s_ws_blocked_entered;

static void ws_mock_append_rx(esp_tls_t *t, const void *data, size_t n) {
    assert(t->rx_len + n <= sizeof(t->rx_buf));
    memcpy(t->rx_buf + t->rx_len, data, n);
    t->rx_len += n;
}

static void ws_mock_push_frame(esp_tls_t *t, bool fin, uint8_t opcode, const uint8_t *payload, size_t len) {
    uint8_t hdr[10];
    size_t hl = 0;
    hdr[0] = (uint8_t)((fin ? 0x80u : 0x00u) | (opcode & 0x0fu));
    if (len < 126) {
        hdr[1] = (uint8_t)len;
        hl = 2;
    } else {
        hdr[1] = 126;
        hdr[2] = (uint8_t)(len >> 8);
        hdr[3] = (uint8_t)(len & 0xffu);
        hl = 4;
    }
    ws_mock_append_rx(t, hdr, hl);
    if (len > 0) {
        ws_mock_append_rx(t, payload, len);
    }
}

static void ws_mock_extract_ctx(const char *json, char out[64]) {
    out[0] = '\0';
    const char *p = strstr(json, "\"context_id\":\"");
    if (!p) return;
    p += 14;
    size_t i = 0;
    while (p[i] && p[i] != '"' && i + 1 < 64) {
        out[i] = p[i];
        i++;
    }
    out[i] = '\0';
}

static void ws_mock_process_tx(esp_tls_t *t) {
    if (!t->upgraded) {
        for (size_t i = 0; i + 3 < t->tx_len; i++) {
            if (memcmp(t->tx_buf + i, "\r\n\r\n", 4) == 0) {
                size_t hdr_len = i + 4;
                size_t copy = hdr_len < sizeof(s_ws_last_upgrade) - 1 ? hdr_len : sizeof(s_ws_last_upgrade) - 1;
                memcpy(s_ws_last_upgrade, t->tx_buf, copy);
                s_ws_last_upgrade[copy] = '\0';
                t->tx_parsed = hdr_len;
                t->upgraded = true;
                char resp[128];
                int n = snprintf(resp, sizeof(resp),
                                 "HTTP/1.1 %d %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n",
                                 s_ws_upgrade_status, s_ws_upgrade_status == 101 ? "Switching Protocols" : "Error");
                ws_mock_append_rx(t, resp, (size_t)n);
                break;
            }
        }
        return;
    }

    while (t->tx_len - t->tx_parsed >= 2) {
        const uint8_t *f = t->tx_buf + t->tx_parsed;
        size_t avail = t->tx_len - t->tx_parsed;
        uint8_t opcode = f[0] & 0x0fu;
        bool masked = (f[1] & 0x80u) != 0;
        uint64_t plen = f[1] & 0x7fu;
        size_t off = 2;
        if (plen == 126) {
            if (avail < 4) break;
            plen = ((uint64_t)f[2] << 8) | f[3];
            off = 4;
        } else if (plen == 127) {
            if (avail < 10) break;
            plen = 0;
            for (int i = 0; i < 8; i++) plen = (plen << 8) | f[2 + i];
            off = 10;
        }
        assert(masked); /* RFC 6455: client frames MUST be masked */
        if (avail < off + 4 + plen) break;
        const uint8_t *mask = f + off;
        off += 4;
        char payload[2048];
        size_t copy = plen < sizeof(payload) - 1 ? (size_t)plen : sizeof(payload) - 1;
        for (size_t i = 0; i < copy; i++) {
            payload[i] = (char)(f[off + i] ^ mask[i & 3u]);
        }
        payload[copy] = '\0';
        t->tx_parsed += off + (size_t)plen;

        if (opcode == 0xAu) {
            s_ws_pong_count++;
            continue;
        }
        if (opcode != 0x1u) {
            continue;
        }
        if (strstr(payload, "\"cancel\":true") != NULL) {
            s_ws_cancel_count++;
            continue;
        }
        if (s_ws_stale_close_once) {
            s_ws_stale_close_once = false;
            t->closed = true;
            continue;
        }

        int idx = s_ws_req_count++;
        if (idx < 8) {
            snprintf(s_ws_req_bodies[idx], sizeof(s_ws_req_bodies[idx]), "%s", payload);
        }

        if (t->is_elevenlabs) {
            /* Respond once EOS {"text":""} arrives. */
            if (strcmp(payload, "{\"text\":\"\"}") != 0) {
                continue;
            }
            if (s_ws_block_on_req) {
                s_ws_blocked_entered = true;
                pthread_cond_broadcast(&s_ws_cv);
                continue;
            }
            if (s_ws_error_mode) {
                const char *err_msg =
                    "{\"detail\":{\"status\":\"payment_required\","
                    "\"message\":\"Free users cannot use library voices via the API\"}}";
                ws_mock_push_frame(t, true, 0x1u, (const uint8_t *)err_msg, strlen(err_msg));
                continue;
            }
            if (s_ws_close_code) {
                uint8_t cpay[32];
                cpay[0] = (uint8_t)(s_ws_close_code >> 8);
                cpay[1] = (uint8_t)(s_ws_close_code & 0xffu);
                memcpy(cpay + 2, "model_not_found", 15);
                ws_mock_push_frame(t, true, 0x8u, cpay, 17);
                t->closed = true;
                continue;
            }
            for (int ci = 0; ci < s_ws_script_n; ci++) {
                char msg[512];
                int mn = snprintf(msg, sizeof(msg),
                                  "{\"audio\":\"%s\",\"isFinal\":false,"
                                  "\"normalizedAlignment\":{\"chars\":[\"a\"]}}",
                                  s_ws_chunk_b64[ci]);
                if (ci == 0 && s_ws_fragment_chunk) {
                    size_t half = (size_t)mn / 2;
                    ws_mock_push_frame(t, false, 0x1u, (const uint8_t *)msg, half);
                    if (s_ws_send_ping_first) {
                        s_ws_send_ping_first = false;
                        ws_mock_push_frame(t, true, 0x9u, (const uint8_t *)"ping", 4);
                    }
                    ws_mock_push_frame(t, true, 0x0u, (const uint8_t *)(msg + half), (size_t)mn - half);
                } else {
                    if (ci == 0 && s_ws_send_ping_first) {
                        s_ws_send_ping_first = false;
                        ws_mock_push_frame(t, true, 0x9u, (const uint8_t *)"ping", 4);
                    }
                    ws_mock_push_frame(t, true, 0x1u, (const uint8_t *)msg, (size_t)mn);
                }
            }
            const char *fin_msg = "{\"audio\":null,\"isFinal\":true}";
            ws_mock_push_frame(t, true, 0x1u, (const uint8_t *)fin_msg, strlen(fin_msg));
            continue;
        }

        char ctx[64];
        ws_mock_extract_ctx(payload, ctx);

        if (s_ws_block_on_req) {
            s_ws_blocked_entered = true;
            pthread_cond_broadcast(&s_ws_cv);
            continue;
        }
        if (s_ws_error_mode) {
            char err_msg[256];
            int n = snprintf(err_msg, sizeof(err_msg),
                             "{\"type\":\"error\",\"done\":true,\"status_code\":401,"
                             "\"message\":\"Invalid API key\",\"context_id\":\"%s\"}", ctx);
            ws_mock_push_frame(t, true, 0x1u, (const uint8_t *)err_msg, (size_t)n);
            continue;
        }

        const char *b64 = (idx < s_ws_script_n) ? s_ws_chunk_b64[idx] : s_ws_chunk_b64[0];
        char chunk_msg[512];
        int cn = snprintf(chunk_msg, sizeof(chunk_msg),
                          "{\"type\":\"chunk\",\"data\":\"%s\",\"done\":false,"
                          "\"status_code\":206,\"context_id\":\"%s\"}", b64, ctx);
        if (s_ws_fragment_chunk) {
            size_t half = (size_t)cn / 2;
            ws_mock_push_frame(t, false, 0x1u, (const uint8_t *)chunk_msg, half);
            if (s_ws_send_ping_first) {
                s_ws_send_ping_first = false;
                ws_mock_push_frame(t, true, 0x9u, (const uint8_t *)"ping", 4);
            }
            ws_mock_push_frame(t, true, 0x0u, (const uint8_t *)(chunk_msg + half), (size_t)cn - half);
        } else {
            if (s_ws_send_ping_first) {
                s_ws_send_ping_first = false;
                ws_mock_push_frame(t, true, 0x9u, (const uint8_t *)"ping", 4);
            }
            ws_mock_push_frame(t, true, 0x1u, (const uint8_t *)chunk_msg, (size_t)cn);
        }
        char done_msg[192];
        int dn = snprintf(done_msg, sizeof(done_msg),
                          "{\"type\":\"done\",\"done\":true,\"status_code\":200,\"context_id\":\"%s\"}", ctx);
        ws_mock_push_frame(t, true, 0x1u, (const uint8_t *)done_msg, (size_t)dn);
    }
}

static esp_tls_t *esp_tls_init(void) { return (esp_tls_t *)calloc(1, sizeof(esp_tls_t)); }
static int esp_tls_conn_destroy(esp_tls_t *tls) {
    if (!tls) return 0;
    pthread_mutex_lock(&s_ws_mu);
    s_ws_destroy_calls++;
    pthread_mutex_unlock(&s_ws_mu);
    free(tls);
    return 0;
}
static esp_err_t esp_tls_get_conn_sockfd(esp_tls_t *tls, int *fd) { (void)tls; *fd = 42; return ESP_OK; }
static int network_proxy_tls_connect(const char *host, int hostlen, int port,
                                     const esp_tls_cfg_t *cfg, esp_tls_t *tls) {
    (void)cfg;
    bool is_car = hostlen == (int)strlen("api.cartesia.ai") && memcmp(host, "api.cartesia.ai", (size_t)hostlen) == 0;
    bool is_el = hostlen == (int)strlen("api.elevenlabs.io") && memcmp(host, "api.elevenlabs.io", (size_t)hostlen) == 0;
    assert(is_car || is_el);
    assert(port == 443);
    pthread_mutex_lock(&s_ws_mu);
    s_ws_connect_calls++;
    size_t copy = (size_t)hostlen < sizeof(s_ws_last_host) - 1 ? (size_t)hostlen : sizeof(s_ws_last_host) - 1;
    memcpy(s_ws_last_host, host, copy);
    s_ws_last_host[copy] = '\0';
    tls->connected = true;
    tls->is_elevenlabs = is_el;
    pthread_mutex_unlock(&s_ws_mu);
    return 1;
}
static ssize_t esp_tls_conn_write(esp_tls_t *tls, const void *data, size_t datalen) {
    pthread_mutex_lock(&s_ws_mu);
    if (tls->closed) {
        pthread_mutex_unlock(&s_ws_mu);
        return -1;
    }
    assert(tls->tx_len + datalen <= sizeof(tls->tx_buf));
    memcpy(tls->tx_buf + tls->tx_len, data, datalen);
    tls->tx_len += datalen;
    ws_mock_process_tx(tls);
    pthread_mutex_unlock(&s_ws_mu);
    return (ssize_t)datalen;
}
static ssize_t esp_tls_conn_read(esp_tls_t *tls, void *data, size_t datalen) {
    pthread_mutex_lock(&s_ws_mu);
    if (tls->rx_off < tls->rx_len) {
        size_t rem = tls->rx_len - tls->rx_off;
        size_t take = datalen < rem ? datalen : rem;
        memcpy(data, tls->rx_buf + tls->rx_off, take);
        tls->rx_off += take;
        if (tls->rx_off == tls->rx_len) {
            tls->rx_off = tls->rx_len = 0;
        }
        pthread_mutex_unlock(&s_ws_mu);
        return (ssize_t)take;
    }
    if (tls->closed) {
        pthread_mutex_unlock(&s_ws_mu);
        return 0;
    }
    pthread_mutex_unlock(&s_ws_mu);
    return ESP_TLS_ERR_SSL_WANT_READ;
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
static atomic_int s_stub_provider = MUSE_TTS_PROVIDER_GEMINI;
static atomic_int s_stub_gain_db = MUSE_TTS_GAIN_DEFAULT;
static atomic_int s_stub_cartesia_idle_s = MUSE_CARTESIA_IDLE_DEFAULT_S;
static atomic_uint_fast32_t s_stub_ckey_gen = 1;
static char s_stub_ckey[MUSE_CARTESIA_KEY_MAX + 1];
static char s_stub_cvoice[MUSE_CARTESIA_VOICE_MAX + 1] = "Aiko";
static char s_stub_cmodel[MUSE_TTS_MODEL_MAX + 1] = "sonic-3.6";
static char s_stub_ekey[MUSE_ELEVENLABS_KEY_MAX + 1];
static char s_stub_evoice[MUSE_ELEVENLABS_VOICE_MAX + 1] = "Morioki";
static char s_stub_emodel[MUSE_TTS_MODEL_MAX + 1] = "eleven_flash_v2_5";

muse_cloud_tts_provider_t muse_settings_tts_provider(void) { return (muse_cloud_tts_provider_t)atomic_load(&s_stub_provider); }
int muse_settings_tts_gain_db(void) { return atomic_load(&s_stub_gain_db); }
void muse_settings_gemini_key(char out[MUSE_GEMINI_KEY_MAX + 1]) { strcpy(out, "dummy-" "gemini-" "key"); }
void muse_settings_tts_voice(char out[MUSE_TTS_VOICE_MAX + 1]) { strcpy(out, "Kore"); }
void muse_settings_tts_model(char out[MUSE_TTS_MODEL_MAX + 1]) { strcpy(out, "gemini-3.8-flash-lite-tts"); }
void muse_settings_cartesia_key(char out[MUSE_CARTESIA_KEY_MAX + 1]) {
    pthread_mutex_lock(&s_ws_mu);
    strcpy(out, s_stub_ckey);
    pthread_mutex_unlock(&s_ws_mu);
}
size_t muse_settings_cartesia_key_len(void) {
    pthread_mutex_lock(&s_ws_mu);
    size_t n = strlen(s_stub_ckey);
    pthread_mutex_unlock(&s_ws_mu);
    return n;
}
uint32_t muse_settings_cartesia_key_gen(void) { return (uint32_t)atomic_load(&s_stub_ckey_gen); }
void muse_settings_cartesia_voice(char out[MUSE_CARTESIA_VOICE_MAX + 1]) { strcpy(out, s_stub_cvoice); }
void muse_settings_cartesia_model(char out[MUSE_TTS_MODEL_MAX + 1]) { strcpy(out, s_stub_cmodel); }
int muse_settings_cartesia_idle_s(void) { return atomic_load(&s_stub_cartesia_idle_s); }
void muse_settings_elevenlabs_key(char out[MUSE_ELEVENLABS_KEY_MAX + 1]) {
    pthread_mutex_lock(&s_ws_mu);
    strcpy(out, s_stub_ekey);
    pthread_mutex_unlock(&s_ws_mu);
}
size_t muse_settings_elevenlabs_key_len(void) {
    pthread_mutex_lock(&s_ws_mu);
    size_t n = strlen(s_stub_ekey);
    pthread_mutex_unlock(&s_ws_mu);
    return n;
}
void muse_settings_elevenlabs_voice(char out[MUSE_ELEVENLABS_VOICE_MAX + 1]) { strcpy(out, s_stub_evoice); }
void muse_settings_elevenlabs_model(char out[MUSE_TTS_MODEL_MAX + 1]) { strcpy(out, s_stub_emodel); }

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
    size_t gate_at;             /* pause mid-body at this offset until s_sse_gate_open */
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
static char s_http_last_url[256];
static char s_http_last_content_type[64];
static char s_http_last_accept[64];
static char s_http_last_api_key[128];
static bool s_gate_open;
static bool s_chunk1_entered;
static bool s_sse_gate_open;
static bool s_sse_gate_entered;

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
    assert(cfg->url != NULL);
    pthread_mutex_lock(&s_mock_mu);
    snprintf(s_http_last_url, sizeof(s_http_last_url), "%s", cfg->url);
    s_http_last_content_type[0] = '\0';
    s_http_last_accept[0] = '\0';
    s_http_last_api_key[0] = '\0';
    pthread_mutex_unlock(&s_mock_mu);
    struct mock_http_client *c = (struct mock_http_client *)calloc(1, sizeof(*c));
    c->cur_resp = -1;
    return c;
}
static esp_err_t esp_http_client_set_header(esp_http_client_handle_t c, const char *k, const char *v) {
    (void)c;
    pthread_mutex_lock(&s_mock_mu);
    if (strcmp(k, "Content-Type") == 0) {
        snprintf(s_http_last_content_type, sizeof(s_http_last_content_type), "%s", v);
    } else if (strcmp(k, "Accept") == 0) {
        snprintf(s_http_last_accept, sizeof(s_http_last_accept), "%s", v);
    } else if (strcmp(k, "x-goog-api-key") == 0) {
        snprintf(s_http_last_api_key, sizeof(s_http_last_api_key), "%s", v);
    }
    pthread_mutex_unlock(&s_mock_mu);
    return ESP_OK;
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
    if (r->gate_at > 0 && c->rx_off == r->gate_at && !s_sse_gate_open) {
        s_sse_gate_entered = true;
        pthread_cond_broadcast(&s_mock_cv);
        pthread_mutex_unlock(&s_mock_mu);
        vTaskDelay(5);
        return -ESP_ERR_HTTP_EAGAIN;
    }
    if (c->rx_off >= r->body_len) {
        c->eof_complete = r->complete;
        pthread_mutex_unlock(&s_mock_mu);
        return 0;
    }
    size_t limit = (r->gate_at > 0 && c->rx_off < r->gate_at && !s_sse_gate_open)
                   ? r->gate_at : r->body_len;
    size_t rem = limit - c->rx_off;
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
    s_sse_gate_open = false;
    s_sse_gate_entered = false;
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

static size_t drain_until_done_rate(int16_t *dst, size_t cap, muse_cloud_tts_status_t *out_st, int expected_rate) {
    size_t total = 0;
    for (int iter = 0; iter < 5000; iter++) {
        muse_cloud_tts_status_t st = muse_cloud_tts_status();
        int rate = 0;
        size_t got = 0;
        while ((got = muse_cloud_tts_read_pcm(dst + total, cap - total, &rate)) > 0) {
            assert(rate == expected_rate);
            total += got;
            assert(total <= cap);
        }
        if (st != MUSE_CLOUD_TTS_RUNNING) {
            *out_st = st;
            return total;
        }
        vTaskDelay(2);
    }
    assert(0 && "timeout waiting for TTS job");
    return 0;
}

static size_t drain_until_done(int16_t *dst, size_t cap, muse_cloud_tts_status_t *out_st) {
    return drain_until_done_rate(dst, cap, out_st, 24000);
}

static void reset_ws_mock(void) {
    pthread_mutex_lock(&s_ws_mu);
    s_ws_upgrade_status = 101;
    s_ws_req_count = 0;
    s_ws_pong_count = 0;
    s_ws_cancel_count = 0;
    memset(s_ws_req_bodies, 0, sizeof(s_ws_req_bodies));
    s_ws_stale_close_once = false;
    s_ws_send_ping_first = false;
    s_ws_fragment_chunk = false;
    s_ws_error_mode = false;
    s_ws_close_code = 0;
    s_ws_block_on_req = false;
    s_ws_blocked_entered = false;
    pthread_mutex_unlock(&s_ws_mu);
}

int main(int argc, char **argv) {
    assert(argc == 6);
    const char *b64_0 = argv[1];
    const char *b64_1 = argv[2];
    const char *b64_2 = argv[3];
    size_t chunk_samples = (size_t)strtoul(argv[4], NULL, 10);
    const char *b64_gain = argv[5];

    assert(muse_cloud_tts_init());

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

    assert(muse_cloud_tts_start(reply, reply_len));

    /* Wait until consumer receives chunk 0 PCM while chunk 1 is still blocked at gate. */
    int16_t buf[1024];
    size_t read0 = 0;
    for (int iter = 0; iter < 1000 && read0 < chunk_samples; iter++) {
        int rate = 0;
        read0 += muse_cloud_tts_read_pcm(buf + read0, chunk_samples - read0, &rate);
        if (read0 < chunk_samples) vTaskDelay(2);
    }
    assert(read0 == chunk_samples);
    assert(muse_cloud_tts_status() == MUSE_CLOUD_TTS_RUNNING);
    assert(muse_cloud_tts_spoken_bytes() == c0_cur);

    /* Verify worker already entered chunk 1 while we read chunk 0, then release gate. */
    pthread_mutex_lock(&s_mock_mu);
    while (!s_chunk1_entered) {
        pthread_cond_wait(&s_mock_cv, &s_mock_mu);
    }
    s_gate_open = true;
    pthread_cond_broadcast(&s_mock_cv);
    pthread_mutex_unlock(&s_mock_mu);

    muse_cloud_tts_status_t st = MUSE_CLOUD_TTS_IDLE;
    size_t read_rest = drain_until_done(buf + read0, 1024 - read0, &st);
    assert(st == MUSE_CLOUD_TTS_DONE_OK);
    assert(read0 + read_rest == chunk_samples * 3);
    assert(muse_cloud_tts_spoken_bytes() == reply_len);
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

    assert(muse_cloud_tts_start(reply, reply_len));
    size_t got2 = drain_until_done(buf, 1024, &st);
    assert(st == MUSE_CLOUD_TTS_DONE_OK);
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

    assert(muse_cloud_tts_start(reply, reply_len));
    size_t got3 = drain_until_done(buf, 1024, &st);
    assert(st == MUSE_CLOUD_TTS_DONE_ERROR);
    assert(got3 == chunk_samples);          /* chunk 0 audio was still delivered */
    assert(muse_cloud_tts_spoken_bytes() == c0_cur); /* exact byte offset for silent remainder */
    assert(s_req_count == 2);               /* chunk 2 was NOT requested */

    /* ---- Test 4: First-chunk error (chunk 0 HTTP 403) -> 0 audio, 0 spoken bytes ---- */
    reset_mock(3);
    s_resps[0].status = 403;
    strcpy(s_resps[0].body, "{\"error\":{\"code\":403,\"status\":\"PERMISSION_DENIED\"}}");
    s_resps[0].body_len = strlen(s_resps[0].body);
    s_resps[0].complete = true;
    set_sse_pcm_resp(1, b64_1);

    assert(muse_cloud_tts_start(reply, reply_len));
    size_t got4 = drain_until_done(buf, 1024, &st);
    assert(st == MUSE_CLOUD_TTS_DONE_ERROR);
    assert(got4 == 0);
    assert(muse_cloud_tts_spoken_bytes() == 0);
    assert(s_req_count == 1);               /* chunk 1 was NOT requested */

    /* ---- Test 5: Talk button barge-in / cancel while chunk 1 is streaming ---- */
    reset_mock(3);
    set_sse_pcm_resp(0, b64_0);
    s_resps[1].status = 200;
    s_resps[1].block_on_read = true;
    set_sse_pcm_resp(2, b64_2);

    assert(muse_cloud_tts_start(reply, reply_len));
    /* Wait until chunk 1 enters read loop, then cancel immediately. */
    pthread_mutex_lock(&s_mock_mu);
    while (!s_chunk1_entered) {
        pthread_cond_wait(&s_mock_cv, &s_mock_mu);
    }
    pthread_mutex_unlock(&s_mock_mu);

    muse_cloud_tts_cancel();
    assert(muse_cloud_tts_status() == MUSE_CLOUD_TTS_IDLE);
    assert(muse_cloud_tts_read_pcm(buf, 64, NULL) == 0);
    assert(muse_cloud_tts_spoken_bytes() == 0);

    /* Wait briefly for worker to unwind, then verify a fresh job works cleanly. */
    vTaskDelay(30);
    assert(s_req_count == 2); /* chunk 2 was never requested */

    reset_mock(1);
    set_sse_pcm_resp(0, b64_0);
    const char *short_reply = "了解しました。";
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got5 = drain_until_done(buf, 1024, &st);
    assert(st == MUSE_CLOUD_TTS_DONE_OK);
    assert(got5 == chunk_samples);
    assert(muse_cloud_tts_spoken_bytes() == strlen(short_reply));

    /* ---- Test 6: Whitespace-only input rejected before waking worker ---- */
    reset_mock(1);
    const char *ws = "  \n\t\xe3\x80\x80 \r\n";
    assert(!muse_cloud_tts_start(ws, strlen(ws)));
    assert(s_req_count == 0);

    /* ---- Test 7: Cartesia WS multi-chunk streaming, fragmented frame + server Ping/Pong ---- */
    atomic_store(&s_stub_provider, MUSE_TTS_PROVIDER_CARTESIA);
    pthread_mutex_lock(&s_ws_mu);
    snprintf(s_stub_ckey, sizeof(s_stub_ckey), "%s%s%s", "sk", "_car_", "000000000000000000000000");
    atomic_fetch_add(&s_stub_ckey_gen, 1);
    snprintf(s_ws_chunk_b64[0], sizeof(s_ws_chunk_b64[0]), "%s", b64_0);
    snprintf(s_ws_chunk_b64[1], sizeof(s_ws_chunk_b64[1]), "%s", b64_1);
    snprintf(s_ws_chunk_b64[2], sizeof(s_ws_chunk_b64[2]), "%s", b64_2);
    s_ws_script_n = 3;
    s_ws_connect_calls = 0;
    s_ws_destroy_calls = 0;
    pthread_mutex_unlock(&s_ws_mu);
    reset_ws_mock();
    s_ws_fragment_chunk = true;
    s_ws_send_ping_first = true;

    assert(muse_cloud_tts_start(reply, reply_len));
    size_t got7 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_OK);
    assert(got7 == chunk_samples * 3);
    assert(muse_cloud_tts_spoken_bytes() == reply_len);
    assert(s_ws_connect_calls == 1);
    assert(s_ws_destroy_calls == 0);   /* persistent WS stays open! */
    assert(s_ws_req_count == 3);
    assert(s_ws_pong_count == 1);      /* server Ping answered with Pong */
    assert(strstr(s_ws_last_upgrade, "X-API-Key: sk" "_car_" "000000000000000000000000\r\n") != NULL);
    assert(strstr(s_ws_req_bodies[0], "\"sample_rate\":16000") != NULL);
    assert(strstr(s_ws_req_bodies[0], "\"encoding\":\"pcm_s16le\"") != NULL);
    assert(strstr(s_ws_req_bodies[0], "\"language\":\"ja\"") != NULL);
    assert(strstr(s_ws_req_bodies[0], "498e7f37-7fa3-4e2c-b8e2-8b6e9276f956") != NULL);

    /* ---- Test 8: Persistent WS reused on second reply (0 extra connects) ---- */
    reset_ws_mock();
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got8 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_OK);
    assert(got8 == chunk_samples);
    assert(s_ws_connect_calls == 1);   /* STILL 1: zero reconnect latency! */
    assert(s_ws_destroy_calls == 0);

    /* ---- Test 9: Stale persistent WS closes on write/read -> reconnects fresh once ---- */
    reset_ws_mock();
    s_ws_stale_close_once = true;
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got9 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_OK);
    assert(got9 == chunk_samples);
    assert(s_ws_connect_calls == 2);   /* 1 fresh reconnect */
    assert(s_ws_destroy_calls == 1);

    /* ---- Test 10: Cartesia API error -> DONE_ERROR, 0 samples, closes WS ---- */
    reset_ws_mock();
    s_ws_error_mode = true;
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got10 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_ERROR);
    assert(got10 == 0);
    assert(muse_cloud_tts_spoken_bytes() == 0);
    assert(s_ws_destroy_calls == 2);

    /* ---- Test 11: Empty Cartesia API key -> DONE_ERROR without connecting ---- */
    reset_ws_mock();
    pthread_mutex_lock(&s_ws_mu);
    s_stub_ckey[0] = '\0';
    atomic_fetch_add(&s_stub_ckey_gen, 1);
    pthread_mutex_unlock(&s_ws_mu);
    int connects_before = s_ws_connect_calls;
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got11 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_ERROR);
    assert(got11 == 0);
    assert(s_ws_connect_calls == connects_before);

    /* ---- Test 12: Cartesia barge-in cancel sends cancel frame & recovers cleanly ---- */
    reset_ws_mock();
    pthread_mutex_lock(&s_ws_mu);
    snprintf(s_stub_ckey, sizeof(s_stub_ckey), "%s%s%s", "sk", "_car_", "000000000000000000000000");
    atomic_fetch_add(&s_stub_ckey_gen, 1);
    s_ws_block_on_req = true;
    pthread_mutex_unlock(&s_ws_mu);
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    pthread_mutex_lock(&s_ws_mu);
    while (!s_ws_blocked_entered) {
        pthread_cond_wait(&s_ws_cv, &s_ws_mu);
    }
    pthread_mutex_unlock(&s_ws_mu);
    muse_cloud_tts_cancel();
    assert(muse_cloud_tts_status() == MUSE_CLOUD_TTS_IDLE);
    vTaskDelay(30);
    assert(s_ws_cancel_count == 1);

    /* Fresh Cartesia job after cancel works and leaves WS open */
    reset_ws_mock();
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got12 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_OK);
    assert(got12 == chunk_samples);
    int destroys_before_switch = s_ws_destroy_calls;

    /* ---- Test 13: Switching back to Gemini closes Cartesia WS and runs Gemini ---- */
    atomic_store(&s_stub_provider, MUSE_TTS_PROVIDER_GEMINI);
    reset_mock(1);
    set_sse_pcm_resp(0, b64_0);
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got13 = drain_until_done(buf, 1024, &st);
    assert(st == MUSE_CLOUD_TTS_DONE_OK);
    assert(got13 == chunk_samples);
    assert(s_ws_destroy_calls == destroys_before_switch + 1);

    /* ---- Test 14: ElevenLabs WS multi-chunk streaming, fragmented frame + Ping/Pong ---- */
    atomic_store(&s_stub_provider, MUSE_TTS_PROVIDER_ELEVENLABS);
    pthread_mutex_lock(&s_ws_mu);
    snprintf(s_stub_ekey, sizeof(s_stub_ekey), "%s%s%s", "sk", "_el_", "000000000000000000000000");
    snprintf(s_ws_chunk_b64[0], sizeof(s_ws_chunk_b64[0]), "%s", b64_0);
    snprintf(s_ws_chunk_b64[1], sizeof(s_ws_chunk_b64[1]), "%s", b64_1);
    snprintf(s_ws_chunk_b64[2], sizeof(s_ws_chunk_b64[2]), "%s", b64_2);
    s_ws_script_n = 3;
    s_ws_connect_calls = 0;
    s_ws_destroy_calls = 0;
    pthread_mutex_unlock(&s_ws_mu);
    reset_ws_mock();
    s_ws_fragment_chunk = true;
    s_ws_send_ping_first = true;

    assert(muse_cloud_tts_start(reply, reply_len));
    size_t got14 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_OK);
    assert(got14 == chunk_samples * 3);
    assert(muse_cloud_tts_spoken_bytes() == reply_len);
    assert(s_ws_connect_calls == 1);
    assert(s_ws_destroy_calls == 1);   /* closed cleanly after stream completes */
    assert(strcmp(s_ws_last_host, "api.elevenlabs.io") == 0);
    assert(s_ws_pong_count == 1);      /* server Ping answered with Pong */
    assert(strstr(s_ws_last_upgrade,
        "GET /v1/text-to-speech/8EkOjt4xTPGMclNlh1pk/stream-input"
        "?model_id=eleven_flash_v2_5&output_format=pcm_16000&auto_mode=true&language_code=ja HTTP/1.1\r\n") != NULL);
    assert(strstr(s_ws_last_upgrade, "xi-api-key: sk" "_el_" "000000000000000000000000\r\n") != NULL);
    /* Frames sent: BOS + 3 sentence chunks + EOS = 5 */
    assert(s_ws_req_count == 5);
    assert(strcmp(s_ws_req_bodies[0], "{\"text\":\" \"}") == 0);
    assert(strstr(s_ws_req_bodies[1], "\"flush\":true") != NULL);
    assert(strstr(s_ws_req_bodies[1], "はい、わかりました。") != NULL);
    assert(strstr(s_ws_req_bodies[2], "\"try_trigger_generation\":true") != NULL);
    assert(strstr(s_ws_req_bodies[3], "\"try_trigger_generation\":true") != NULL);
    assert(strcmp(s_ws_req_bodies[4], "{\"text\":\"\"}") == 0);

    /* ---- Test 15: ElevenLabs HTTP 401 upgrade rejection -> DONE_ERROR, 0 samples ---- */
    reset_ws_mock();
    s_ws_upgrade_status = 401;
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got15 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_ERROR);
    assert(got15 == 0);
    assert(muse_cloud_tts_spoken_bytes() == 0);

    /* ---- Test 16: ElevenLabs in-band JSON error (e.g. 402 library voice on Free) ---- */
    reset_ws_mock();
    s_ws_error_mode = true;
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got16 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_ERROR);
    assert(got16 == 0);
    assert(muse_cloud_tts_spoken_bytes() == 0);

    /* ---- Test 17: ElevenLabs abnormal WS close (1008 model_not_found) -> DONE_ERROR ---- */
    reset_ws_mock();
    s_ws_close_code = 1008;
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got17 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_ERROR);
    assert(got17 == 0);
    assert(muse_cloud_tts_spoken_bytes() == 0);

    /* ---- Test 18: Empty ElevenLabs API key -> DONE_ERROR without connecting ---- */
    reset_ws_mock();
    pthread_mutex_lock(&s_ws_mu);
    s_stub_ekey[0] = '\0';
    pthread_mutex_unlock(&s_ws_mu);
    int el_connects_before = s_ws_connect_calls;
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got18 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_ERROR);
    assert(got18 == 0);
    assert(s_ws_connect_calls == el_connects_before);

    /* ---- Test 19: ElevenLabs barge-in cancel closes WS cleanly & recovers ---- */
    reset_ws_mock();
    pthread_mutex_lock(&s_ws_mu);
    snprintf(s_stub_ekey, sizeof(s_stub_ekey), "%s%s%s", "sk", "_el_", "000000000000000000000000");
    s_ws_script_n = 1;
    s_ws_block_on_req = true;
    pthread_mutex_unlock(&s_ws_mu);
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    pthread_mutex_lock(&s_ws_mu);
    while (!s_ws_blocked_entered) {
        pthread_cond_wait(&s_ws_cv, &s_ws_mu);
    }
    pthread_mutex_unlock(&s_ws_mu);
    muse_cloud_tts_cancel();
    assert(muse_cloud_tts_status() == MUSE_CLOUD_TTS_IDLE);
    vTaskDelay(30);

    reset_ws_mock();
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got19 = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_OK);
    assert(got19 == chunk_samples);

    /* ---- Test 20: Switching Cartesia -> ElevenLabs closes persistent Cartesia WS ---- */
    atomic_store(&s_stub_provider, MUSE_TTS_PROVIDER_CARTESIA);
    reset_ws_mock();
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got20a = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_OK && got20a == chunk_samples);
    int destroys_before_el = s_ws_destroy_calls;

    atomic_store(&s_stub_provider, MUSE_TTS_PROVIDER_ELEVENLABS);
    reset_ws_mock();
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got20b = drain_until_done_rate(buf, 1024, &st, 16000);
    assert(st == MUSE_CLOUD_TTS_DONE_OK && got20b == chunk_samples);
    /* +1 for closing persistent Cartesia WS, +1 for closing ElevenLabs WS after done */
    assert(s_ws_destroy_calls == destroys_before_el + 2);

    /* ---- Test 21: Playback gain & soft clipping applied identically across all 3 providers ---- */
    static const int16_t raw_gain_samples[8] = {
        0, 1000, -1000, 10000, -10000, 20000, 32767, -32768
    };
    const int gain_levels[3] = { 0, 6, 12 };
    const muse_cloud_tts_provider_t providers[3] = {
        MUSE_TTS_PROVIDER_GEMINI,
        MUSE_TTS_PROVIDER_CARTESIA,
        MUSE_TTS_PROVIDER_ELEVENLABS,
    };
    const int expected_rates[3] = { 24000, 16000, 16000 };

    for (int gi = 0; gi < 3; gi++) {
        int db = gain_levels[gi];
        atomic_store(&s_stub_gain_db, db);
        int16_t expected[8];
        memcpy(expected, raw_gain_samples, sizeof(expected));
        muse_tts_apply_gain_pcm(expected, 8, db);

        for (int pi = 0; pi < 3; pi++) {
            atomic_store(&s_stub_provider, providers[pi]);
            if (providers[pi] == MUSE_TTS_PROVIDER_GEMINI) {
                reset_mock(1);
                set_sse_pcm_resp(0, b64_gain);
            } else {
                pthread_mutex_lock(&s_ws_mu);
                snprintf(s_ws_chunk_b64[0], sizeof(s_ws_chunk_b64[0]), "%s", b64_gain);
                s_ws_script_n = 1;
                pthread_mutex_unlock(&s_ws_mu);
                reset_ws_mock();
            }
            assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
            int16_t got_buf[32];
            size_t got_n = drain_until_done_rate(got_buf, 32, &st, expected_rates[pi]);
            assert(st == MUSE_CLOUD_TTS_DONE_OK);
            assert(got_n == 8);
            assert(memcmp(got_buf, expected, sizeof(expected)) == 0);
            if (db == 0) {
                assert(memcmp(got_buf, raw_gain_samples, sizeof(raw_gain_samples)) == 0);
            } else if (db == 6) {
                assert(got_buf[1] == 1995 && got_buf[2] == -1995);
                assert(got_buf[5] > 24576 && got_buf[5] < 32767);
                assert(got_buf[6] > got_buf[5] && got_buf[6] < 32767);
                assert(got_buf[7] == -got_buf[6]);
            } else if (db == 12) {
                assert(got_buf[1] == 3981 && got_buf[2] == -3981);
                assert(got_buf[6] > 31500 && got_buf[6] < 32767);
                assert(got_buf[7] == -got_buf[6]);
            }
        }
    }

    /* ---- Test 22: Intra-response Gemini SSE streaming (SSE event #1 plays while #2/#3 are gated) ---- */
    atomic_store(&s_stub_provider, MUSE_TTS_PROVIDER_GEMINI);
    atomic_store(&s_stub_gain_db, 0);
    reset_mock(1);
    {
        mock_resp_t *r = &s_resps[0];
        r->status = 200;
        r->complete = true;
        int n1 = snprintf(
            r->body, sizeof(r->body),
            ": keep-alive \"ping\" {ignored}\r\n"
            "event: message\r\n"
            "id: 1\r\n"
            "data: {\"candidates\":[{\"content\":{\"parts\":[{\"inlineData\":"
            "{\"mimeType\":\"audio/L16;codec=pcm;rate=24000\",\"data\":\"%s\"}}]}}]}\r\n\r\n",
            b64_0);
        assert(n1 > 0 && (size_t)n1 < sizeof(r->body));
        r->gate_at = (size_t)n1;
        int n2 = snprintf(
            r->body + n1, sizeof(r->body) - (size_t)n1,
            "data: {\"candidates\":[{\"content\":{\"parts\":[{\"inlineData\":"
            "{\"mimeType\":\"audio/L16;codec=pcm;rate=24000\",\"data\":\"%s\"}}]}}]}\r\n\r\n"
            "data: {\"candidates\":[{\"content\":{\"parts\":[{\"inlineData\":"
            "{\"mimeType\":\"audio/L16;codec=pcm;rate=24000\",\"data\":\"%s\"}}]}}]}\r\n\r\n"
            "data: [DONE]\r\n\r\n",
            b64_1, b64_2);
        assert(n2 > 0 && (size_t)(n1 + n2) < sizeof(r->body));
        r->body_len = (size_t)(n1 + n2);
    }

    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t sse_read0 = 0;
    for (int iter = 0; iter < 1000 && sse_read0 < chunk_samples; iter++) {
        int rate = 0;
        size_t got = muse_cloud_tts_read_pcm(buf + sse_read0, chunk_samples - sse_read0, &rate);
        if (got > 0) {
            assert(rate == 24000);
            sse_read0 += got;
        } else {
            vTaskDelay(2);
        }
    }
    /* SSE event #1's PCM is already decoded & readable while SSE events #2/#3 are still blocked! */
    assert(sse_read0 == chunk_samples);
    assert(buf[0] == 100 && buf[chunk_samples - 1] == (int16_t)(100 + chunk_samples - 1));
    assert(muse_cloud_tts_status() == MUSE_CLOUD_TTS_RUNNING);

    pthread_mutex_lock(&s_mock_mu);
    while (!s_sse_gate_entered) {
        pthread_cond_wait(&s_mock_cv, &s_mock_mu);
    }
    assert(strcmp(s_http_last_url,
                  "https://generativelanguage.googleapis.com/v1beta/models/"
                  "gemini-3.8-flash-lite-tts:streamGenerateContent?alt=sse") == 0);
    assert(strcmp(s_http_last_content_type, "application/json") == 0);
    assert(strcmp(s_http_last_accept, "text/event-stream") == 0);
    assert(strcmp(s_http_last_api_key, "dummy-" "gemini-" "key") == 0);
    s_sse_gate_open = true;
    pthread_cond_broadcast(&s_mock_cv);
    pthread_mutex_unlock(&s_mock_mu);

    size_t sse_read_rest = drain_until_done(buf + sse_read0, 1024 - sse_read0, &st);
    assert(st == MUSE_CLOUD_TTS_DONE_OK);
    assert(sse_read0 + sse_read_rest == chunk_samples * 3);
    assert(buf[chunk_samples] == 200);
    assert(buf[chunk_samples * 2] == 300);
    assert(s_req_count == 1);

    /* ---- Test 23: HTTP 200 mid-stream SSE error stops cleanly and reports DONE_ERROR ---- */
    reset_mock(3);
    {
        mock_resp_t *r = &s_resps[0];
        r->status = 200;
        r->complete = true;
        int n = snprintf(
            r->body, sizeof(r->body),
            "data: {\"candidates\":[{\"content\":{\"parts\":[{\"inlineData\":"
            "{\"mimeType\":\"audio/L16;rate=24000\",\"data\":\"%s\"}}]}}]}\r\n\r\n"
            "data: {\"error\":{\"code\":500,\"status\":\"INTERNAL\",\"message\":\"backend error\"}}\r\n\r\n",
            b64_0);
        assert(n > 0 && (size_t)n < sizeof(r->body));
        r->body_len = (size_t)n;
    }
    set_sse_pcm_resp(1, b64_1);
    set_sse_pcm_resp(2, b64_2);

    assert(muse_cloud_tts_start(reply, reply_len));
    size_t got23 = drain_until_done(buf, 1024, &st);
    assert(st == MUSE_CLOUD_TTS_DONE_ERROR);
    assert(got23 == chunk_samples);  /* audio before error still played */
    assert(s_req_count == 1);        /* did not request subsequent sentence chunks */

    /* ---- Test 24: HTTP 200 SSE error without status field -> DONE_ERROR, 0 samples ---- */
    reset_mock(1);
    {
        mock_resp_t *r = &s_resps[0];
        r->status = 200;
        r->complete = true;
        int n = snprintf(
            r->body, sizeof(r->body),
            "data: {\"error\":{\"code\":429,\"message\":\"quota exceeded\"}}\r\n\r\n");
        assert(n > 0 && (size_t)n < sizeof(r->body));
        r->body_len = (size_t)n;
    }
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    size_t got24 = drain_until_done(buf, 1024, &st);
    assert(st == MUSE_CLOUD_TTS_DONE_ERROR);
    assert(got24 == 0);

    /* ---- Test 25: Cartesia WS default 60 s idle keepalive keeps before 60 s and closes at >= 60 s ---- */
    atomic_store(&s_stub_provider, MUSE_TTS_PROVIDER_CARTESIA);
    atomic_store(&s_stub_cartesia_idle_s, MUSE_CARTESIA_IDLE_DEFAULT_S);
    atomic_store(&s_time_offset_us, 0);
    pthread_mutex_lock(&s_ws_mu);
    snprintf(s_ws_chunk_b64[0], sizeof(s_ws_chunk_b64[0]), "%s", b64_0);
    s_ws_script_n = 1;
    pthread_mutex_unlock(&s_ws_mu);
    reset_ws_mock();
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    assert(drain_until_done_rate(buf, 1024, &st, 16000) == chunk_samples && st == MUSE_CLOUD_TTS_DONE_OK);
    int conn25 = s_ws_connect_calls;
    int dest25 = s_ws_destroy_calls;

    /* Advance 50 s (< 60 s) and let one idle poll tick run: connection stays open and is reused */
    atomic_fetch_add(&s_time_offset_us, 50LL * 1000000LL);
    vTaskDelay(650);
    assert(s_ws_destroy_calls == dest25);
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    assert(drain_until_done_rate(buf, 1024, &st, 16000) == chunk_samples && st == MUSE_CLOUD_TTS_DONE_OK);
    assert(s_ws_connect_calls == conn25);

    /* Advance 61 s (>= 60 s): idle tick closes the WebSocket */
    atomic_fetch_add(&s_time_offset_us, 61LL * 1000000LL);
    for (int i = 0; i < 40 && s_ws_destroy_calls == dest25; i++) {
        vTaskDelay(50);
    }
    assert(s_ws_destroy_calls == dest25 + 1);

    /* ---- Test 26: Custom Cartesia WS idle keepalive (300 s) holds past 60 s and closes at 300 s ---- */
    atomic_store(&s_stub_cartesia_idle_s, 300);
    reset_ws_mock();
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    assert(drain_until_done_rate(buf, 1024, &st, 16000) == chunk_samples && st == MUSE_CLOUD_TTS_DONE_OK);
    int dest26 = s_ws_destroy_calls;
    atomic_fetch_add(&s_time_offset_us, 120LL * 1000000LL);
    vTaskDelay(650);
    assert(s_ws_destroy_calls == dest26);
    atomic_fetch_add(&s_time_offset_us, 185LL * 1000000LL);
    for (int i = 0; i < 40 && s_ws_destroy_calls == dest26; i++) {
        vTaskDelay(50);
    }
    assert(s_ws_destroy_calls == dest26 + 1);

    /* ---- Test 27: idle_s == 0 closes Cartesia WS immediately after reply (no 500 ms idle wait) ---- */
    atomic_store(&s_stub_cartesia_idle_s, 0);
    reset_ws_mock();
    int conn27 = s_ws_connect_calls;
    int dest27 = s_ws_destroy_calls;
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    assert(drain_until_done_rate(buf, 1024, &st, 16000) == chunk_samples && st == MUSE_CLOUD_TTS_DONE_OK);
    for (int i = 0; i < 20 && s_ws_destroy_calls == dest27; i++) {
        vTaskDelay(10);
    }
    assert(s_ws_connect_calls == conn27 + 1);
    assert(s_ws_destroy_calls == dest27 + 1);
    /* Next reply opens a fresh connection and closes it again */
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    assert(drain_until_done_rate(buf, 1024, &st, 16000) == chunk_samples && st == MUSE_CLOUD_TTS_DONE_OK);
    for (int i = 0; i < 20 && s_ws_destroy_calls == dest27 + 1; i++) {
        vTaskDelay(10);
    }
    assert(s_ws_connect_calls == conn27 + 2);
    assert(s_ws_destroy_calls == dest27 + 2);

    /* ---- Test 28: muse_cloud_tts_close_idle() (screen-off / rest) closes immediately before timeout ---- */
    atomic_store(&s_stub_cartesia_idle_s, 300);
    reset_ws_mock();
    int dest28 = s_ws_destroy_calls;
    assert(muse_cloud_tts_start(short_reply, strlen(short_reply)));
    assert(drain_until_done_rate(buf, 1024, &st, 16000) == chunk_samples && st == MUSE_CLOUD_TTS_DONE_OK);
    vTaskDelay(20);
    assert(s_ws_destroy_calls == dest28);
    muse_cloud_tts_close_idle();
    for (int i = 0; i < 20 && s_ws_destroy_calls == dest28; i++) {
        vTaskDelay(10);
    }
    assert(s_ws_destroy_calls == dest28 + 1);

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
                    "freertos/FreeRTOS.h", "freertos/semphr.h", "freertos/task.h"):
            if hdr == "freertos/task.h":
                (inc / hdr).write_text(
                    "#ifndef pdPASS\n#define pdPASS 1\n#endif\n"
                    "static inline void vTaskDelete(void *t) { (void)t; }\n"
                    "static inline int xTaskCreate(void (*f)(void *), const char *n, uint32_t s, void *p, int pr, void *h) {\n"
                    "    (void)f; (void)n; (void)s; (void)p; (void)pr; (void)h; return pdPASS;\n}\n"
                )
            else:
                (inc / hdr).write_text("/* host stub */\n")
        (d / "settings_harness.c").write_text(SETTINGS_HARNESS)
        cls.settings_exe = d / "settings_harness"
        subprocess.run(
            cc + ["-std=gnu11", "-Wall", "-Wextra", "-Werror", "-Wno-unused-function", *san,
                  "-I", str(inc), "-I", str(ROOT / "tests"), "-I", str(MUSE),
                  str(d / "settings_harness.c"), str(MUSE / "muse_tts_core.c"),
                  "-o", str(cls.settings_exe)],
            check=True,
        )

        # Build BLE gate helper for tts.key / tts.cartesia.key / tts.elevenlabs.key gating check
        cls.gate_exe = d / "gate_harness"
        (d / "gate_harness.c").write_text(r"""
#include <assert.h>
#include "muse_ble_gate.h"
int main(void) {
    assert(muse_ble_gate_is_provisioning("tts.key"));
    assert(muse_ble_gate_is_provisioning("tts.cartesia.key"));
    assert(muse_ble_gate_is_provisioning("tts.elevenlabs.key"));
    assert(!muse_ble_gate_is_provisioning("tts.provider"));
    assert(!muse_ble_gate_is_provisioning("tts.gain"));
    assert(!muse_ble_gate_is_provisioning("tts.voice"));
    assert(!muse_ble_gate_is_provisioning("tts.model"));
    assert(!muse_ble_gate_is_provisioning("tts.cartesia.voice"));
    assert(!muse_ble_gate_is_provisioning("tts.cartesia.model"));
    assert(!muse_ble_gate_is_provisioning("tts.cartesia.idle_s"));
    assert(!muse_ble_gate_is_provisioning("tts.elevenlabs.voice"));
    assert(!muse_ble_gate_is_provisioning("tts.elevenlabs.model"));
    assert(muse_ble_gate_allows("tts.gain", true, false, 5000000, 0));
    assert(muse_ble_gate_allows("tts.cartesia.idle_s", true, false, 5000000, 0));
    assert(!muse_ble_gate_allows("tts.key", true, false, 5000000, 0));
    assert(muse_ble_gate_allows("tts.key", false, false, 5000000, 0));
    assert(muse_ble_gate_allows("tts.key", true, false, 5000000, 10000000));
    assert(!muse_ble_gate_allows("tts.cartesia.key", true, false, 5000000, 0));
    assert(muse_ble_gate_allows("tts.cartesia.key", false, false, 5000000, 0));
    assert(muse_ble_gate_allows("tts.cartesia.key", true, false, 5000000, 10000000));
    assert(!muse_ble_gate_allows("tts.elevenlabs.key", true, false, 5000000, 0));
    assert(muse_ble_gate_allows("tts.elevenlabs.key", false, false, 5000000, 0));
    assert(muse_ble_gate_allows("tts.elevenlabs.key", true, false, 5000000, 10000000));
    return 0;
}
""")
        subprocess.run(
            cc + ["-std=c11", "-Wall", "-Wextra", "-Werror", *san,
                  "-I", str(MUSE), str(d / "gate_harness.c"), str(MUSE / "muse_ble_gate.c"),
                  "-o", str(cls.gate_exe)],
            check=True,
        )

        # Build host harness compiling real muse_tts.c + muse_tts_core.c with mock HTTP/TLS/FreeRTOS
        winc = d / "winc"
        (winc / "freertos").mkdir(parents=True)
        (winc / "lwip").mkdir(parents=True)
        (winc / "mbedtls").mkdir(parents=True)
        for hdr in (
            "esp_crt_bundle.h", "esp_err.h", "esp_heap_caps.h", "esp_http_client.h",
            "esp_log.h", "esp_random.h", "esp_timer.h", "esp_tls.h",
            "network_proxy_tls.h", "sdkconfig.h",
            "freertos/FreeRTOS.h", "freertos/idf_additions.h",
            "freertos/semphr.h", "freertos/stream_buffer.h", "freertos/task.h",
            "lwip/sockets.h", "mbedtls/platform_util.h",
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

    def run_parse_hdr(self, payload: bytes, step: int = 0) -> tuple[dict[str, str], list[int]]:
        proc = subprocess.run([str(self.core_exe), "parse", str(step)], input=payload, capture_output=True, check=True)
        lines = proc.stdout.decode().splitlines()
        hdr = dict(item.split("=", 1) for item in lines[0].split(" "))
        samples = [int(x) for x in lines[1].split(",") if x] if len(lines) > 1 and lines[1] else []
        return hdr, samples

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
        hdr, got = self.run_parse_hdr(payload, step=1)
        self.assertEqual(hdr["ok"], "1")
        self.assertEqual(got, [])
        self.assertEqual(hdr["err"], "INVALID_ARGUMENT")
        self.assertEqual(hdr["has_err"], "1")

        # SSE error without status field still sets has_err=1
        sse_err = b'data: {"error":{"code":429,"message":"quota exceeded"}}\r\n\r\n'
        hdr2, got2 = self.run_parse_hdr(sse_err, step=1)
        self.assertEqual(hdr2["ok"], "1")
        self.assertEqual(got2, [])
        self.assertEqual(hdr2["err"], "")
        self.assertEqual(hdr2["has_err"], "1")

    def test_sse_comments_metadata_and_incremental_decode(self) -> None:
        # SSE comments with quotes/unbalanced braces, event/id/retry metadata,
        # LF/CRLF/CR terminators, data:{...} without space, odd-byte split, and [DONE]
        samples = [((i * 193) % 65536) - 32768 for i in range(400)]
        raw = struct.pack(f"<{len(samples)}h", *samples)
        c1 = base64.b64encode(raw[:199]).decode("ascii")
        c2 = base64.b64encode(raw[199:501]).decode("ascii")
        c3 = base64.b64encode(raw[501:]).decode("ascii")
        sse = (
            ': keep-alive "unclosed {brace\r\n'
            'event: message "quoted"\n'
            'id: {42}\r'
            'retry: 3000\r\n'
            'data:{"candidates":[{"content":{"parts":[{"inlineData":'
            '{"mimeType":"audio/L16;codec=pcm;rate=24000","data":"' + c1 + '"}}]}}]}\n\n'
            ': midpoint comment\n'
            'data: {"candidates":[{"content":{"parts":[{"inlineData":'
            '{"mimeType":"audio/L16;codec=pcm;rate=24000","data":"' + c2 + '"}}]}}]}\r\n\r\n'
            'data: {"candidates":[{"content":{"parts":[{"inlineData":'
            '{"mimeType":"audio/L16;codec=pcm;rate=24000","data":"' + c3 + '"}}]}}]}\r\n\r\n'
            'data: [DONE]\r\n\r\n'
        ).encode("utf-8")

        for step in (0, 31, 1):
            hdr, got = self.run_parse_hdr(sse, step=step)
            self.assertEqual(hdr["ok"], "1", f"step={step}")
            self.assertEqual(hdr["rate"], "24000")
            self.assertEqual(hdr["has_err"], "0")
            self.assertEqual(got, samples)

        # Incremental base64 decoding: >256 samples delivered BEFORE closing quote of inlineData.data
        big_samples = [((i * 97) % 65536) - 32768 for i in range(600)]
        big_b64 = base64.b64encode(struct.pack(f"<{len(big_samples)}h", *big_samples)).decode("ascii")
        unclosed = (
            'data: {"candidates":[{"content":{"parts":[{"inlineData":'
            '{"mimeType":"audio/L16;codec=pcm;rate=24000","data":"' + big_b64
        ).encode("utf-8")
        proc = subprocess.run([str(self.core_exe), "parse_incremental"], input=unclosed, capture_output=True, check=True)
        lines = proc.stdout.decode().splitlines()
        inc_hdr = dict(item.split("=", 1) for item in lines[0].split(" "))
        emitted = [int(x) for x in lines[1].split(",") if x]
        self.assertGreaterEqual(int(inc_hdr["emitted"]), 256)
        self.assertEqual(int(inc_hdr["rate"]), 24000)
        self.assertEqual(emitted, big_samples[:len(emitted)])

    def test_settings_persistence_and_owner_wipe(self) -> None:
        subprocess.run([str(self.settings_exe)], check=True)

    def test_redact_masks_tts_key_console_line(self) -> None:
        fake_gemini = "AI" + "za" + "0" * 35
        out = redact.redact_text(f">tts.key={fake_gemini}\n")
        self.assertNotIn(fake_gemini[:8], out)
        self.assertIn("<redacted:", out)

        fake_cartesia = "sk" + "_car_" + "9" * 24
        out_c = redact.redact_text(f">tts.cartesia.key={fake_cartesia}\n")
        self.assertNotIn(fake_cartesia[:8], out_c)
        self.assertIn("<redacted:", out_c)

        fake_eleven = "sk" + "_el_" + "7" * 24
        out_e = redact.redact_text(f">tts.elevenlabs.key={fake_eleven}\n")
        self.assertNotIn(fake_eleven[:8], out_e)
        self.assertIn("<redacted:", out_e)

    def run_cartesia_parse(self, messages: list[dict | str], step: int = 0, abort_after: int = 0):
        raw = "\n".join(m if isinstance(m, str) else json.dumps(m) for m in messages).encode("utf-8") + b"\n"
        args = [str(self.core_exe), "cartesia_parse", str(step)]
        if abort_after:
            args.append(str(abort_after))
        proc = subprocess.run(args, input=raw, capture_output=True, check=True)
        lines = proc.stdout.decode().splitlines()
        hdr = {}
        for item in lines[0].split(" ", 6):
            k, v = item.split("=", 1)
            hdr[k] = v
        samples = [int(x) for x in lines[1].split(",") if x] if len(lines) > 1 and lines[1] else []
        return hdr, samples

    def test_cartesia_request_json_japanese_presets_and_custom_uuid(self) -> None:
        text = 'こんにちは、"Cartesia"！\n改行と\\バックスラッシュ\tタブ'
        proc = subprocess.run(
            [str(self.core_exe), "cartesia_request", text, "sonic-3.6", "Yuzuki", "ja", "ctx-123", "0"],
            capture_output=True,
            check=True,
        )
        body = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(body["model_id"], "sonic-3.6")
        self.assertEqual(body["transcript"], text)
        self.assertEqual(body["voice"], {"mode": "id", "id": "cb21b4af-0e46-44f7-9128-51be7f898311"})
        self.assertEqual(body["output_format"], {"container": "raw", "encoding": "pcm_s16le", "sample_rate": 16000})
        self.assertEqual(body["language"], "ja")
        self.assertEqual(body["context_id"], "ctx-123")
        self.assertIs(body["continue"], False)

        # Custom UUID, omitted language, continue=true
        custom_uuid = "11111111-2222-3333-4444-555555555555"
        proc2 = subprocess.run(
            [str(self.core_exe), "cartesia_request", "テスト", "", custom_uuid, "", "ctx-456", "1"],
            capture_output=True,
            check=True,
        )
        body2 = json.loads(proc2.stdout.decode("utf-8"))
        self.assertEqual(body2["model_id"], "sonic-3.6")
        self.assertEqual(body2["voice"], {"mode": "id", "id": custom_uuid})
        self.assertNotIn("language", body2)
        self.assertIs(body2["continue"], True)

    def test_cartesia_parser_streaming_pcm_odd_split_and_done(self) -> None:
        samples = [((i * 251) % 65536) - 32768 for i in range(500)]
        raw = struct.pack(f"<{len(samples)}h", *samples)
        split = 277  # odd byte split across two WebSocket chunk messages
        c1 = base64.b64encode(raw[:split]).decode("ascii").replace("/", r"\/")
        c2 = base64.b64encode(raw[split:]).decode("ascii")
        msgs = [
            '{"type":"chunk","data":"' + c1 + '","done":false,"status_code":206,"context_id":"ctx-a"}',
            {"type": "timestamps", "word_timestamps": {"words": ["hi"]}, "context_id": "ctx-a"},
            {"type": "chunk", "data": c2, "done": False, "status_code": 206, "context_id": "ctx-a"},
            {"type": "done", "done": True, "status_code": 200, "context_id": "ctx-a"},
        ]
        for step in (0, 17, 1):
            hdr, got = self.run_cartesia_parse(msgs, step=step)
            self.assertEqual(hdr["ok"], "1", f"step={step}")
            self.assertEqual(hdr["rate"], "16000")
            self.assertEqual(hdr["type"], "2")   # MUSE_CARTESIA_MSG_DONE
            self.assertEqual(hdr["done"], "1")
            self.assertEqual(hdr["status"], "200")
            self.assertEqual(hdr["ctx"], "ctx-a")
            self.assertEqual(got, samples)

    def test_cartesia_parser_error_and_abort(self) -> None:
        err_msg = {
            "type": "error",
            "done": True,
            "status_code": 400,
            "error_code": "model_not_found",
            "message": "Invalid model ID",
            "context_id": "ctx-err",
        }
        hdr, got = self.run_cartesia_parse([err_msg], step=1)
        self.assertEqual(hdr["ok"], "1")
        self.assertEqual(hdr["type"], "3")   # MUSE_CARTESIA_MSG_ERROR
        self.assertEqual(hdr["status"], "400")
        self.assertEqual(hdr["ctx"], "ctx-err")
        self.assertEqual(hdr["err"], "Invalid model ID")
        self.assertEqual(got, [])

        samples = list(range(600))
        b64 = base64.b64encode(struct.pack(f"<{len(samples)}h", *samples)).decode("ascii")
        hdr2, got2 = self.run_cartesia_parse(
            [{"type": "chunk", "data": b64, "done": False, "status_code": 206, "context_id": "ctx-ab"}],
            step=23,
            abort_after=200,
        )
        self.assertEqual(hdr2["ok"], "0")
        self.assertEqual(got2, samples[:200])

    def run_elevenlabs_parse(self, messages: list[dict | str], step: int = 0, abort_after: int = 0):
        raw = "\n".join(m if isinstance(m, str) else json.dumps(m) for m in messages).encode("utf-8") + b"\n"
        args = [str(self.core_exe), "elevenlabs_parse", str(step)]
        if abort_after:
            args.append(str(abort_after))
        proc = subprocess.run(args, input=raw, capture_output=True, check=True)
        lines = proc.stdout.decode().splitlines()
        hdr = {}
        for item in lines[0].split(" ", 5):
            k, v = item.split("=", 1)
            hdr[k] = v
        samples = [int(x) for x in lines[1].split(",") if x] if len(lines) > 1 and lines[1] else []
        return hdr, samples

    def test_elevenlabs_chunk_json_japanese_and_escaping(self) -> None:
        text = 'こんにちは、"ElevenLabs"！\n改行と\\バックスラッシュ\tタブ'
        proc = subprocess.run(
            [str(self.core_exe), "elevenlabs_chunk", text, "1", "0"],
            capture_output=True,
            check=True,
        )
        body = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(body["text"], text)
        self.assertIs(body["flush"], True)
        self.assertNotIn("try_trigger_generation", body)

        proc2 = subprocess.run(
            [str(self.core_exe), "elevenlabs_chunk", "Hello world.", "0", "1"],
            capture_output=True,
            check=True,
        )
        body2 = json.loads(proc2.stdout.decode("utf-8"))
        self.assertEqual(body2["text"], "Hello world. ")
        self.assertIs(body2["try_trigger_generation"], True)
        self.assertNotIn("flush", body2)

    def test_elevenlabs_parser_streaming_pcm_odd_split_and_final(self) -> None:
        samples = [((i * 251) % 65536) - 32768 for i in range(500)]
        raw = struct.pack(f"<{len(samples)}h", *samples)
        split = 277  # odd byte split across two WebSocket audio messages
        c1 = base64.b64encode(raw[:split]).decode("ascii").replace("/", r"\/")
        c2 = base64.b64encode(raw[split:]).decode("ascii")
        msgs = [
            '{"audio":"' + c1 + '","isFinal":false,"normalizedAlignment":{"chars":["a"],"charStartTimesMs":[0]}}',
            {"audio": c2, "isFinal": False, "alignment": {"chars": ["b"]}},
            {"audio": None, "isFinal": True},
        ]
        for step in (0, 17, 1):
            hdr, got = self.run_elevenlabs_parse(msgs, step=step)
            self.assertEqual(hdr["ok"], "1", f"step={step}")
            self.assertEqual(hdr["rate"], "16000")
            self.assertEqual(hdr["final"], "1")
            self.assertEqual(hdr["is_err"], "0")
            self.assertEqual(got, samples)

        # Also accept snake_case is_final
        hdr_snake, got_snake = self.run_elevenlabs_parse(
            [{"audio": c2, "is_final": True}], step=7
        )
        self.assertEqual(hdr_snake["ok"], "1")
        self.assertEqual(hdr_snake["final"], "1")
        self.assertGreater(len(got_snake), 0)

    def test_elevenlabs_parser_errors_and_abort(self) -> None:
        # Top-level error/code/message
        hdr, got = self.run_elevenlabs_parse(
            [{"error": "invalid_api_key", "code": 401, "message": "Invalid API key"}], step=1
        )
        self.assertEqual(hdr["ok"], "1")
        self.assertEqual(hdr["is_err"], "1")
        self.assertEqual(hdr["code"], "401")
        self.assertEqual(hdr["err"], "Invalid API key")
        self.assertEqual(got, [])

        # Nested detail object (e.g. 402 library voice on Free tier)
        hdr2, got2 = self.run_elevenlabs_parse(
            [{"detail": {"status": "payment_required", "message": "Free users cannot use library voices"}}],
            step=1,
        )
        self.assertEqual(hdr2["ok"], "1")
        self.assertEqual(hdr2["is_err"], "1")
        self.assertEqual(hdr2["err"], "Free users cannot use library voices")
        self.assertEqual(got2, [])

        # Abort callback stops early
        samples = list(range(600))
        b64 = base64.b64encode(struct.pack(f"<{len(samples)}h", *samples)).decode("ascii")
        hdr3, got3 = self.run_elevenlabs_parse(
            [{"audio": b64, "isFinal": False}], step=23, abort_after=200
        )
        self.assertEqual(hdr3["ok"], "0")
        self.assertEqual(got3, samples[:200])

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

    def test_pcm_gain_and_soft_clipping(self) -> None:
        def apply_gain(samples: list[int], db: int) -> list[int]:
            raw = struct.pack(f"<{len(samples)}h", *samples)
            proc = subprocess.run([str(self.core_exe), "gain", str(db)], input=raw, capture_output=True, check=True)
            text = proc.stdout.decode().strip()
            return [int(x) for x in text.split(",") if x] if text else []

        # 0 dB is a bit-exact pass-through
        probe = [0, 1, -1, 1000, -1000, 12345, -12345, 24576, -24576, 32767, -32768]
        self.assertEqual(apply_gain(probe, 0), probe)

        # Verify linear gain accuracy across every dB 0..12 for small signal (below knee)
        for db in range(0, 13):
            expected = round(1000 * (10.0 ** (db / 20.0)))
            out = apply_gain([1000, -1000], db)
            self.assertLessEqual(abs(out[0] - expected), 1, f"db={db}: got={out[0]} expected={expected}")
            self.assertEqual(out[1], -out[0])

        # Soft clipping above knee: smooth compression, strictly increasing, no flat-top hard clip
        loud = [12000, 15000, 20000, 25000, 30000, 32767]
        out6 = apply_gain(loud, 6)
        # 12000 * 1.995 = 23943 <= knee (24576) -> still linear
        self.assertLessEqual(abs(out6[0] - round(12000 * 10.0 ** (6 / 20.0))), 2)
        # Above knee: smoothly compressed below 32767 and strictly monotonic (not hard-clipped to 32767)
        for a, b in zip(out6, out6[1:]):
            self.assertLess(a, b)
        self.assertLess(out6[-1], 32767)
        self.assertGreater(out6[-1], 30000)

        # +12 dB full-scale positive & negative stay within int16 without overflow or wraparound
        out12 = apply_gain([20000, 32767, -32768], 12)
        self.assertLess(out12[0], out12[1])
        self.assertLess(out12[1], 32767)
        self.assertGreater(out12[1], 31500)
        self.assertEqual(out12[2], -out12[1])

    def test_ble_and_serial_tts_gain_command_and_status(self) -> None:
        ble_src = (MUSE / "muse_ble.c").read_text()

        def block(text: str, start: str, end: str) -> str:
            i = text.index(start)
            return text[i:text.index(end, i)]

        status_block = block(ble_src, "static void json_str(", "\n/* The user's setup window")
        cmd_block = block(ble_src, "static bool s_token_parts;", "\n/* Lines run one at a time")

        harness = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "muse_ble_gate.h"
#include "muse_line_origin.h"

#define CONFIG_MUSE_GEMINI_TTS 1
#define CONFIG_MUSE_BOARD_WXM_WG1200 0
#define CONFIG_MUSE_MOTION_GESTURES 0
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_ARG 0x102
#define ESP_ERR_INVALID_SIZE 0x104
#define MUSE_SSID_MAX 32
#define MUSE_PASS_MAX 64
#define MUSE_HOST_MAX 63
#define MUSE_VM_MAX 63
#define MUSE_TOKEN_MAX 1023
#define MUSE_MIC_GAIN_MAX 36
#define MUSE_AUTO_POWER_OFF_MAX_S 3600
#define MUSE_TTS_GAIN_MIN 0
#define MUSE_TTS_GAIN_MAX 12
#define MUSE_TTS_GAIN_DEFAULT 6
#define MUSE_CARTESIA_IDLE_MIN_S 0
#define MUSE_CARTESIA_IDLE_MAX_S 600
#define MUSE_CARTESIA_IDLE_DEFAULT_S 60
#define MUSE_VOL_BY_PHONE 1
#define MUSE_BIG_CAPS 0
#define ESP_LOGI(tag, fmt, ...) ((void)(tag), (void)snprintf(NULL, 0, fmt, __VA_ARGS__))
static const char *TAG = "muse_ble";
static const char *s_name = "MuseGadget-TEST";
static void *heap_caps_calloc(size_t n, size_t size, int caps) { (void)caps; return calloc(n, size); }
static void heap_caps_free(void *p) { free(p); }
static void mbedtls_platform_zeroize(void *p, size_t n) { memset(p, 0, n); }
static void muse_state_poke(void) {}
#define BLE_HS_CONN_HANDLE_NONE 0xffff
struct os_mbuf;
static uint16_t s_conn = BLE_HS_CONN_HANDLE_NONE, s_status_handle;
static struct os_mbuf *ble_hs_mbuf_from_flat(const void *d, uint16_t n) { (void)d; (void)n; return NULL; }
static int ble_gatts_notify_custom(uint16_t c, uint16_t h, struct os_mbuf *om) { (void)c; (void)h; (void)om; return 0; }
static char s_last[64];
static bool set_up(void) { return true; } /* already set up: proves tts.gain works over BLE outside setup window */
static volatile int64_t s_window_until_us;
static int64_t esp_timer_get_time(void) { return 5000000; }
static bool muse_ble_setup_window_open(void) { return false; }

typedef struct { int state; char ssid[MUSE_SSID_MAX + 1]; char ip[16]; int rssi; } muse_wifi_status_t;
typedef struct { int state; } muse_chat_status_t;
typedef struct { int battery_pct; } muse_power_t;
typedef struct { const char *version; } esp_app_desc_t;
static const esp_app_desc_t s_app_desc = { "1.0.0-test" };
static const esp_app_desc_t *esp_app_get_description(void) { return &s_app_desc; }
static void muse_wifi_status(muse_wifi_status_t *w) { memset(w, 0, sizeof(*w)); strcpy(w->ip, "127.0.0.1"); }
static void muse_chat_status(muse_chat_status_t *h) { h->state = 0; }
static muse_power_t muse_state_power(void) { muse_power_t p = { 90 }; return p; }
static const char *wifi_state_name(int s) { (void)s; return "connected"; }
static const char *muse_chat_state_name(int s) { (void)s; return "ready"; }
static bool muse_link_vm_linked(void) { return true; }
static int muse_link_state(void) { return 0; }
static const char *muse_link_state_name(int s) { (void)s; return "ok"; }
static bool muse_settings_wifi_on(void) { return true; }
static void muse_settings_server_host(char out[MUSE_HOST_MAX + 1]) { strcpy(out, "hatch.metaaivm.com"); }
static void muse_settings_vm_id(char out[MUSE_VM_MAX + 1]) { out[0] = '\0'; }
static size_t muse_settings_device_token_len(void) { return 1; }
static int muse_settings_volume(void) { return 80; }
static bool muse_settings_speaker_on(void) { return true; }
static int muse_settings_mic_gain(void) { return 30; }
static int muse_settings_brightness(void) { return 100; }
static int muse_settings_brightness_min(void) { return 10; }
static int muse_settings_sleep_s(void) { return 120; }
static int muse_settings_auto_power_off_s(void) { return 0; }
static void muse_settings_set_wifi_on(bool on) { (void)on; }
static void muse_settings_set_wifi(const char *s, const char *p) { (void)s; (void)p; }
static void muse_wifi_forget(const char *s) { (void)s; }
static bool muse_settings_set_server_host(const char *h) { (void)h; return true; }
static void muse_settings_set_vm_id(const char *v) { (void)v; }
static esp_err_t muse_settings_set_device_token(const char *t, bool a) { (void)t; (void)a; return ESP_OK; }
static void muse_chat_test(void) {}
static void muse_voice_request_loopback(void) {}
static void muse_settings_set_volume_by(int v, int by) { (void)v; (void)by; }
static void muse_settings_set_speaker_on_by(int v, int by) { (void)v; (void)by; }
static void muse_settings_set_mic_gain(int v) { (void)v; }
static void muse_settings_set_brightness(int v) { (void)v; }
static void muse_settings_set_sleep_s(int v) { (void)v; }
static void muse_settings_set_auto_power_off_s(int v) { (void)v; }

typedef enum {
    MUSE_TTS_PROVIDER_GEMINI = 0,
    MUSE_TTS_PROVIDER_CARTESIA = 1,
    MUSE_TTS_PROVIDER_ELEVENLABS = 2,
} muse_cloud_tts_provider_t;
static muse_cloud_tts_provider_t s_prov = MUSE_TTS_PROVIDER_CARTESIA;
static int s_gain_db = MUSE_TTS_GAIN_DEFAULT;
static esp_err_t s_gain_save_err = ESP_OK;
static int s_cartesia_idle_s = MUSE_CARTESIA_IDLE_DEFAULT_S;
static esp_err_t s_idle_save_err = ESP_OK;
static bool muse_settings_tts_configured(void) { return true; }
static muse_cloud_tts_provider_t muse_settings_tts_provider(void) { return s_prov; }
static const char *muse_settings_tts_provider_name(muse_cloud_tts_provider_t p) {
    return p == MUSE_TTS_PROVIDER_CARTESIA ? "cartesia" :
           p == MUSE_TTS_PROVIDER_ELEVENLABS ? "elevenlabs" : "gemini";
}
static esp_err_t muse_settings_set_tts_provider(muse_cloud_tts_provider_t p) { s_prov = p; return ESP_OK; }
static int muse_settings_tts_gain_db(void) { return s_gain_db; }
static esp_err_t muse_settings_set_tts_gain_db(int db) {
    if (s_gain_save_err != ESP_OK) return s_gain_save_err;
    s_gain_db = db;
    return ESP_OK;
}
static esp_err_t muse_settings_set_gemini_key(const char *v) { (void)v; return ESP_OK; }
static esp_err_t muse_settings_set_tts_voice(const char *v) { (void)v; return ESP_OK; }
static esp_err_t muse_settings_set_tts_model(const char *v) { (void)v; return ESP_OK; }
static esp_err_t muse_settings_set_cartesia_key(const char *v) { (void)v; return ESP_OK; }
static esp_err_t muse_settings_set_cartesia_voice(const char *v) { (void)v; return ESP_OK; }
static esp_err_t muse_settings_set_cartesia_model(const char *v) { (void)v; return ESP_OK; }
static int muse_settings_cartesia_idle_s(void) { return s_cartesia_idle_s; }
static esp_err_t muse_settings_set_cartesia_idle_s(int secs) {
    if (s_idle_save_err != ESP_OK) return s_idle_save_err;
    s_cartesia_idle_s = secs;
    return ESP_OK;
}
static esp_err_t muse_settings_set_elevenlabs_key(const char *v) { (void)v; return ESP_OK; }
static esp_err_t muse_settings_set_elevenlabs_voice(const char *v) { (void)v; return ESP_OK; }
static esp_err_t muse_settings_set_elevenlabs_model(const char *v) { (void)v; return ESP_OK; }
""" + status_block + "\n" + cmd_block + r"""
static void send(const char *line, muse_line_origin_t origin) {
    char buf[128];
    snprintf(buf, sizeof(buf), "%s", line);
    run_command(buf, origin);
}

int main(void) {
    char status[512];
    build_status(status, sizeof(status));
    assert(strstr(status, "\"tts_gain\":6") != NULL);

    /* Wired USB serial: valid values 0, +9, 12 */
    send("tts.gain=0", MUSE_LINE_WIRED);
    assert(strcmp(s_last, "tts.gain: ok") == 0 && s_gain_db == 0);
    build_status(status, sizeof(status));
    assert(strstr(status, "\"tts_gain\":0") != NULL);

    send("tts.gain=+9", MUSE_LINE_WIRED);
    assert(strcmp(s_last, "tts.gain: ok") == 0 && s_gain_db == 9);

    /* Wireless BLE (already set up, outside setup window): allowed */
    send("tts.gain=12", MUSE_LINE_WIRELESS);
    assert(strcmp(s_last, "tts.gain: ok") == 0 && s_gain_db == 12);
    build_status(status, sizeof(status));
    assert(strstr(status, "\"tts_gain\":12") != NULL);

    /* Invalid values rejected without mutating saved gain */
    const char *bad[] = { "tts.gain=-1", "tts.gain=13", "tts.gain=99", "tts.gain=abc", "tts.gain=", "tts.gain" };
    for (size_t i = 0; i < sizeof(bad) / sizeof(bad[0]); i++) {
        send(bad[i], MUSE_LINE_WIRED);
        assert(strcmp(s_last, "tts.gain: error: use 0..12") == 0);
        assert(s_gain_db == 12);
        send(bad[i], MUSE_LINE_WIRELESS);
        assert(strcmp(s_last, "tts.gain: error: use 0..12") == 0);
        assert(s_gain_db == 12);
    }

    /* NVS save failure reported cleanly */
    s_gain_save_err = ESP_FAIL;
    send("tts.gain=6", MUSE_LINE_WIRED);
    assert(strcmp(s_last, "tts.gain: error: gain not saved") == 0);
    assert(s_gain_db == 12);

    /* ---- Cartesia WS idle keepalive command & status JSON ---- */
    build_status(status, sizeof(status));
    assert(strstr(status, "\"cartesia_idle_s\":60") != NULL);

    send("tts.cartesia.idle_s=0", MUSE_LINE_WIRED);
    assert(strcmp(s_last, "tts.cartesia.idle_s: ok") == 0 && s_cartesia_idle_s == 0);
    build_status(status, sizeof(status));
    assert(strstr(status, "\"cartesia_idle_s\":0") != NULL);

    send("tts.cartesia.idle_s=300", MUSE_LINE_WIRELESS);
    assert(strcmp(s_last, "tts.cartesia.idle_s: ok") == 0 && s_cartesia_idle_s == 300);
    build_status(status, sizeof(status));
    assert(strstr(status, "\"cartesia_idle_s\":300") != NULL);

    send("tts.cartesia.idle_s=600", MUSE_LINE_WIRED);
    assert(strcmp(s_last, "tts.cartesia.idle_s: ok") == 0 && s_cartesia_idle_s == 600);

    const char *bad_idle[] = {
        "tts.cartesia.idle_s=-1", "tts.cartesia.idle_s=601", "tts.cartesia.idle_s=abc",
        "tts.cartesia.idle_s=", "tts.cartesia.idle_s",
    };
    for (size_t i = 0; i < sizeof(bad_idle) / sizeof(bad_idle[0]); i++) {
        send(bad_idle[i], MUSE_LINE_WIRED);
        assert(strcmp(s_last, "tts.cartesia.idle_s: error: use 0..600") == 0);
        assert(s_cartesia_idle_s == 600);
        send(bad_idle[i], MUSE_LINE_WIRELESS);
        assert(strcmp(s_last, "tts.cartesia.idle_s: error: use 0..600") == 0);
        assert(s_cartesia_idle_s == 600);
    }

    s_idle_save_err = ESP_FAIL;
    send("tts.cartesia.idle_s=60", MUSE_LINE_WIRED);
    assert(strcmp(s_last, "tts.cartesia.idle_s: error: idle_s not saved") == 0);
    assert(s_cartesia_idle_s == 600);
    return 0;
}
"""
        d = Path(self.tmp.name)
        src = d / "ble_gain_harness.c"
        exe = d / "ble_gain_harness"
        src.write_text(harness)
        cc = shlex.split(os.environ.get("CC", "cc"))
        san = sanitizer_flags("-fno-sanitize-recover=all")
        subprocess.run(
            cc + ["-std=gnu11", "-Wall", "-Wextra", "-Werror", "-Wno-unused-function", *san,
                  "-include", str(ROOT / "tests" / "host_compat.h"),
                  "-I", str(MUSE), str(src), str(MUSE / "muse_ble_gate.c"), "-o", str(exe)],
            check=True,
        )
        subprocess.run([str(exe)], check=True)

    def test_worker_chunked_streaming_retry_errors_and_cancel(self) -> None:
        # 64 samples per chunk (3 distinct chunks)
        n = 64
        b64_0 = base64.b64encode(struct.pack(f"<{n}h", *[100 + i for i in range(n)])).decode("ascii")
        b64_1 = base64.b64encode(struct.pack(f"<{n}h", *[200 + i for i in range(n)])).decode("ascii")
        b64_2 = base64.b64encode(struct.pack(f"<{n}h", *[300 + i for i in range(n)])).decode("ascii")
        gain_samples = [0, 1000, -1000, 10000, -10000, 20000, 32767, -32768]
        b64_gain = base64.b64encode(struct.pack(f"<{len(gain_samples)}h", *gain_samples)).decode("ascii")
        subprocess.run([str(self.worker_exe), b64_0, b64_1, b64_2, str(n), b64_gain], check=True)

    def test_screen_off_and_settings_ui_cartesia_idle(self) -> None:
        ui_src = (MUSE / "muse_ui.c").read_text()
        sleep_fn = ui_src[ui_src.index("static bool update_sleep(void)"):ui_src.index("static bool update_sleep(void)") + 1200]
        self.assertIn("muse_cloud_tts_close_idle();", sleep_fn)

        settings_ui_src = (MUSE / "muse_settings_ui.c").read_text()
        self.assertIn('"Cartesia idle"', settings_ui_src)
        self.assertIn("muse_settings_cartesia_idle_s()", settings_ui_src)
        self.assertIn("muse_settings_set_cartesia_idle_s(", settings_ui_src)

        start = settings_ui_src.index("static const int CARTESIA_IDLE_CHOICES[]")
        end = settings_ui_src.index("\nstatic void on_elevenlabs_key_done(", start)
        ui_block = settings_ui_src[start:end]

        harness = r"""
#include <assert.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
typedef int lv_event_t;
typedef int esp_err_t;
#define ESP_OK 0
static int s_idle = 60;
static int s_ticks = 0;
static int muse_settings_cartesia_idle_s(void) { return s_idle; }
static esp_err_t muse_settings_set_cartesia_idle_s(int v) { s_idle = v; return ESP_OK; }
static void tick_sound(void) { s_ticks++; }
""" + ui_block + r"""
int main(void) {
    char buf[16];
    assert(strcmp(cartesia_idle_label(0, buf, sizeof(buf)), "Off") == 0);
    assert(strcmp(cartesia_idle_label(30, buf, sizeof(buf)), "30 s") == 0);
    assert(strcmp(cartesia_idle_label(60, buf, sizeof(buf)), "1 min") == 0);
    assert(strcmp(cartesia_idle_label(120, buf, sizeof(buf)), "2 min") == 0);
    assert(strcmp(cartesia_idle_label(300, buf, sizeof(buf)), "5 min") == 0);
    assert(strcmp(cartesia_idle_label(45, buf, sizeof(buf)), "45 s") == 0);
    assert(strcmp(cartesia_idle_label(600, buf, sizeof(buf)), "600 s") == 0);

    /* Cycle from default 60 -> 120 -> 300 -> 0 -> 30 -> 60 */
    const int expected[] = { 120, 300, 0, 30, 60 };
    for (size_t i = 0; i < sizeof(expected) / sizeof(expected[0]); i++) {
        on_cartesia_idle(NULL);
        assert(s_idle == expected[i]);
    }
    assert(s_ticks == 5);

    /* Custom values advance to the next higher preset or wrap to 0 */
    s_idle = 45;
    on_cartesia_idle(NULL);
    assert(s_idle == 60);
    s_idle = 600;
    on_cartesia_idle(NULL);
    assert(s_idle == 0);
    return 0;
}
"""
        d = Path(self.tmp.name)
        src = d / "ui_idle_harness.c"
        exe = d / "ui_idle_harness"
        src.write_text(harness)
        cc = shlex.split(os.environ.get("CC", "cc"))
        san = sanitizer_flags("-fno-sanitize-recover=all")
        subprocess.run(
            cc + ["-std=c11", "-Wall", "-Wextra", "-Werror", *san, str(src), "-o", str(exe)],
            check=True,
        )
        subprocess.run([str(exe)], check=True)


if __name__ == "__main__":
    unittest.main()
