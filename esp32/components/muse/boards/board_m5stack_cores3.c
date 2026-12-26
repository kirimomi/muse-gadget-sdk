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

/*
 * M5Stack CoreS3 (K128). Pin map, power rails, LCD, touch and codecs come from
 * Espressif's BSP: https://github.com/espressif/esp-bsp/tree/master/bsp/m5stack_core_s3
 * 320x240 ILI9342C LCD, FT6336U touch, AW88298 speaker, ES7210 dual mic.
 * The AXP2101 PMU powers the LCD backlight, codecs and camera through its LDOs
 * (the BSP switches them on as each part starts) and reports the battery.
 * There is no user button besides PWR, which only the PMU sees: it is talk,
 * read from the PMU's key IRQ latches. The touchscreen runs the menus.
 */
#include "bsp/esp-bsp.h"    /* first: the BSP's display.h doesn't include esp_err.h itself */
#include "bsp/display.h"
#include "bsp/touch.h"
#include "esp_check.h"
#include "esp_lcd_panel_ops.h"
#include "esp_log.h"
#include "esp_lv_adapter.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "muse_adapter_draw.h"
#include "muse_board.h"
#include "muse_lcd_touch_read.h"
#include "muse_audio.h"
#include "muse_lvgl_hold.h"   /* every pause bounded (muse_lvgl_hold.h) */
#include "muse_mem.h"
#include "muse_pmu.h"
#if CONFIG_MUSE_CORES3_CAMERA
#include "boards/cores3_camera.h"
#endif

#define PMU_KEY_EVERY 2         /* poll the PMU over I2C every 20 ms */

/* CoreS3 AXP2101 audio rails (M5Unified Power_Class.inl / CoreS3 schematic):
 *   ALDO1 (0x90 bit 0, 0x92) = 1.8 V -> AW88298 speaker amp
 *   ALDO2 (0x90 bit 1, 0x93) = 3.3 V -> ES7210 dual mic codec
 * CoreS3 has no I2C isolator on ES7210 (powered by ALDO2), so audio rails
 * stay powered on across sleep. init() ensures both rails are up at boot in
 * case an earlier firmware left them off across reset (and to work around
 * the BSP's ALDO1/ALDO2 enable bit swap). */
#define AUDIO_RAILS         (MUSE_PMU_LDO_ALDO1 | MUSE_PMU_LDO_ALDO2)
#define AUDIO_ALDO1_MV      1800
#define AUDIO_ALDO2_MV      3300
#define CODEC_RAIL_UP_MS    10      /* wait for ALDO1/ALDO2 to settle */

static const char *TAG = "board";
static esp_lcd_panel_handle_t s_panel;
static esp_lcd_touch_handle_t s_tp;
static esp_codec_dev_handle_t s_spk, s_mic;
static bool s_pmu;

static esp_err_t init(void)
{
    ESP_RETURN_ON_ERROR(bsp_i2c_init(), TAG, "i2c init");
#if CONFIG_MUSE_CORES3_CAMERA
    cores3_camera_register(bsp_i2c_get_handle());
#endif
    /* Only the PMU sees PWR: latch its edges for poll_buttons(). */
    esp_err_t err = muse_pmu_init(bsp_i2c_get_handle(), true);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "PMU unavailable (%s): no talk button or battery status", esp_err_to_name(err));
        return ESP_OK;
    }
    s_pmu = true;
    /* PWR talks: the 10 s hold-off back on, whatever a reset in a held talk
     * left (a 16 s shutdown cleared then stays off, the datasheet default). */
    (void)muse_pmu_set_key_shutdown(true);   /* logs if it can't */
    if (muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO1, AUDIO_ALDO1_MV) == ESP_OK &&
        muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO2, AUDIO_ALDO2_MV) == ESP_OK &&
        muse_pmu_set_ldo(AUDIO_RAILS, true) == ESP_OK) {
        vTaskDelay(pdMS_TO_TICKS(CODEC_RAIL_UP_MS));
    } else {
        ESP_LOGW(TAG, "audio rails (ALDO1/ALDO2) boot-on failed");
    }
    return ESP_OK;
}

/* Two 6.4 KB internal DMA buffers, not the BSP's default full-height one.
 * Running LVGL through esp_lv_adapter lets display_pause() stop the worker
 * and tick timer cleanly for tickless light sleep, while keeping the BSP's
 * panel (ILI9342C/E auto-detect) and touch init. */
