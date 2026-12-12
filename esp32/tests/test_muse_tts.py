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
#define ESP_LOGI(tag, ...) ((void)(tag))
#define ESP_LOGW(tag, ...) ((void)(tag))
#define ESP_LOGE(tag, ...) ((void)(tag))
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

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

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


if __name__ == "__main__":
    unittest.main()
