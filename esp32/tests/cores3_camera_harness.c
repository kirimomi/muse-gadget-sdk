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

/* boards/cores3_camera.c for test_cores3_camera.py, against a scripted
 * m5stack_core_s3 BSP, esp_video DVP device and esp_new_jpeg encoder. */
#include <assert.h>
#include <errno.h>
#include <stdalign.h>
#include <stdio.h>
#include <string.h>

#include "cores3_camera_fakes.h"
#include "cores3_camera.h"

#define MAX_W 640
#define MAX_H 480
#define QVGA_W 320
#define QVGA_H 240
#define FD    9

static struct fake_i2c_bus { int unused; } s_shared_bus;
static i2c_master_bus_handle_t expected_bus = &s_shared_bus;
static struct lv_indev { int unused; } s_touch_indev;

static bool power_on, video_live, streaming, sensor = true, frames = true;
static bool video_init_fail, streamoff_fail, unaligned_mmap, ext_ctrls_fail;
static bool display_ready = true, display_lock_ok = true, display_locked;
static int display_locks, display_unlocks, dqbuf_while_locked;
static int orientation_calls, last_hflip = -1, last_vflip = -1;
static int reqbufs_errno, streamon_errno;
static int deinit_busy_retries;
static int power_ons, power_offs, video_inits, video_deinits, opens, closes;
static int encoders_live, aligned_live, aligned_allocs;
static uint32_t fmt_w = QVGA_W, fmt_h = QVGA_H, fmt_pix = V4L2_PIX_FMT_YUYV;
static int broken_frames_before_good;
static int dqbuf_fail_after;
static int dqbuf_calls;
static int64_t now_us, power_on_at = -1;
static uint32_t jpeg_len_at_quality_ten = 1000, jpeg_len_fixed;
static uint8_t current_quality, last_quality;
static jpeg_pixel_format_t last_src_type;
static jpeg_subsampling_t last_subsampling;
static bool screen_asleep;
static int cues, beeps, shutters;
static char hint_log[8][32];
static int hint_countdown[8];
static int64_t hint_times[8];
static int beep_countdown[8];
static int64_t beep_times[8];
static int64_t shutter_time;
static bool shutter_before_encode;
static int configured_countdown_ms = MUSE_CAMERA_COUNTDOWN_DEFAULT_MS;

int muse_settings_camera_countdown_ms(void)
{
    return configured_countdown_ms;
}

/* 16-byte aligned frame storage (+16 bytes for unaligned offset testing). */
static alignas(16) uint8_t buffers[2][MAX_W * MAX_H * 2 + 16];

const char *esp_err_to_name(esp_err_t err)
{
    (void)err;
    return "err";
}

static int s_i2c_clk_div_writes;
static uint8_t s_i2c_clk_div_val;
static int s_i2c_dev_dummy;

esp_err_t i2c_master_bus_add_device(i2c_master_bus_handle_t bus, const i2c_device_config_t *cfg,
                                    i2c_master_dev_handle_t *out_dev)
{
    (void)bus;
    if (!cfg || !out_dev || cfg->device_address != 0x21) {
        return ESP_FAIL;
    }
    *out_dev = (i2c_master_dev_handle_t)&s_i2c_dev_dummy;
    return ESP_OK;
}

esp_err_t i2c_master_transmit(i2c_master_dev_handle_t dev, const uint8_t *buf, size_t len, int timeout_ms)
{
    (void)dev;
    (void)timeout_ms;
    if (len == 2 && buf[0] == 0x28) {
        s_i2c_clk_div_writes++;
        s_i2c_clk_div_val = buf[1];
    }
    return ESP_OK;
}

esp_err_t i2c_master_bus_rm_device(i2c_master_dev_handle_t dev)
{
    (void)dev;
    return ESP_OK;
}

size_t heap_caps_get_free_size(uint32_t caps)
{
    (void)caps;
    return 65536;
}

size_t heap_caps_get_largest_free_block(uint32_t caps)
{
    (void)caps;
    return 32768;
}