static lv_display_t *display_start(lv_indev_t **touch)
{
    esp_lv_adapter_config_t adapter_cfg = ESP_LV_ADAPTER_DEFAULT_CONFIG();
    adapter_cfg.task_core_id = MUSE_UI_CORE;
    adapter_cfg.task_priority = MUSE_UI_PRIORITY;
    /* The 8 KB default is tight when settings lists Wi-Fi scan results; keep
     * the 10 KB stack this board already runs with. */
    adapter_cfg.task_stack_size = 10240;
    if (esp_lv_adapter_init(&adapter_cfg) != ESP_OK) {
        return NULL;
    }

    esp_lcd_panel_io_handle_t io = NULL;
    const bsp_display_config_t panel_cfg = {
        .max_transfer_sz = BSP_LCD_H_RES * CONFIG_BSP_LCD_DRAW_BUF_HEIGHT * sizeof(uint16_t),
    };
    if (bsp_display_new(&panel_cfg, &s_panel, &io) != ESP_OK) {
        return NULL;
    }
    if (esp_lcd_panel_disp_on_off(s_panel, true) != ESP_OK) {
        return NULL;
    }

    /* esp_lv_adapter byte-swaps RGB565 for ESP_LV_ADAPTER_PANEL_IF_OTHER. */
    const esp_lv_adapter_display_config_t disp_cfg = {
        .panel = s_panel,
        .panel_io = io,
        .profile = {
            .interface = ESP_LV_ADAPTER_PANEL_IF_OTHER,
            .rotation = ESP_LV_ADAPTER_ROTATE_0,
            .hor_res = BSP_LCD_H_RES,
            .ver_res = BSP_LCD_V_RES,
            .buffer_height = CONFIG_BSP_LCD_DRAW_BUF_HEIGHT,
            .use_psram = false,
            .require_double_buffer = true,
        },
        .tear_avoid_mode = ESP_LV_ADAPTER_TEAR_AVOID_MODE_NONE,
    };
    lv_display_t *disp = esp_lv_adapter_register_display(&disp_cfg);
    const esp_lv_adapter_draw_bitmap_callbacks_t draw = { .custom_draw_bitmap = muse_adapter_draw_bitmap };
    if (!disp || esp_lv_adapter_set_draw_bitmap_callbacks(disp, &draw, NULL) != ESP_OK) {
        return NULL;
    }

    if (bsp_touch_new(NULL, &s_tp) != ESP_OK) {
        return NULL;
    }
    esp_lv_adapter_touch_config_t tp_cfg = ESP_LV_ADAPTER_TOUCH_DEFAULT_CONFIG(disp, s_tp);
    tp_cfg.callbacks.custom_touch_read = muse_lcd_touch_read;   /* a failed read is no lift */
    *touch = esp_lv_adapter_register_touch(&tp_cfg);
    if (!*touch || esp_lv_adapter_start() != ESP_OK) {
        return NULL;
    }
    return disp;
}

static bool display_lock(int timeout_ms)
{
    return esp_lv_adapter_lock(timeout_ms) == ESP_OK;
}

static void set_brightness(int pct)
{
    bsp_display_brightness_set(pct);
}

static void panel_sleep(bool sleep)
{
    if (s_panel) {
        esp_lcd_panel_disp_sleep(s_panel, sleep);   /* SLPIN/SLPOUT; GRAM is kept */
    }
}

/*
 * Screen off: LVGL stops through the shared holder, so nothing polls the
 * FT6336U over I2C and it drops into its own monitor mode. Putting it into
 * hibernate (0xA5 = 3) would need a hardware reset to wake, which is wired
 * through the expander and loses driver state.
 */
static void display_pause(bool pause)
{
    if (pause) {
        muse_lvgl_hold(MUSE_LVGL_HOLD_SCREEN, true);   /* bounded, shared with video */
    } else {
        muse_lvgl_hold(MUSE_LVGL_HOLD_SCREEN, false);
    }
}

static esp_err_t audio_init(esp_codec_dev_handle_t *spk, esp_codec_dev_handle_t *mic)
{
    /* Muse records two slots; the BSP's no-argument default is 22.05 kHz. */
    const i2s_std_config_t cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(MUSE_AUDIO_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = BSP_I2S_MCLK,
            .bclk = BSP_I2S_SCLK,
            .ws = BSP_I2S_LCLK,
            .dout = BSP_I2S_DOUT,
            .din = BSP_I2S_DSIN,
        },
    };
    ESP_RETURN_ON_ERROR(bsp_audio_init(&cfg), TAG, "duplex audio init");
    *spk = s_spk = bsp_audio_codec_speaker_init();
    *mic = s_mic = bsp_audio_codec_microphone_init();
    return *spk && *mic ? ESP_OK : ESP_FAIL;
}

static void set_mic_gain(esp_codec_dev_handle_t mic, int db)
{
    /* ES7210 PGA steps are 3 dB; snap so the UI shows what's applied. */
    db = (db / 3) * 3;
    /* esp_codec_dev rounds 33 dB down to 30; the next real step up is 34.5. */
    esp_codec_dev_set_in_gain(mic, db == 33 ? 34.5f : (float)db);
}

