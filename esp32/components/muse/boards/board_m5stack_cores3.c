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
#include "driver/gpio.h"
#include "esp_check.h"
#include "esp_lcd_panel_ops.h"
#include "esp_log.h"
#include "esp_lv_adapter.h"
#include "esp_rom_gpio.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "muse_board.h"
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
 * espressif/m5stack_core_s3 4.1.0 bsp_pmu_axp_2101_enable() ignores `enable`
 * (never clears LDO enable bits) and swaps ALDO1/ALDO2 enable bits between
 * SPEAKER and MIC, so codec_power() drives these rails via muse_pmu directly. */
#define AUDIO_RAILS         (MUSE_PMU_LDO_ALDO1 | MUSE_PMU_LDO_ALDO2)
#define AUDIO_ALDO1_MV      1800
#define AUDIO_ALDO2_MV      3300
#define CODEC_MIN_OFF_US    50000   /* let bypass caps discharge for clean POR */
#define CODEC_RAIL_UP_MS    10      /* wait for ALDO1/ALDO2 to settle before AW_RST high */
#define CODEC_RESET_UP_MS   10      /* wait for AW88298/ES7210 I2C ready after reset */

static const char *TAG = "board";
static esp_lcd_panel_handle_t s_panel;
static esp_lcd_touch_handle_t s_tp;
static esp_codec_dev_handle_t s_spk, s_mic;
static bool s_pmu;
static bool s_codec_off;
static bool s_i2s_parked;
static int64_t s_codec_off_at;
static const gpio_num_t s_i2s_pins[] = {
    BSP_I2S_MCLK, BSP_I2S_SCLK, BSP_I2S_LCLK, BSP_I2S_DOUT, BSP_I2S_DSIN,
};
static gpio_io_config_t s_i2s_saved[5];

static esp_err_t init(void)
{
    ESP_RETURN_ON_ERROR(bsp_i2c_init(), TAG, "i2c init");
#if CONFIG_MUSE_CORES3_CAMERA
    cores3_camera_register(bsp_i2c_get_handle());
#endif
    /* Only the PMU sees PWR: latch its edges for poll_buttons(). Leave its
     * rails alone; the BSP owns them. */
    esp_err_t err = muse_pmu_init(bsp_i2c_get_handle(), true);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "PMU unavailable (%s): no talk button or battery status", esp_err_to_name(err));
        return ESP_OK;
    }
    s_pmu = true;
    /* PWR talks: the 10 s hold-off back on, whatever a reset in a held talk
     * left (a 16 s shutdown cleared then stays off, the datasheet default). */
    (void)muse_pmu_set_key_shutdown(true);   /* logs if it can't */
    return ESP_OK;
}