int64_t esp_timer_get_time(void)
{
    return now_us;
}

void vTaskDelay(uint32_t ticks)
{
    now_us += (int64_t)ticks * 1000;
}

lv_indev_t *bsp_display_get_input_dev(void)
{
    return display_ready ? &s_touch_indev : NULL;
}

bool bsp_display_lock(uint32_t timeout_ms)
{
    assert(display_ready && !display_locked && timeout_ms > 0);
    if (!display_lock_ok) {
        return false;
    }
    display_locked = true;
    display_locks++;
    return true;
}

void bsp_display_unlock(void)
{
    assert(display_locked);
    display_locked = false;
    display_unlocks++;
}

esp_err_t bsp_feature_enable(bsp_feature_t feature, bool enable)
{
    assert(feature == BSP_FEATURE_CAMERA);
    if (enable) {
        assert(!power_on && !video_live);
        power_on = true;
        power_ons++;
        power_on_at = now_us;
    } else {
        power_on = false;
        power_offs++;
    }
    return ESP_OK;
}

esp_err_t esp_video_init(const esp_video_init_config_t *config)
{
    static const gpio_num_t expected_data[8] = { 39, 40, 41, 42, 15, 16, 48, 47 };
    const esp_video_init_dvp_config_t *d = config ? config->dvp : NULL;
    assert(d && !video_live);
    /* Power rails and AW9523B enable must be up and settled before SCCB probe. */
    assert(power_on && now_us - power_on_at >= 100000);
    assert(!d->sccb_config.init_sccb && d->sccb_config.i2c_handle == expected_bus);
    assert(d->sccb_config.freq == 100000);
    assert(d->reset_pin == GPIO_NUM_NC && d->pwdn_pin == GPIO_NUM_NC);
    assert(d->dvp_pin.data_width == 8);
    assert(memcmp(d->dvp_pin.data_io, expected_data, sizeof(expected_data)) == 0);
    assert(d->dvp_pin.vsync_io == 46 && d->dvp_pin.de_io == 38 && d->dvp_pin.pclk_io == 45);
    assert(d->dvp_pin.xclk_io == GPIO_NUM_NC && d->xclk_freq == 20000000);
    video_inits++;
    if (video_init_fail) {
        return ESP_FAIL;
    }
    video_live = true;
    return ESP_OK;
}

esp_err_t esp_video_deinit(void)
{
    assert(video_live && !streaming);
    if (deinit_busy_retries > 0) {
        deinit_busy_retries--;
        return ESP_ERR_INVALID_STATE;
    }
    video_live = false;
    video_deinits++;
    return ESP_OK;
}

int fake_open(const char *path, int flags)
{
    assert(video_live && strcmp(path, "/dev/video2") == 0 && flags == O_RDONLY);
    if (!sensor) {
        return -1;
    }
    opens++;
    return FD;
}

int fake_close(int fd)
{
    assert(fd == FD);
    closes++;
    return 0;
}

/* The frames' content is not inspected by the driver any more: smooth
 * textured scanlines are enough to tell the JPEG path got a frame. */
static void fill_frame(uint32_t idx)
{
    size_t row = (size_t)fmt_w * 2;
    for (int y = 0; y < fmt_h; y++) {
        for (size_t x = 0; x < row; x++) {
            buffers[idx][(size_t)y * row + x] = (uint8_t)((x >> 2) + (size_t)y * 2);
        }
    }
}

/* esp_video's DVP task: exists from STREAMON to STREAMOFF, created at the Wi-Fi
 * task's priority (configMAX_PRIORITIES - 2). */
#define DVP_DEFAULT_PRIO (configMAX_PRIORITIES - 2)
static bool dvp_task_present = true;
static int dvp_prio;
static int dvp_boosts;
static bool dvp_boosted_before_frames;
static int dqbuf_since_streamon;

TaskHandle_t xTaskGetHandle(const char *name)
{
    assert(strcmp(name, "dvp_task") == 0);
    return (streaming && dvp_task_present) ? (TaskHandle_t)&dvp_prio : NULL;
}

