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

"""StickS3 audio power safety (Issue #27): always-on effective speaker volume
clamping, ES8311 hw_gain / sdkconfig tuning, and even-capacity PCM
StreamBuffers.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from host_sanitizers import sanitizer_flags  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MUSE = ROOT / "components" / "muse"
DEVICES = ROOT / "devices"

FAKES = r"""
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <math.h>
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_NO_MEM 0x101
#define ESP_ERR_INVALID_STATE 0x103
#define ESP_LOGI(tag, fmt, ...) printf("I %s: " fmt "\n", tag, ##__VA_ARGS__)
#define ESP_LOGW(tag, fmt, ...) printf("W %s: " fmt "\n", tag, ##__VA_ARGS__)
#define ESP_LOGE(tag, fmt, ...) printf("E %s: " fmt "\n", tag, ##__VA_ARGS__)
#define ESP_RETURN_ON_FALSE(c, err, tag, msg) do { if (!(c)) { ESP_LOGE(tag, "%s", msg); return err; } } while (0)
typedef enum { ESP_LOG_NONE, ESP_LOG_INFO } esp_log_level_t;
static inline esp_log_level_t esp_log_level_get(const char *t) { (void)t; return ESP_LOG_INFO; }
static inline void esp_log_level_set(const char *t, esp_log_level_t l) { (void)t; (void)l; }
#define MALLOC_CAP_SPIRAM (1u << 10)
#define MALLOC_CAP_8BIT (1u << 2)
#define MALLOC_CAP_INTERNAL (1u << 11)
#define MALLOC_CAP_DMA (1u << 3)
size_t heap_caps_get_free_size(unsigned caps);
size_t heap_caps_get_largest_free_block(unsigned caps);
void *heap_caps_malloc(size_t n, unsigned caps);
int64_t esp_timer_get_time(void);
typedef uint32_t TickType_t;
typedef void *SemaphoreHandle_t;
#define pdMS_TO_TICKS(ms) ((TickType_t)(ms))
#define portMAX_DELAY 0xffffffffu
#define pdTRUE 1
SemaphoreHandle_t xSemaphoreCreateMutex(void);
int xSemaphoreTake(SemaphoreHandle_t s, TickType_t t);
int xSemaphoreGive(SemaphoreHandle_t s);
void vTaskDelay(TickType_t t);
typedef void *esp_codec_dev_handle_t;
typedef struct { uint32_t sample_rate; uint8_t channel; uint8_t bits_per_sample; } esp_codec_dev_sample_info_t;
#define ESP_CODEC_DEV_OK 0
int esp_codec_dev_open(esp_codec_dev_handle_t h, esp_codec_dev_sample_info_t *fs);
int esp_codec_dev_close(esp_codec_dev_handle_t h);
int esp_codec_dev_read(esp_codec_dev_handle_t h, void *data, int len);
int esp_codec_dev_write(esp_codec_dev_handle_t h, void *data, int len);
int esp_codec_dev_set_out_vol(esp_codec_dev_handle_t h, int vol);
int esp_codec_dev_set_in_gain(esp_codec_dev_handle_t h, float db);
typedef int gpio_num_t;
typedef int lv_align_t;
typedef struct lv_display lv_display_t;
typedef struct lv_indev lv_indev_t;
"""

HARNESS = r"""
#include <assert.h>
#include <stdlib.h>
#include <string.h>
#include "muse_audio.h"
#include "muse_board.h"
#include "muse_settings.h"
#include "muse_state.h"

static int s_dev_spk = 1, s_dev_mic = 2;
static int s_last_vol = -1;
static int s_vol_writes;
static int s_saved_vol = 85;
static muse_power_t s_power = { .battery_pct = -1, .usb = false };