static lv_display_t *display_start(lv_indev_t **touch)
{
    /* Two 6.4 KB internal DMA buffers, not the BSP's default full-height one.
     * Running LVGL through esp_lv_adapter lets display_pause() stop the worker
     * and tick timer cleanly for tickless light sleep, while keeping the BSP's
     * panel (ILI9342C/E auto-detect) and touch init. */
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
    if (!disp) {
        return NULL;
    }

    if (bsp_touch_new(NULL, &s_tp) != ESP_OK) {
        return NULL;
    }
    const esp_lv_adapter_touch_config_t tp_cfg = ESP_LV_ADAPTER_TOUCH_DEFAULT_CONFIG(disp, s_tp);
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

static void i2s_park(bool park)
{
    if (park == s_i2s_parked) {
        return;
    }
    for (int i = 0; i < 5; i++) {
        gpio_num_t pin = s_i2s_pins[i];
        bool input = pin == BSP_I2S_DSIN;
        if (park) {
            gpio_get_io_config(pin, &s_i2s_saved[i]);
            if (!input) {
                gpio_set_level(pin, 0);
            }
            gpio_set_direction(pin, input ? GPIO_MODE_INPUT : GPIO_MODE_OUTPUT);
            gpio_set_pull_mode(pin, GPIO_FLOATING);
            continue;
        }
        const gpio_io_config_t *io = &s_i2s_saved[i];
        gpio_set_pull_mode(pin, io->pu && io->pd ? GPIO_PULLUP_PULLDOWN
                                : io->pu         ? GPIO_PULLUP_ONLY
                                : io->pd         ? GPIO_PULLDOWN_ONLY
                                                 : GPIO_FLOATING);
        if (!input) {
            gpio_set_direction(pin, io->ie ? GPIO_MODE_INPUT_OUTPUT : GPIO_MODE_OUTPUT);
            esp_rom_gpio_connect_out_signal(pin, io->sig_out, false, false);
        }
    }
    s_i2s_parked = park;
}

static void set_aw_rst(bool high)
{
    esp_io_expander_handle_t ioe = bsp_io_expander_init();
    if (!ioe) {
        ESP_LOGW(TAG, "IO expander unavailable for AW_RST");
        return;
    }
    (void)esp_io_expander_set_dir(ioe, BSP_SPEAKER_EN, IO_EXPANDER_OUTPUT);
    (void)esp_io_expander_set_level(ioe, BSP_SPEAKER_EN, high ? 1 : 0);
}

/* AW88298 loses its one-time aw88298_open() setup when ALDO1 is cut;
 * esp_codec_dev_open() only runs set_fs/enable/set_vol, so restore it here. */
static void reinit_aw88298(void)
{
    static const struct { int reg, val; } regs[] = {
        { 0x00, 0x55aa },   /* RESET */
        { 0x04, 0x4040 },   /* SYSCTRL: I2SEN=1, AMPPD=0, PWDN=0 */
        { 0x05, 0x0008 },   /* SYSCTRL2: RMSE=0, HAGCE=0, HDCCE=0, HMUTE=0 */
        { 0x06, 0x3CC8 },   /* I2SCTRL: 16-bit BCK mode */
        { 0x0C, 0x3064 },   /* HAGCCFG4: initial volume (applied again on open) */
        { 0x61, 0x0673 },   /* BSTCTRL2: boost mode disabled */
    };
    bool ok = true;
    for (size_t i = 0; i < sizeof(regs) / sizeof(regs[0]); i++) {
        if (esp_codec_dev_write_reg(s_spk, regs[i].reg, regs[i].val) != ESP_CODEC_DEV_OK) {
            ok = false;
        }
    }
    if (!ok) {
        ESP_LOGW(TAG, "AW88298 setup after power-up failed");
    }
}

/* ES7210 loses its one-time es7210_open() setup (including MIC12/34 2.87 V
 * bias and HPF) when ALDO2 is cut; restore before esp_codec_dev_open(). */
static void reinit_es7210(void)
{
    static const struct { int reg, val; } pre_mode[] = {
        { 0x00, 0xff },   /* RESET */
        { 0x00, 0x41 },
        { 0x01, 0x3f },   /* CLOCK_OFF */
        { 0x09, 0x30 },   /* TIME_CONTROL0 */
        { 0x0A, 0x30 },   /* TIME_CONTROL1 */
        { 0x23, 0x2a },   /* ADC12_HPF2 */
        { 0x22, 0x0a },   /* ADC12_HPF1 */
        { 0x20, 0x0a },   /* ADC34_HPF2 */
        { 0x21, 0x2a },   /* ADC34_HPF1 */
    };
    static const struct { int reg, val; } post_mode[] = {
        { 0x40, 0x43 },   /* ANALOG: vdda=3.3V, VMID 5k */
        { 0x41, 0x70 },   /* MIC12_BIAS: 2.87V */
        { 0x42, 0x70 },   /* MIC34_BIAS: 2.87V */
        { 0x07, 0x20 },   /* OSR */
        { 0x02, 0xc1 },   /* MAINCLK / DLL */
    };
    bool ok = true;
    for (size_t i = 0; i < sizeof(pre_mode) / sizeof(pre_mode[0]); i++) {
        if (esp_codec_dev_write_reg(s_mic, pre_mode[i].reg, pre_mode[i].val) != ESP_CODEC_DEV_OK) {
            ok = false;
        }
    }
    int mode = 0;
    if (esp_codec_dev_read_reg(s_mic, 0x08, &mode) == ESP_CODEC_DEV_OK) {
        if (esp_codec_dev_write_reg(s_mic, 0x08, mode & ~0x01) != ESP_CODEC_DEV_OK) {
            ok = false;
        }
    } else {
        ok = false;
    }
    for (size_t i = 0; i < sizeof(post_mode) / sizeof(post_mode[0]); i++) {
        if (esp_codec_dev_write_reg(s_mic, post_mode[i].reg, post_mode[i].val) != ESP_CODEC_DEV_OK) {
            ok = false;
        }
    }
    if (!ok) {
        ESP_LOGW(TAG, "ES7210 setup after power-up failed");
    }
}

static void codec_power(bool on)
{
    if (!s_pmu) {
        return;
    }
    if (!on) {
        if (s_codec_off) {
            return;
        }
        if (s_spk || s_mic) {
            i2s_park(true);
        }
        set_aw_rst(false);
        if (muse_pmu_set_ldo(AUDIO_RAILS, false) != ESP_OK) {
            ESP_LOGW(TAG, "audio rails (ALDO1/ALDO2) off failed");
        }
        s_codec_off = true;
        s_codec_off_at = esp_timer_get_time();
        ESP_LOGI(TAG, "audio rails off (ALDO1/ALDO2)");
        return;
    }
    /* Boot call (before audio_init creates s_spk/s_mic): ensure ALDO1 (1.8 V)
     * and ALDO2 (3.3 V) are powered up cleanly even if a prior sleep left them
     * off, working around the BSP's ALDO1/ALDO2 enable bit swap. */
    if (!s_spk && !s_mic) {
        if (muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO1, AUDIO_ALDO1_MV) == ESP_OK &&
            muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO2, AUDIO_ALDO2_MV) == ESP_OK &&
            muse_pmu_set_ldo(AUDIO_RAILS, true) == ESP_OK) {
            vTaskDelay(pdMS_TO_TICKS(CODEC_RAIL_UP_MS));
        }
        s_codec_off = false;
        return;
    }
    if (!s_codec_off) {
        return;
    }
    int64_t off_us = esp_timer_get_time() - s_codec_off_at;
    if (off_us < CODEC_MIN_OFF_US) {
        vTaskDelay(pdMS_TO_TICKS((CODEC_MIN_OFF_US - off_us) / 1000 + 1));
    }
    if (muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO1, AUDIO_ALDO1_MV) != ESP_OK ||
        muse_pmu_set_ldo_mv(MUSE_PMU_LDO_ALDO2, AUDIO_ALDO2_MV) != ESP_OK ||
        muse_pmu_set_ldo(AUDIO_RAILS, true) != ESP_OK) {
        ESP_LOGW(TAG, "audio rails (ALDO1/ALDO2) on failed");
        return;
    }
    vTaskDelay(pdMS_TO_TICKS(CODEC_RAIL_UP_MS));
    set_aw_rst(true);
    vTaskDelay(pdMS_TO_TICKS(CODEC_RESET_UP_MS));
    i2s_park(false);
    if (s_spk) {
        reinit_aw88298();
    }
    if (s_mic) {
        reinit_es7210();
    }
    s_codec_off = false;
    ESP_LOGI(TAG, "audio rails on (ALDO1/ALDO2)");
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
    if (!s_pmu || tick++ % PMU_KEY_EVERY) {
        return 0;
    }
    unsigned key = muse_pmu_poll_key();
    bool press = key & MUSE_PMU_KEY_PRESS, release = key & MUSE_PMU_KEY_RELEASE;
    /* A talk can outlast the PMU's hold-off: held, PWR mustn't power off.
     * Both edges in one read leave PWR as it was (talk_button's order). */
    if (press != release) {
        (void)muse_pmu_set_key_shutdown(release);   /* logs if it can't */
    }
    return (press ? MUSE_BTN_TALK_PRESS : 0) | (release ? MUSE_BTN_TALK_RELEASE : 0);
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
    .codec_power = codec_power,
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