void vTaskPrioritySet(TaskHandle_t task, UBaseType_t priority)
{
    assert(task == (TaskHandle_t)&dvp_prio && streaming);
    dvp_prio = (int)priority;
    dvp_boosts++;
    dvp_boosted_before_frames = dqbuf_since_streamon == 0;
}

static size_t active_frame_bytes(void)
{
    size_t bpp = (fmt_pix == V4L2_PIX_FMT_GREY) ? 1 : 2;
    return (size_t)fmt_w * (size_t)fmt_h * bpp;
}

int fake_ioctl(int fd, unsigned long request, void *arg)
{
    assert(fd == FD && video_live);
    struct v4l2_buffer *b = arg;
    struct v4l2_format *f = arg;
    switch (request) {
    case VIDIOC_G_FMT:
        f->fmt.pix.width = fmt_w;
        f->fmt.pix.height = fmt_h;
        f->fmt.pix.pixelformat = fmt_pix;
        return 0;
    case VIDIOC_S_EXT_CTRLS: {
        struct v4l2_ext_controls *cs = arg;
        assert(cs && cs->ctrl_class == V4L2_CTRL_CLASS_USER && cs->controls);
        orientation_calls++;
        if (ext_ctrls_fail) {
            return -1;
        }
        for (uint32_t i = 0; i < cs->count; i++) {
            if (cs->controls[i].id == V4L2_CID_HFLIP) {
                last_hflip = cs->controls[i].value;
            } else if (cs->controls[i].id == V4L2_CID_VFLIP) {
                last_vflip = cs->controls[i].value;
            }
        }
        return 0;
    }
    case VIDIOC_REQBUFS:
        if (reqbufs_errno) {
            errno = reqbufs_errno;
            return -1;
        }
        return 0;
    case VIDIOC_QUERYBUF:
        assert(b->index < 2);
        b->length = (uint32_t)active_frame_bytes();
        b->m.offset = b->index;
        return 0;
    case VIDIOC_STREAMON:
        if (streamon_errno) {
            errno = streamon_errno;
            return -1;
        }
        streaming = true;
        dvp_prio = DVP_DEFAULT_PRIO;
        dqbuf_since_streamon = 0;
        return 0;
    case VIDIOC_STREAMOFF:
        if (streamoff_fail) {
            return -1;
        }
        streaming = false;
        return 0;
    case VIDIOC_DQBUF:
        assert(streaming);
        if (!frames || (dqbuf_fail_after > 0 && dqbuf_calls >= dqbuf_fail_after)) {
            return -1;
        }
        dqbuf_calls++;
        if (display_locked) {
            dqbuf_while_locked++;
        }
        int64_t frame_us = (fmt_w <= QVGA_W && fmt_h <= QVGA_H) ? 50000 : 62500;
        now_us += frame_us;
        b->index = (uint32_t)(now_us / frame_us) % 2;
        dqbuf_since_streamon++;
        if (fmt_pix == V4L2_PIX_FMT_YUYV && fmt_h > 120) {
            fill_frame(b->index);
        }
        if (broken_frames_before_good > 0) {
            broken_frames_before_good--;
            b->flags = (broken_frames_before_good % 2 == 0) ? V4L2_BUF_FLAG_ERROR : 0;
            b->bytesused = (uint32_t)(active_frame_bytes() / 2);
        } else {
            b->flags = 0;
            b->bytesused = (uint32_t)active_frame_bytes();
        }
        return 0;
    default:
        return 0;
    }
}

void *fake_mmap(void *addr, size_t len, int prot, int flags, int fd, long offset)
{
    (void)addr;
    (void)prot;
    (void)flags;
    assert(fd == FD && len == active_frame_bytes() && offset >= 0 && offset < 2);
    return buffers[offset] + (unaligned_mmap ? 4 : 0);
}