size_t heap_caps_get_free_size(unsigned caps) { (void)caps; return 100000; }
size_t heap_caps_get_largest_free_block(unsigned caps) { (void)caps; return 50000; }
void *heap_caps_malloc(size_t n, unsigned caps) { (void)caps; return malloc(n); }
int64_t esp_timer_get_time(void) { return 0; }
SemaphoreHandle_t xSemaphoreCreateMutex(void) { return (void *)1; }
int xSemaphoreTake(SemaphoreHandle_t s, TickType_t t) { (void)s; (void)t; return pdTRUE; }
int xSemaphoreGive(SemaphoreHandle_t s) { (void)s; return pdTRUE; }
void vTaskDelay(TickType_t t) { (void)t; }
int esp_codec_dev_open(esp_codec_dev_handle_t h, esp_codec_dev_sample_info_t *fs) { (void)h; (void)fs; return ESP_CODEC_DEV_OK; }
int esp_codec_dev_close(esp_codec_dev_handle_t h) { (void)h; return ESP_CODEC_DEV_OK; }
int esp_codec_dev_read(esp_codec_dev_handle_t h, void *d, int len) { (void)h; memset(d, 0, (size_t)len); return ESP_CODEC_DEV_OK; }
int esp_codec_dev_write(esp_codec_dev_handle_t h, void *d, int len) { (void)h; (void)d; (void)len; return ESP_CODEC_DEV_OK; }
int esp_codec_dev_set_out_vol(esp_codec_dev_handle_t h, int v)
{
    assert(h == &s_dev_spk);
    s_last_vol = v;
    s_vol_writes++;
    return ESP_CODEC_DEV_OK;
}
int esp_codec_dev_set_in_gain(esp_codec_dev_handle_t h, float db) { (void)h; (void)db; return ESP_CODEC_DEV_OK; }
int muse_settings_volume(void) { return s_saved_vol; }
bool muse_settings_speaker_on(void) { return true; }
int muse_settings_mic_gain(void) { return 24; }
muse_power_t muse_state_power(void) { return s_power; }
size_t muse_audio_tx_note_begin(size_t frames) { return frames; }
void muse_audio_tx_note_write(const int16_t *mono, size_t frames, bool mute) { (void)mono; (void)frames; (void)mute; }

static esp_err_t audio_init(esp_codec_dev_handle_t *spk, esp_codec_dev_handle_t *mic)
{
    *spk = &s_dev_spk;
    *mic = &s_dev_mic;
    return ESP_OK;
}

static esp_err_t fake_read_power(muse_power_t *out)
{
    *out = s_power;
    return ESP_OK;
}

static muse_board_t s_board = {
    .audio_init = audio_init,
    .read_power = fake_read_power,
    .mic_slot = 0,
    .battery_max_volume = 70,
};
const muse_board_t *muse_board = &s_board;

static void test_pure_helper(void)
{
    /* USB powered with cap=70: always clamped to ceiling (> 70 -> 70), bounded to 0..100. */
    assert(muse_audio_effective_volume(100, 70, true) == 70);
    assert(muse_audio_effective_volume(85, 70, true) == 70);
    assert(muse_audio_effective_volume(71, 70, true) == 70);
    assert(muse_audio_effective_volume(70, 70, true) == 70);
    assert(muse_audio_effective_volume(40, 70, true) == 40);
    assert(muse_audio_effective_volume(0, 70, true) == 0);
    assert(muse_audio_effective_volume(-5, 70, true) == 0);
    assert(muse_audio_effective_volume(120, 70, true) == 70);

    /* Battery powered with cap=70: values > 70 clamped, <= 70 unchanged. */
    assert(muse_audio_effective_volume(100, 70, false) == 70);
    assert(muse_audio_effective_volume(85, 70, false) == 70);
    assert(muse_audio_effective_volume(71, 70, false) == 70);
    assert(muse_audio_effective_volume(70, 70, false) == 70);
    assert(muse_audio_effective_volume(40, 70, false) == 40);
    assert(muse_audio_effective_volume(0, 70, false) == 0);
    assert(muse_audio_effective_volume(-3, 70, false) == 0);
    assert(muse_audio_effective_volume(150, 70, false) == 70);

    /* Board with no cap (0): never clamped on USB or battery, only bounded to 0..100. */
    assert(muse_audio_effective_volume(100, 0, true) == 100);
    assert(muse_audio_effective_volume(120, 0, true) == 100);
    assert(muse_audio_effective_volume(-5, 0, true) == 0);
    assert(muse_audio_effective_volume(100, 0, false) == 100);
    assert(muse_audio_effective_volume(70, 0, false) == 70);
}