static unsigned poll_buttons(void)
{
    static unsigned tick;
    static bool held, click_down;   /* PWR down at the last read; a click's release, due at this poll */
    static unsigned held_polls;
    unsigned ev = click_down ? MUSE_BTN_TALK_RELEASE : 0;
    click_down = false;
    if (!s_pmu || !muse_pmu_key_due(&tick, PMU_KEY_EVERY)) {
        return ev;
    }
    unsigned key = muse_pmu_poll_key();
    bool press = key & MUSE_PMU_KEY_PRESS, release = key & MUSE_PMU_KEY_RELEASE, was_held = held;
    if (press && release) {
        /* Both edges in one read: a click from up (a press and its release, a tap); held at the last read, its
         * release, a new press and that one's release too (a new press still down comes at the next read:
         * muse_pmu_poll_key). Either way PWR counts as up after it: held, the new press takes the turn (talk_button's order) and lets it go at the next poll, so
         * a turn never stays open with PWR up (one still held talks again at its next press). */
        ev |= MUSE_BTN_TALK_PRESS | MUSE_BTN_TALK_RELEASE;
        click_down = held;
        held = false;
        held_polls = 0;
    } else if (press || release) {
        held = press;
        held_polls = 0;
        ev |= press ? MUSE_BTN_TALK_PRESS : MUSE_BTN_TALK_RELEASE;
    } else if (held && ++held_polls >= 1000) {      /* 1000 * 20 ms = 20 s */
        /* Re-enable key shutdown after 20 s without a release (> MAX_SECS) so a
         * lost release edge cannot leave 10 s hardware power-off disabled. */
        held = false;
        held_polls = 0;
    }
    /* A talk can outlast the PMU's hold-off: held, PWR mustn't power off. */
    if (held != was_held) {
        (void)muse_pmu_set_key_shutdown(!held);   /* logs if it can't */
    }
    return ev;
}

static esp_err_t read_power(muse_power_t *out)
{
    return s_pmu ? muse_pmu_read_power(out) : ESP_ERR_INVALID_STATE;
}

static esp_err_t power_off(void)
{
    ESP_RETURN_ON_FALSE(s_pmu, ESP_ERR_INVALID_STATE, TAG, "no PMU");
    ESP_RETURN_ON_ERROR(bsp_display_backlight_off(), TAG, "backlight off");
    muse_lvgl_hold(MUSE_LVGL_HOLD_SCREEN, true);
    panel_sleep(true);
    if (s_spk) {
        esp_codec_dev_close(s_spk);
    }
    if (s_mic) {
        esp_codec_dev_close(s_mic);
    }
    /* PWR turns it back on. */
    esp_err_t err = muse_pmu_power_off();
    /* If the PMU didn't cut power, leave the UI able to report the failure. */
    panel_sleep(false);
    muse_lvgl_hold(MUSE_LVGL_HOLD_SCREEN, false);
    return err;
}

/* SAFE mode (muse_board_t.safe_display_off): the backlight off on the AXP2101. */
static void safe_display_off(void)
{
    if (bsp_i2c_init() == ESP_OK) {
        bsp_display_backlight_off();   /* the AXP2101's backlight LDO off (the BSP opens the PMU itself) */
    }
}

static const muse_board_t s_board = {
#if CONFIG_MUSE_BOARD_M5STACK_CORES3LITE
    /* The CoreS3 Lite (K128-Lite) is the CoreS3 without the camera, proximity
     * sensor, IMU, RTC and SD slot, with a 200 mAh battery: everything this
     * file drives is the same part on the same pins. */
    .name = "M5Stack CoreS3 Lite",
#else
    .name = "M5Stack CoreS3",
#endif
    .width = BSP_LCD_H_RES,
    .height = BSP_LCD_V_RES,
    .round = false,
    .touch = true,
    .diagonal_in = 2.0f,
    .talk_button = "power",
    .talk_hint = { LV_ALIGN_TOP_LEFT, 8, 8 },
    .frame_ms = 40,
    .init = init,
    .display_start = display_start,
    .display_lock = display_lock,
    .display_unlock = esp_lv_adapter_unlock,
    .set_brightness = set_brightness,
    .panel_sleep = panel_sleep,
    .display_pause = display_pause,
    .safe_display_off = safe_display_off,
    .audio_init = audio_init,
    .mic_slot = -1,
    .set_mic_gain = set_mic_gain,
    .poll_buttons = poll_buttons,
    .read_power = read_power,
    .charged = MUSE_CHARGED_DONE,   /* the AXP2101's charge-done state */
    .power_off = power_off,
};

const muse_board_t *muse_board_get(void)
{
    return &s_board;
}