jpeg_error_t jpeg_enc_open(jpeg_enc_config_t *info, jpeg_enc_handle_t *jpeg_enc)
{
    /* Stream must already be stopped, display unlocked, and shutter played before encoding runs. */
    assert(info && jpeg_enc && !streaming && !display_locked && !info->task_enable);
    assert(info->width == (int)fmt_w && info->height == (int)fmt_h);
    assert(info->rotate == JPEG_ROTATE_0D);
    shutter_before_encode = (shutters == 1);
    current_quality = info->quality;
    last_src_type = info->src_type;
    last_subsampling = info->subsampling;
    encoders_live++;
    *jpeg_enc = &encoders_live;
    return JPEG_ERR_OK;
}

jpeg_error_t jpeg_enc_set_quality(const jpeg_enc_handle_t jpeg_enc, uint8_t q)
{
    assert(jpeg_enc && q >= 1 && q <= 100);
    current_quality = q;
    return JPEG_ERR_OK;
}

jpeg_error_t jpeg_enc_process(const jpeg_enc_handle_t jpeg_enc, const uint8_t *in_buf, int inbuf_size,
                              uint8_t *out_buf, int outbuf_size, int *out_size)
{
    assert(jpeg_enc && in_buf && out_buf && out_size);
    /* ESP32-S3 esp_new_jpeg requires 16-byte aligned input buffer. */
    assert(((uintptr_t)in_buf & 15u) == 0);
    assert((size_t)inbuf_size == active_frame_bytes());
    last_quality = current_quality;
    uint32_t len = jpeg_len_fixed ? jpeg_len_fixed : jpeg_len_at_quality_ten * current_quality / 10;
    if ((int)len > outbuf_size) {
        return JPEG_ERR_FAIL;
    }
    *out_size = (int)len;
    out_buf[0] = 0xFF;
    out_buf[1] = 0xD8;
    return JPEG_ERR_OK;
}

jpeg_error_t jpeg_enc_close(jpeg_enc_handle_t jpeg_enc)
{
    assert(jpeg_enc);
    encoders_live--;
    return JPEG_ERR_OK;
}

void *jpeg_calloc_align(size_t size, int aligned)
{
    assert(aligned == 16);
    void *p = NULL;
    if (posix_memalign(&p, 16, size) != 0) {
        return NULL;
    }
    memset(p, 0, size);
    aligned_live++;
    aligned_allocs++;
    return p;
}

void jpeg_free_align(void *data)
{
    if (!data) {
        return;
    }
    aligned_live--;
    free(data);
}