int main(void)
{
    test_pure_helper();

    /* 1. Boot before first read_power() (usb=false): clamped to 70%. */
    assert(muse_audio_init(s_saved_vol, 24) == ESP_OK);
    assert(s_last_vol == 70);
    int writes = s_vol_writes;

    /* 2. First read_power() confirms USB: remains clamped to 70% with no redundant I2C write. */
    s_power = (muse_power_t){ .battery_pct = 80, .usb = true };
    muse_audio_refresh_volume();
    assert(s_last_vol == 70);
    assert(s_vol_writes == writes);
    assert(s_saved_vol == 85);

    /* 3. Repeated refresh while USB stays connected does no redundant I2C writes. */
    writes = s_vol_writes;
    muse_audio_refresh_volume();
    muse_audio_refresh_volume();
    assert(s_vol_writes == writes);

    /* 4. On USB: volume 100% is still clamped to 70%. */
    s_saved_vol = 100;
    muse_audio_set_volume(100);
    assert(s_last_vol == 70);

    /* 5. Unplug USB: stays clamped to 70% with no redundant I2C write, saved volume stays 100%. */
    writes = s_vol_writes;
    s_power = (muse_power_t){ .battery_pct = 80, .usb = false };
    muse_audio_refresh_volume();
    assert(s_last_vol == 70);
    assert(s_vol_writes == writes);
    assert(s_saved_vol == 100);

    /* 6. Repeated refresh on battery does no redundant I2C writes. */
    writes = s_vol_writes;
    muse_audio_refresh_volume();
    assert(s_vol_writes == writes);

    /* 7. Adjusting volume: below/at cap passes through, above cap clamps, 0 stays muted. */
    muse_audio_set_volume(40);
    assert(s_last_vol == 40);
    muse_audio_set_volume(70);
    assert(s_last_vol == 70);
    muse_audio_set_volume(90);
    assert(s_last_vol == 70);
    muse_audio_set_volume(0);
    assert(s_last_vol == 0);

    /* 8. Rest and wake re-applies saved volume (100%) clamped to 70% on both battery and USB. */
    muse_audio_power(false);
    muse_audio_power(true);
    assert(s_last_vol == 70);

    s_power = (muse_power_t){ .battery_pct = 80, .usb = true };
    muse_audio_power(false);
    muse_audio_power(true);
    assert(s_last_vol == 70);

    /* 9. Board with battery_max_volume = 0 (e.g. CoreS3): never clamped on battery. */
    s_board.battery_max_volume = 0;
    s_power = (muse_power_t){ .battery_pct = 50, .usb = false };
    muse_audio_set_volume(100);
    assert(s_last_vol == 100);
    writes = s_vol_writes;
    muse_audio_refresh_volume();
    assert(s_vol_writes == writes);

    /* 10. Board without read_power: still clamped when battery_max_volume > 0. */
    s_board.battery_max_volume = 70;
    s_board.read_power = NULL;
    muse_audio_set_volume(90);
    assert(s_last_vol == 70);

    printf("ok\n");
    return 0;
}
"""


class StickS3AudioPowerTest(unittest.TestCase):
    def test_effective_volume_clamp_runtime(self) -> None:
        cc = shlex.split(os.environ.get("CC", "cc"))
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            files = {
                "fakes.h": FAKES,
                "harness.c": HARNESS,
                "sdkconfig.h": "#define CONFIG_SPIRAM 1\n",
            }
            for name in (
                "esp_check.h", "esp_codec_dev.h", "esp_heap_caps.h", "esp_log.h",
                "esp_timer.h", "esp_err.h", "freertos/FreeRTOS.h",
                "freertos/semphr.h", "freertos/task.h", "driver/gpio.h", "lvgl.h",
            ):
                files[name] = '#include "fakes.h"\n'
            for name, text in files.items():
                (stage / name).parent.mkdir(parents=True, exist_ok=True)
                (stage / name).write_text(text)
            exe = stage / "run"
            build = subprocess.run(
                cc + [
                    "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-Wno-unused-parameter",
                    *sanitizer_flags(),
                    "-I", str(stage), "-I", str(MUSE), "-I", str(MUSE.parent / "muse_mirror"),
                    str(stage / "harness.c"),
                    str(MUSE / "muse_audio.c"),
                    str(MUSE / "muse_audio_dma.c"),
                    str(MUSE / "muse_spk_dsp.c"),
                    "-lm", "-o", str(exe),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(build.returncode, 0, build.stderr)
            run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("ok\n", run.stdout)

    def test_sticks3_board_and_sdkconfig_settings(self) -> None:
        board = (MUSE / "boards" / "board_m5stack_sticks3.c").read_text()
        self.assertRegex(
            board,
            r"\.hw_gain\s*=\s*\{\s*\.pa_voltage\s*=\s*3\.3f?\s*,\s*\.codec_dac_voltage\s*=\s*3\.3f?\s*\}",
            "StickS3 ES8311 hw_gain should be 0 dB (3.3 V / 3.3 V), not 5.0 V / 3.3 V (+3.6 dB boost)",
        )
        m_cap = re.search(r"\.battery_max_volume\s*=\s*(\d+)", board)
        self.assertIsNotNone(m_cap, "StickS3 must set battery_max_volume")
        cap = int(m_cap.group(1))
        self.assertGreaterEqual(cap, 40)
        self.assertLessEqual(cap, 70)
        self.assertIn(".read_power = read_power", board)

        cfg = (DEVICES / "sdkconfig.muse-m5stack-sticks3").read_text()
        m_vol = re.search(r"^CONFIG_MUSE_DEFAULT_VOLUME=(\d+)$", cfg, re.M)
        self.assertIsNotNone(m_vol, "StickS3 should set CONFIG_MUSE_DEFAULT_VOLUME")
        self.assertLessEqual(int(m_vol.group(1)), cap)
        self.assertIn("CONFIG_MUSE_TTS_GAIN_DB=0", cfg)
        self.assertIn("CONFIG_MUSE_STATIC_BUFFERS_IN_PSRAM=y", cfg)
        self.assertIn("CONFIG_MUSE_STACKS_IN_PSRAM=y", cfg)

        inp = (MUSE / "muse_input.c").read_text()
        self.assertRegex(
            inp,
            r"muse_state_set_power\(&?p\);\s*muse_audio_refresh_volume\(\);",
            "muse_input.c must refresh effective volume after updating power state",
        )

    def test_pcm_stream_buffers_have_even_usable_capacity(self) -> None:
        # ESP-IDF's xStreamBufferCreateWithCaps() uses static creation, which
        # reserves 1 byte, so 16-bit PCM buffers must pass (EVEN_BYTES + 1).
        # Dynamic xStreamBufferCreate() adds the sentinel byte internally, so
        # it must pass EVEN_BYTES without + 1.
        chat = (MUSE / "muse_chat_session.cpp").read_text()
        self.assertRegex(chat, r"s_in\s*=\s*xStreamBufferCreateWithCaps\(IN_BYTES\s*\+\s*1,")
        self.assertRegex(chat, r"s_out\s*=\s*xStreamBufferCreateWithCaps\(OUT_BYTES\s*\+\s*1,")

        tts = (MUSE / "muse_tts.c").read_text()
        self.assertRegex(tts, r"xStreamBufferCreateWithCaps\(TTS_PCM_BUF_BYTES\s*\+\s*1,")
        self.assertRegex(tts, r"xStreamBufferCreate\(TTS_PCM_BUF_FALLBACK_BYTES,")

        call = (MUSE / "muse_voice_call.cpp").read_text()
        self.assertRegex(call, r"s_in\s*=\s*xStreamBufferCreateWithCaps\(CALL_IN_BYTES\s*\+\s*1,")
        self.assertRegex(call, r"s_out\s*=\s*xStreamBufferCreateWithCaps\(CALL_OUT_BYTES\s*\+\s*1,")


if __name__ == "__main__":
    unittest.main()