int mbedtls_base64_encode(unsigned char *dst, size_t dlen, size_t *olen,
                          const unsigned char *src, size_t slen)
{
    static const char abc[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    size_t need = (slen + 2) / 3 * 4;
    *olen = need;
    if (dlen < need + 1) {
        return -1;
    }
    size_t o = 0;
    for (size_t i = 0; i < slen; i += 3) {
        uint32_t v = (uint32_t)src[i] << 16 | (i + 1 < slen ? (uint32_t)src[i + 1] << 8 : 0)
                     | (i + 2 < slen ? (uint32_t)src[i + 2] : 0);
        dst[o++] = (unsigned char)abc[(v >> 18) & 63];
        dst[o++] = (unsigned char)abc[(v >> 12) & 63];
        dst[o++] = i + 1 < slen ? (unsigned char)abc[(v >> 6) & 63] : '=';
        dst[o++] = i + 2 < slen ? (unsigned char)abc[v & 63] : '=';
    }
    dst[o] = 0;
    return 0;
}

void muse_state_set_asleep(bool asleep)
{
    screen_asleep = asleep;
}

void muse_state_set_hint(const char *text)
{
    assert(video_live && power_on && !screen_asleep && !display_locked);
    assert(cues < (int)(sizeof(hint_log) / sizeof(hint_log[0])));
    snprintf(hint_log[cues], sizeof(hint_log[cues]), "%s", text);
    hint_countdown[cues] = cores3_camera_countdown();
    hint_times[cues] = now_us;
    cues++;
}

void muse_audio_camera_beep(void)
{
    assert(video_live && power_on && streaming && !screen_asleep && !display_locked);
    assert(beeps < (int)(sizeof(beep_times) / sizeof(beep_times[0])));
    beep_countdown[beeps] = cores3_camera_countdown();
    beep_times[beeps] = now_us;
    beeps++;
    now_us += 90000;   /* 90 ms countdown beep */
}

void muse_audio_camera_shutter(void)
{
    assert(video_live && power_on && !streaming && !screen_asleep && !display_locked);
    assert(cores3_camera_countdown() == 0);
    shutter_time = now_us;
    shutters++;
    now_us += 120000;   /* 120 ms shutter click */
}

static void reset_cues(void)
{
    cues = 0;
    beeps = 0;
    shutters = 0;
    shutter_time = 0;
    shutter_before_encode = false;
    dqbuf_calls = 0;
    display_locks = 0;
    display_unlocks = 0;
    dqbuf_while_locked = 0;
    orientation_calls = 0;
    last_hflip = -1;
    last_vflip = -1;
    memset(hint_log, 0, sizeof(hint_log));
    memset(hint_countdown, 0, sizeof(hint_countdown));
    memset(hint_times, 0, sizeof(hint_times));
    memset(beep_countdown, 0, sizeof(beep_countdown));
    memset(beep_times, 0, sizeof(beep_times));
}

static bool capture(char **b64, const char **error)
{
    *error = NULL;
    screen_asleep = true;
    reset_cues();
    bool ok = cores3_camera_capture(b64, error);
    assert(!power_on && !video_live && !streaming && !display_locked);
    assert(display_locks == display_unlocks);
    assert(cores3_camera_countdown() == 0);
    assert(opens == closes && encoders_live == 0 && aligned_live == 0);
    assert(ok == (*b64 != NULL) && ok == (*error == NULL));
    return ok;
}

int main(void)
{
    char *b64 = NULL;
    const char *error = NULL;

    /* Invalid output args are rejected without touching hardware. */
    assert(!cores3_camera_capture(NULL, &error));
    assert(!cores3_camera_capture(&b64, NULL));

    /* NULL I2C bus: fails cleanly without powering the camera. */
    cores3_camera_register(NULL);
    assert(power_ons == 0 && power_offs == 0 && cores3_camera_countdown() == 0);
    assert(!capture(&b64, &error) && strcmp(error, "no camera") == 0);
    assert(power_ons == 0 && video_inits == 0 && cues == 0 && beeps == 0 && shutters == 0);

    /* Register with shared I2C bus: stays powered off until capture. */
    cores3_camera_register(&s_shared_bus);
    assert(power_ons == 0 && power_offs == 0);

    /* esp_video_init failure: power turns off and esp_video_deinit is NOT called. */
    video_init_fail = true;
    assert(!capture(&b64, &error) && strcmp(error, "camera capture failed") == 0);
    assert(power_ons == 1 && power_offs == 1 && video_inits == 1 && video_deinits == 0);
    assert(cues == 0 && beeps == 0 && shutters == 0);
    video_init_fail = false;

    /* Missing sensor (e.g. CoreS3 Lite): esp_video tears down cleanly and power goes off. */
    sensor = false;
    assert(!capture(&b64, &error) && strcmp(error, "no camera") == 0);
    assert(power_ons == 2 && power_offs == 2 && video_inits == 2 && video_deinits == 1);
    assert(cues == 0 && beeps == 0 && shutters == 0);
    sensor = true;

    /* Unsupported V4L2 format: fails cleanly with teardown. */
    fmt_pix = 0xDEADBEEF;
    assert(!capture(&b64, &error) && strcmp(error, "unsupported camera format") == 0);
    assert(cues == 0 && beeps == 0 && shutters == 0);
    fmt_pix = V4L2_PIX_FMT_YUYV;

    /* Normal 320x240 QVGA YUYV capture: normalizes HFLIP/VFLIP to BSP defaults,
     * runs 3-2-1 countdown (0.5s steps) + beeps + shutter, pauses LVGL only for
     * the final quiet frame grab, skips driver-flagged frames, settles >= 1.5s,
     * and steps quality 90->80->70. */
    broken_frames_before_good = 4;
    jpeg_len_at_quality_ten = 20000;
    deinit_busy_retries = 3;   /* simulate shared I2C bus contention during deinit */
    int64_t start = now_us;
    assert(capture(&b64, &error));
    assert(now_us - start >= 1600000);   /* 100ms wake + >=1500ms countdown */
    assert(orientation_calls == 1 && last_hflip == BSP_CAMERA_HFLIP && last_vflip == BSP_CAMERA_VFLIP);
    assert(display_locks == 1 && display_unlocks == 1 && dqbuf_while_locked == 2);
    assert(last_quality == 70 && last_src_type == JPEG_PIXEL_FORMAT_YCbYCr && last_subsampling == JPEG_SUBSAMPLE_420);
    assert(deinit_busy_retries == 0 && !screen_asleep);
    assert(cues == 4 && beeps == 3 && shutters == 1 && shutter_before_encode);
    assert(strcmp(hint_log[0], "TAKING A PHOTO 3") == 0 && hint_countdown[0] == 3);
    assert(strcmp(hint_log[1], "TAKING A PHOTO 2") == 0 && hint_countdown[1] == 2);
    assert(strcmp(hint_log[2], "TAKING A PHOTO 1") == 0 && hint_countdown[2] == 1);
    assert(strcmp(hint_log[3], "PHOTO TAKEN") == 0 && hint_countdown[3] == 0);
    assert(beep_countdown[0] == 3 && beep_countdown[1] == 2 && beep_countdown[2] == 1);
    assert(beep_times[1] - beep_times[0] >= 500000 && beep_times[1] - beep_times[0] < 1000000);
    assert(beep_times[2] - beep_times[1] >= 500000 && beep_times[2] - beep_times[1] < 1000000);
    assert(shutter_time - beep_times[2] >= 500000 && shutter_time - beep_times[2] < 1000000);
    assert(aligned_allocs == 0);
    assert(strncmp(b64, "/9", 2) == 0 && strlen(b64) == (140000 + 2) / 3 * 4);
    free(b64);

    /* The DVP copy task is raised above the Wi-Fi task before the first frame
     * is read, and after the countdown one in-flight frame is discarded while
     * LVGL is paused before keeping the next clean frame (no retry loop). */
    dvp_boosts = 0;
    dvp_prio = 0;
    assert(capture(&b64, &error));
    assert(dvp_boosts == 1 && dvp_prio == configMAX_PRIORITIES - 1 && dvp_prio > DVP_DEFAULT_PRIO);
    assert(dvp_boosted_before_frames);
    assert(dqbuf_while_locked == 2);
    assert(dqbuf_calls <= 1500000 / 50000 + 4);
    free(b64);

    /* Orientation ioctl unsupported, display not started, or display lock timed
     * out: capture still proceeds cleanly without leaking a display lock. */
    ext_ctrls_fail = true;
    assert(capture(&b64, &error) && orientation_calls == 1);
    free(b64);
    ext_ctrls_fail = false;

    display_ready = false;
    assert(capture(&b64, &error) && display_locks == 0 && dqbuf_while_locked == 0);
    free(b64);
    display_ready = true;

    display_lock_ok = false;
    assert(capture(&b64, &error) && display_locks == 0 && dqbuf_while_locked == 0);
    free(b64);
    display_lock_ok = true;

    /* No DVP task to raise (driver renamed it): the capture still works. */
    dvp_task_present = false;
    dvp_boosts = 0;
    assert(capture(&b64, &error) && dvp_boosts == 0);
    free(b64);
    dvp_task_present = true;

    /* Configurable countdown intervals: longer (1000 ms and max 3000 ms) and
     * shorter than SETTLE_US (200 ms and min 100 ms, still settling >= 1.5 s
     * while keeping evenly spaced 3-2-1-shutter intervals). */
    jpeg_len_at_quality_ten = 10000;
    configured_countdown_ms = 1000;
    start = now_us;
    assert(capture(&b64, &error));
    assert(now_us - start >= 3100000);
    assert(cues == 4 && beeps == 3 && shutters == 1);
    assert(beep_times[1] - beep_times[0] >= 1000000 && beep_times[1] - beep_times[0] < 1200000);
    assert(beep_times[2] - beep_times[1] >= 1000000 && beep_times[2] - beep_times[1] < 1200000);
    assert(shutter_time - beep_times[2] >= 1000000 && shutter_time - beep_times[2] < 1200000);
    free(b64);

    configured_countdown_ms = 3000;
    start = now_us;
    assert(capture(&b64, &error));
    assert(now_us - start >= 9100000);
    assert(cues == 4 && beeps == 3 && shutters == 1);
    assert(beep_times[1] - beep_times[0] >= 3000000 && beep_times[1] - beep_times[0] < 3200000);
    assert(beep_times[2] - beep_times[1] >= 3000000 && beep_times[2] - beep_times[1] < 3200000);
    assert(shutter_time - beep_times[2] >= 3000000 && shutter_time - beep_times[2] < 3200000);
    free(b64);

    configured_countdown_ms = 200;
    start = now_us;
    assert(capture(&b64, &error));
    assert(now_us - start >= 1600000);   /* AEC/AWB still settles >= 1.5 s */
    assert(cues == 4 && beeps == 3 && shutters == 1);
    assert(beep_times[1] - beep_times[0] >= 200000 && beep_times[1] - beep_times[0] < 400000);
    assert(beep_times[2] - beep_times[1] >= 200000 && beep_times[2] - beep_times[1] < 400000);
    assert(shutter_time - beep_times[2] >= 200000 && shutter_time - beep_times[2] < 400000);
    free(b64);

    configured_countdown_ms = 100;
    start = now_us;
    assert(capture(&b64, &error));
    assert(now_us - start >= 1600000);   /* AEC/AWB still settles >= 1.5 s */
    assert(cues == 4 && beeps == 3 && shutters == 1);
    assert(beep_times[1] - beep_times[0] >= 100000 && beep_times[1] - beep_times[0] < 300000);
    assert(beep_times[2] - beep_times[1] >= 100000 && beep_times[2] - beep_times[1] < 300000);
    assert(shutter_time - beep_times[2] >= 100000 && shutter_time - beep_times[2] < 300000);
    free(b64);

    /* Out-of-range values from settings are clamped defensively to 100..3000 ms. */
    configured_countdown_ms = 0;
    start = now_us;
    assert(capture(&b64, &error));
    assert(now_us - start >= 1600000);
    assert(beep_times[1] - beep_times[0] >= 100000 && beep_times[1] - beep_times[0] < 300000);
    free(b64);

    configured_countdown_ms = 99999;
    start = now_us;
    assert(capture(&b64, &error));
    assert(beep_times[1] - beep_times[0] >= 3000000 && beep_times[1] - beep_times[0] < 3200000);
    free(b64);

    configured_countdown_ms = MUSE_CAMERA_COUNTDOWN_DEFAULT_MS;

    /* Unaligned MMAP buffer falls back to 16-byte aligned copy and frees it. */
    unaligned_mmap = true;
    jpeg_len_at_quality_ten = 10000;
    assert(capture(&b64, &error));
    assert(aligned_allocs == 1 && aligned_live == 0 && last_quality == 90);
    free(b64);
    unaligned_mmap = false;

    /* Alternate formats & VGA 640x480 support: UYVY, RGB565X (BE), GRAY, and VGA YUYV. */
    fmt_pix = V4L2_PIX_FMT_UYVY;
    assert(capture(&b64, &error));
    assert(last_src_type == JPEG_PIXEL_FORMAT_CbYCrY && last_subsampling == JPEG_SUBSAMPLE_420);
    free(b64);

    fmt_pix = V4L2_PIX_FMT_RGB565X;
    assert(capture(&b64, &error));
    assert(last_src_type == JPEG_PIXEL_FORMAT_RGB565_BE && last_subsampling == JPEG_SUBSAMPLE_420);
    free(b64);

    fmt_w = QVGA_W;
    fmt_h = QVGA_H;
    fmt_pix = V4L2_PIX_FMT_GREY;
    assert(capture(&b64, &error));
    assert(last_src_type == JPEG_PIXEL_FORMAT_GRAY && last_subsampling == JPEG_SUBSAMPLE_GRAY);
    free(b64);

    fmt_w = MAX_W;
    fmt_h = MAX_H;
    fmt_pix = V4L2_PIX_FMT_YUYV;
    assert(capture(&b64, &error));
    assert(last_src_type == JPEG_PIXEL_FORMAT_YCbYCr && last_subsampling == JPEG_SUBSAMPLE_420);
    free(b64);

    fmt_w = QVGA_W;
    fmt_h = QVGA_H;
    fmt_pix = V4L2_PIX_FMT_YUYV;

    /* Over 150 KB even at quality 20: countdown & shutter ran, no "PHOTO TAKEN" cue. */
    jpeg_len_fixed = 200000;
    assert(!capture(&b64, &error) && strcmp(error, "frame over 150 KB even at low quality") == 0);
    assert(last_quality == 20 && cues == 3 && beeps == 3 && shutters == 1);
    jpeg_len_fixed = 0;

    /* REQBUFS OOM propagates ESP_ERR_NO_MEM and tears down cleanly without cues/beeps. */
    reqbufs_errno = ENOMEM;
    assert(!capture(&b64, &error) && strcmp(error, "camera memory allocation failed") == 0);
    assert(cues == 0 && beeps == 0 && shutters == 0);
    reqbufs_errno = 0;

    /* STREAMON OOM (e.g. DVP internal DMA buffer alloc) propagates ESP_ERR_NO_MEM without cues/beeps. */
    streamon_errno = ENOMEM;
    assert(!capture(&b64, &error) && strcmp(error, "camera memory allocation failed") == 0);
    assert(cues == 0 && beeps == 0 && shutters == 0);
    streamon_errno = EPERM;
    assert(!capture(&b64, &error) && strcmp(error, "camera capture failed") == 0);
    assert(cues == 0 && beeps == 0 && shutters == 0);
    streamon_errno = 0;

    /* Sensor sends no frames (initial DQBUF timeout): no countdown, no beep, no shutter. */
    frames = false;
    assert(!capture(&b64, &error) && strcmp(error, "camera sent no frame") == 0);
    assert(cues == 0 && beeps == 0 && shutters == 0);
    frames = true;

    /* Stream drops mid-countdown: resets countdown to 0, never plays shutter or "PHOTO TAKEN". */
    dqbuf_fail_after = 3;
    assert(!capture(&b64, &error) && strcmp(error, "camera sent no frame") == 0);
    assert(cues == 1 && beeps == 1 && shutters == 0 && cores3_camera_countdown() == 0);
    dqbuf_fail_after = 0;

    /* Stream drops after display lock is acquired (final quiet grab): unlocks display cleanly. */
    assert(capture(&b64, &error) && display_locks == 1 && dqbuf_while_locked == 2);
    int fail_during_quiet = dqbuf_calls - 1;
    free(b64);
    dqbuf_fail_after = fail_during_quiet;
    assert(!capture(&b64, &error) && strcmp(error, "camera sent no frame") == 0);
    assert(display_locks == 1 && display_unlocks == 1 && !display_locked && shutters == 0);
    dqbuf_fail_after = 0;

    /* Stuck stream (VIDIOC_STREAMOFF fails twice): unlocks display, no shutter, powers off sensor, keeps buffers, refuses further captures. */
    streamoff_fail = true;
    reset_cues();
    assert(!cores3_camera_capture(&b64, &error) && strcmp(error, "camera stuck: restart the device") == 0);
    assert(!power_on && video_live && streaming && !display_locked && display_locks == display_unlocks);
    assert(shutters == 0 && cues == 3 && cores3_camera_countdown() == 0);
    reset_cues();
    assert(!cores3_camera_capture(&b64, &error) && strcmp(error, "camera stuck: restart the device") == 0);
    assert(cues == 0 && beeps == 0 && shutters == 0);

    printf("ok\n");
    return 0;
}
