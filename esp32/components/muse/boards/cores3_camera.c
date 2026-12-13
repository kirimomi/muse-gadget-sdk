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
 * The M5Stack CoreS3 built-in GC0308 camera on 8-bit DVP through esp_video,
 * software-encoded to JPEG with esp_new_jpeg (ESP32-S3 has no hardware JPEG
 * encoder and GC0308 outputs raw YUV422/RGB565). Pinout, AW9523B enable
 * (BSP_CAMERA_EN = IO_EXPANDER_PIN_NUM_8) and AXP2101 rails (ALDO3/BLDO1/BLDO2)
 * come from Espressif's m5stack_core_s3 BSP. The sensor is powered and
 * esp_video holds its frame buffers only while a capture runs.
 */
#include "cores3_camera.h"
#include "camera.h"

#include <errno.h>
#include <fcntl.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

#include "bsp/m5stack_core_s3.h"
#include "esp_cache.h"
#include "esp_check.h"
#include "esp_heap_caps.h"
#include "esp_jpeg_enc.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_video_device.h"
#include "esp_video_init.h"
#include "esp_video_ioctl.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "linux/videodev2.h"
#include "mbedtls/base64.h"
#include "muse_audio.h"
#include "muse_settings.h"
#include "muse_state.h"

#define BUFFERS            2
#define WAKE_MS            100      /* AXP2101 rails + AW9523B enable + GC0308 settle (matches bsp_camera.c) */
#define SETTLE_US          1500000  /* minimum auto exposure and white balance settle */
#define COUNTDOWN_STEPS    3        /* 3, 2, 1 before shutter */
#define FRAME_WAIT_S       2        /* a stream that stops sending frames */
#define GRAB_HEADROOM_US   3000000  /* extra budget for frames the driver flags as broken */
#define DISPLAY_LOCK_MS    200      /* bounded LVGL pause while grabbing the final frame */
/* The JPEG has to fit in this: a 380 KB one, about 510 KB as base64, made
 * Muse time out. */
#define JPEG_MAX_BYTES (150 * 1024)
#define JPEG_MIN_BUF   (2 * JPEG_MAX_BYTES)  /* headroom so oversized high-Q encodes step down cleanly */
#define MAX_WIDTH      640
#define MAX_HEIGHT     480
#define GC0308_SCCB_ADDR       0x21
#define GC0308_REG_PAGE_SELECT 0xfe
#define GC0308_REG_HB_LOW      0x01
#define GC0308_REG_HV_HIGH     0x0f
#define GC0308_REG_CISCTL_M1   0x14
/* GC0308 P0:0x14 bits[5:4] select the Bayer CFA sequence; CoreS3's GC0308
 * needs CFA_sequence=01 (0x10) with HFLIP=0/VFLIP=0, otherwise green and R/B
 * swap and frames turn vivid magenta. */
#define GC0308_CFA_NORMAL_VAL  0x10
/* Stretch horizontal blanking (HB = 0x400 = 1024 dummy pixels, keeping VB[11:8]=1)
 * ONLY for the final kept VGA frame so AEC/AWB and the 3-2-1 countdown run at
 * full ~16 fps (~62 ms/frame) and the kept 640x480 frame has ~1.07 ms/half
 * DMA headroom with zero banding. */
#define GC0308_VGA_HV_HIGH_VAL 0x14
#define GC0308_VGA_HB_LOW_VAL  0x00
static const uint8_t QUALITIES[] = { 90, 80, 70, 60, 50, 40, 30, 20 };

/* Why frames used to tear on CoreS3, from esp_cam_ctlr_dvp_cam.c (esp_video):
 * the ESP32-S3 DVP controller receives into a two-half internal SRAM bounce
 * buffer, and "dvp_task" memcpy()s each half into the PSRAM frame buffer with
 * no overrun check. CoreS3 has Quad PSRAM (80 MHz) shared with XIP code/rodata,
 * stacks, Wi-Fi/BLE and LVGL, and a fixed 20 MHz oscillator on the GC0308.
 * Three layers keep the copy inside its half-buffer budget:
 *   1. QVGA (320x240 YUYV 20 fps, sdkconfig) cuts PSRAM bandwidth from ~10 MB/s
 *      to ~3.1 MB/s and lets a 16 KB internal DMA bounce buffer (two 7,680 B
 *      halves, ~2.25 ms/half) avoid 32 KB contiguous internal DMA OOMs.
 *   2. boost_dvp_task() raises "dvp_task" above the Wi-Fi task (23 -> 24) so
 *      GDMA half-buffer events preempt immediately.
 *   3. lock_display() pauses LVGL only for the ~100 ms final frame grab (after
 *      the 3-2-1 countdown) so LCD/UI rendering does not contend on Quad PSRAM. */
#define DVP_TASK_NAME "dvp_task"

static const char *TAG = "cores3.camera";
static i2c_master_bus_handle_t s_bus;
static int s_fd = -1;
static uint8_t *s_buf[BUFFERS];
static int s_w, s_h;
static size_t s_frame_bytes;
static jpeg_pixel_format_t s_src_type;
static jpeg_subsampling_t s_subsampling;
/* esp_video could not be torn down (a stream that would not stop, a deinit
 * that kept failing): its buffers stay and the camera stays off. */
static bool s_stuck;
static atomic_int s_countdown;

/* The DVP task is created at STREAMON at the Wi-Fi task's priority; raise it
 * above everything but nothing else so the half-buffer copy preempts at once.
 * It is deleted with the stream, so this is repeated for every capture. */
static bool boost_dvp_task(void)
{
    TaskHandle_t task = xTaskGetHandle(DVP_TASK_NAME);
    if (!task) {
        return false;
    }
    vTaskPrioritySet(task, configMAX_PRIORITIES - 1);
    return true;
}

/* Pause LVGL while grabbing the kept frame so UI rendering and SPI LCD DMA do
 * not contend with DVP copies on Quad PSRAM. Safe when the display has not
 * started (bsp_display_get_input_dev() == NULL) or if the lock times out. */
static bool lock_display(void)
{
    if (!bsp_display_get_input_dev()) {
        return false;
    }
    return bsp_display_lock(DISPLAY_LOCK_MS);
}

static void unlock_display(bool *locked)
{
    if (*locked) {
        bsp_display_unlock();
        *locked = false;
    }
}

/* esp_cam_sensor's GC0308 320x240 subsample table enables H-mirror (0x14=0x11),
 * unlike its 640x480 table (0x14=0x10). Normalize to the BSP orientation so
 * captures are never unexpectedly mirrored. */
static void apply_orientation(void)
{
    struct v4l2_ext_control ctrls[2] = {
        { .id = V4L2_CID_HFLIP, .value = BSP_CAMERA_HFLIP },
        { .id = V4L2_CID_VFLIP, .value = BSP_CAMERA_VFLIP },
    };
    struct v4l2_ext_controls cs = {
        .ctrl_class = V4L2_CTRL_CLASS_USER,
        .count = 2,
        .controls = ctrls,
    };
    if (ioctl(s_fd, VIDIOC_S_EXT_CTRLS, &cs) != 0) {
        ESP_LOGW(TAG, "camera orientation control failed (hflip=%d, vflip=%d)",
                 BSP_CAMERA_HFLIP, BSP_CAMERA_VFLIP);
    }
}

static void apply_vga_cfa(void)
{
    if (s_w <= 320 || s_h <= 240) {
        return;
    }
    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = GC0308_SCCB_ADDR,
        .scl_speed_hz = 100000,
    };
    i2c_master_dev_handle_t dev = NULL;
    esp_err_t err = i2c_master_bus_add_device(s_bus, &dev_cfg, &dev);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "GC0308 CFA add_device failed: %s", esp_err_to_name(err));
        return;
    }
    const uint8_t page0[2] = { GC0308_REG_PAGE_SELECT, 0x00 };
    const uint8_t cfa[2] = {
        GC0308_REG_CISCTL_M1,
        (uint8_t)(GC0308_CFA_NORMAL_VAL | (BSP_CAMERA_VFLIP ? 0x02 : 0) | (BSP_CAMERA_HFLIP ? 0x01 : 0))
    };
    err = i2c_master_transmit(dev, page0, sizeof(page0), 100);
    if (err == ESP_OK) {
        err = i2c_master_transmit(dev, cfa, sizeof(cfa), 100);
    }
    (void)i2c_master_bus_rm_device(dev);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "GC0308 CFA write failed: %s", esp_err_to_name(err));
    }
}

static void apply_vga_hblank(void)
{
    if (s_w <= 320 || s_h <= 240) {
        return;
    }
    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = GC0308_SCCB_ADDR,
        .scl_speed_hz = 100000,
    };
    i2c_master_dev_handle_t dev = NULL;
    esp_err_t err = i2c_master_bus_add_device(s_bus, &dev_cfg, &dev);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "GC0308 hblank add_device failed: %s", esp_err_to_name(err));
        return;
    }
    const uint8_t page0[2] = { GC0308_REG_PAGE_SELECT, 0x00 };
    const uint8_t hv_hi[2] = { GC0308_REG_HV_HIGH, GC0308_VGA_HV_HIGH_VAL };
    const uint8_t hb_lo[2] = { GC0308_REG_HB_LOW, GC0308_VGA_HB_LOW_VAL };
    err = i2c_master_transmit(dev, page0, sizeof(page0), 100);
    if (err == ESP_OK) {
        err = i2c_master_transmit(dev, hv_hi, sizeof(hv_hi), 100);
    }
    if (err == ESP_OK) {
        err = i2c_master_transmit(dev, hb_lo, sizeof(hb_lo), 100);
    }
    (void)i2c_master_bus_rm_device(dev);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "GC0308 hblank write failed: %s", esp_err_to_name(err));
    } else {
        ESP_LOGI(TAG, "GC0308 VGA hblank set (0x0f=0x%02x, 0x01=0x%02x)",
                 GC0308_VGA_HV_HIGH_VAL, GC0308_VGA_HB_LOW_VAL);
    }
}

/* The frame is written by the CPU (bounce buffer copy), so push dirty lines to
 * PSRAM first and only then drop the lines: invalidating alone throws away the
 * newest, still dirty, rows and leaves older frame data in their place. */
static void sync_frame(uint8_t *frame)
{
    (void)esp_cache_msync(frame, s_frame_bytes,
                          ESP_CACHE_MSYNC_FLAG_DIR_C2M | ESP_CACHE_MSYNC_FLAG_UNALIGNED);
    (void)esp_cache_msync(frame, s_frame_bytes,
                          ESP_CACHE_MSYNC_FLAG_DIR_M2C | ESP_CACHE_MSYNC_FLAG_INVALIDATE |
                          ESP_CACHE_MSYNC_FLAG_UNALIGNED);
}

int cores3_camera_countdown(void)
{
    return atomic_load(&s_countdown);
}

static const char *countdown_hint(int step)
{
    switch (step) {
    case 3: return "TAKING A PHOTO 3";
    case 2: return "TAKING A PHOTO 2";
    case 1: return "TAKING A PHOTO 1";
    default: return "TAKING A PHOTO";
    }
}

static int countdown_step_ms(void)
{
    int ms = muse_settings_camera_countdown_ms();
    if (ms < MUSE_CAMERA_COUNTDOWN_MIN_MS) {
        return MUSE_CAMERA_COUNTDOWN_MIN_MS;
    }
    if (ms > MUSE_CAMERA_COUNTDOWN_MAX_MS) {
        return MUSE_CAMERA_COUNTDOWN_MAX_MS;
    }
    return ms;
}

static void announce_countdown(int step)
{
    atomic_store(&s_countdown, step);
    muse_state_set_hint(countdown_hint(step));
    muse_audio_camera_beep();
}

static bool map_pixel_format(uint32_t v4l2_fmt, jpeg_pixel_format_t *src_type,
                             jpeg_subsampling_t *subsampling, size_t *bpp)
{
    switch (v4l2_fmt) {
    case V4L2_PIX_FMT_YUYV:
        *src_type = JPEG_PIXEL_FORMAT_YCbYCr;
        *subsampling = JPEG_SUBSAMPLE_420;
        *bpp = 2;
        return true;
    case V4L2_PIX_FMT_UYVY:
        *src_type = JPEG_PIXEL_FORMAT_CbYCrY;
        *subsampling = JPEG_SUBSAMPLE_420;
        *bpp = 2;
        return true;
    case V4L2_PIX_FMT_RGB565X:
        *src_type = JPEG_PIXEL_FORMAT_RGB565_BE;
        *subsampling = JPEG_SUBSAMPLE_420;
        *bpp = 2;
        return true;
    case V4L2_PIX_FMT_RGB565:
        *src_type = JPEG_PIXEL_FORMAT_RGB565_LE;
        *subsampling = JPEG_SUBSAMPLE_420;
        *bpp = 2;
        return true;
    case V4L2_PIX_FMT_GREY:
        *src_type = JPEG_PIXEL_FORMAT_GRAY;
        *subsampling = JPEG_SUBSAMPLE_GRAY;
        *bpp = 1;
        return true;
    default:
        return false;
    }
}

/* Only esp_video_deinit frees the frame buffers. */
static void close_camera(void)
{
    if (s_fd >= 0) {
        close(s_fd);
        s_fd = -1;
    }
    for (int i = 0; i < BUFFERS; i++) {
        s_buf[i] = NULL;   /* unmapped with the device; never reuse across captures */
    }
    /* Removing the SCCB device can fail while another I2C transaction (PMU,
     * touch, expander) holds the shared internal bus. */
    esp_err_t err = esp_video_deinit();
    for (int i = 0; err == ESP_ERR_INVALID_STATE && i < 20; i++) {
        vTaskDelay(pdMS_TO_TICKS(5));
        err = esp_video_deinit();
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_video deinit: %s", esp_err_to_name(err));
        s_stuck = true;
    }
    (void)bsp_feature_enable(BSP_FEATURE_CAMERA, false);
}

static esp_err_t open_camera(void)
{
    ESP_RETURN_ON_FALSE(s_bus, ESP_ERR_NOT_FOUND, TAG, "no I2C bus");
    ESP_RETURN_ON_ERROR(bsp_feature_enable(BSP_FEATURE_CAMERA, true), TAG, "camera power on");
    vTaskDelay(pdMS_TO_TICKS(WAKE_MS));

    const esp_video_init_dvp_config_t dvp = {
        .sccb_config = { .init_sccb = false, .i2c_handle = s_bus, .freq = 100000 },
        .reset_pin = BSP_CAMERA_RST,
        .pwdn_pin = GPIO_NUM_NC,
        .dvp_pin = {
            .data_width = CAM_CTLR_DATA_WIDTH_8,
            .data_io = {
                BSP_CAMERA_D0, BSP_CAMERA_D1, BSP_CAMERA_D2, BSP_CAMERA_D3,
                BSP_CAMERA_D4, BSP_CAMERA_D5, BSP_CAMERA_D6, BSP_CAMERA_D7,
            },
            .vsync_io = BSP_CAMERA_VSYNC,
            .de_io = BSP_CAMERA_HSYNC,
            .pclk_io = BSP_CAMERA_PCLK,
            .xclk_io = BSP_CAMERA_GPIO_XCLK,   /* CoreS3 has a 20 MHz oscillator on the module */
        },
        .xclk_freq = BSP_CAMERA_XCLK_CLOCK_MHZ * 1000000,
    };
    const esp_video_init_config_t cfg = { .dvp = &dvp };
    esp_err_t ret = esp_video_init(&cfg);
    if (ret != ESP_OK) {
        ESP_LOGE(TAG, "esp_video init: %s", esp_err_to_name(ret));
        (void)bsp_feature_enable(BSP_FEATURE_CAMERA, false);
        return ret;
    }

    ret = ESP_FAIL;
    /* Without a sensor (e.g. CoreS3 Lite or loose flex), esp_video_init
     * succeeds but registers no DVP video device. */
    s_fd = open(ESP_VIDEO_DVP_DEVICE_NAME, O_RDONLY);
    ESP_GOTO_ON_FALSE(s_fd >= 0, ESP_ERR_NOT_FOUND, fail, TAG, "no camera sensor");

    struct timeval wait = { .tv_sec = FRAME_WAIT_S };
    struct v4l2_format fmt = { .type = V4L2_BUF_TYPE_VIDEO_CAPTURE };
    ESP_GOTO_ON_FALSE(ioctl(s_fd, VIDIOC_S_DQBUF_TIMEOUT, &wait) == 0, ESP_FAIL, fail, TAG, "DQBUF timeout");
    ESP_GOTO_ON_FALSE(ioctl(s_fd, VIDIOC_G_FMT, &fmt) == 0, ESP_FAIL, fail, TAG, "G_FMT");

    size_t bpp = 0;
    ESP_GOTO_ON_FALSE(map_pixel_format(fmt.fmt.pix.pixelformat, &s_src_type, &s_subsampling, &bpp),
                      ESP_ERR_NOT_SUPPORTED, fail, TAG, "unsupported pixel format 0x%08x",
                      (unsigned)fmt.fmt.pix.pixelformat);
    ESP_GOTO_ON_FALSE(fmt.fmt.pix.width > 0 && fmt.fmt.pix.width <= MAX_WIDTH
                      && fmt.fmt.pix.height > 0 && fmt.fmt.pix.height <= MAX_HEIGHT
                      && (s_src_type == JPEG_PIXEL_FORMAT_GRAY || (fmt.fmt.pix.width % 2) == 0),
                      ESP_ERR_NOT_SUPPORTED, fail, TAG, "unsupported frame size %ux%u",
                      (unsigned)fmt.fmt.pix.width, (unsigned)fmt.fmt.pix.height);

    s_w = (int)fmt.fmt.pix.width;
    s_h = (int)fmt.fmt.pix.height;
    s_frame_bytes = (size_t)s_w * (size_t)s_h * bpp;
    apply_orientation();
    apply_vga_cfa();

    struct v4l2_requestbuffers req = {
        .count = BUFFERS, .type = V4L2_BUF_TYPE_VIDEO_CAPTURE, .memory = V4L2_MEMORY_MMAP,
    };
    errno = 0;
    if (ioctl(s_fd, VIDIOC_REQBUFS, &req) != 0) {
        int e = errno;
        ret = e == ENOMEM ? ESP_ERR_NO_MEM : ESP_FAIL;
        ESP_LOGE(TAG, "REQBUFS failed (errno %d)", e);
        goto fail;
    }
    for (int i = 0; i < BUFFERS; i++) {
        struct v4l2_buffer b = { .type = V4L2_BUF_TYPE_VIDEO_CAPTURE, .memory = V4L2_MEMORY_MMAP, .index = i };
        ESP_GOTO_ON_FALSE(ioctl(s_fd, VIDIOC_QUERYBUF, &b) == 0 && b.length >= s_frame_bytes,
                          ESP_FAIL, fail, TAG, "QUERYBUF");
        /* esp_video's MAP_FAILED is NULL */
        s_buf[i] = mmap(NULL, b.length, PROT_READ | PROT_WRITE, MAP_SHARED, s_fd, b.m.offset);
        ESP_GOTO_ON_FALSE(s_buf[i], ESP_ERR_NO_MEM, fail, TAG, "mmap");
    }
    ESP_LOGI(TAG, "%dx%d (fmt 0x%08x)", s_w, s_h, (unsigned)fmt.fmt.pix.pixelformat);
    return ESP_OK;

fail:
    close_camera();
    return ret;
}

/* Verify the stream produces frames, count down 3-2-1 with screen hint and beep
 * while draining frames so GC0308 AEC/AWB settle (>= SETTLE_US), then quiet
 * LVGL and keep the next fresh complete frame once the countdown ends. */
static esp_err_t grab(struct v4l2_buffer *b, bool *display_locked)
{
    /* Confirm the sensor is streaming before announcing the countdown. This also
     * gives the voice task one frame period (~50 ms) to reopen codecs if waking
     * from battery sleep. */
    if (ioctl(s_fd, VIDIOC_DQBUF, b) != 0) {
        return ESP_ERR_TIMEOUT;
    }
    if (b->index >= BUFFERS || ioctl(s_fd, VIDIOC_QBUF, b) != 0) {
        return ESP_FAIL;
    }

    int64_t step_us = (int64_t)countdown_step_ms() * 1000;
    int64_t total_us = COUNTDOWN_STEPS * step_us;
    int64_t min_wait_us = total_us > SETTLE_US ? total_us : SETTLE_US;
    int64_t grab_limit_us = min_wait_us + GRAB_HEADROOM_US;

    int64_t start = esp_timer_get_time();
    int64_t until = start + min_wait_us;
    /* When total countdown is shorter than AEC/AWB settle, finish settling
     * before starting 3-2-1 so the shutter follows step 1 by one step_us. */
    int64_t next_tick = until - total_us;
    int next_step = COUNTDOWN_STEPS;

    /* Frames the driver reports as incomplete (V4L2_BUF_FLAG_ERROR, short) are
     * never delivered as good. Once the countdown finishes, lock the display
     * and discard the one in-flight frame that started while LVGL was still
     * drawing, then keep the next complete frame captured on a quiet bus. */
    int flagged = 0;
    bool quiet_started = false;
    int quiet_discarded = 0;
    for (int frames = 1;; frames++) {
        int64_t now = esp_timer_get_time();
        if (next_step > 0 && now >= next_tick) {
            announce_countdown(next_step);
            next_step--;
            next_tick = now + step_us;
            if (next_step == 0 && next_tick > until) {
                until = next_tick;
            }
        }
        if (!quiet_started && next_step == 0 && esp_timer_get_time() >= until) {
            quiet_started = true;
            apply_vga_hblank();
            *display_locked = lock_display();
        }
        if (ioctl(s_fd, VIDIOC_DQBUF, b) != 0 || esp_timer_get_time() - start > grab_limit_us) {
            atomic_store(&s_countdown, 0);
            return ESP_ERR_TIMEOUT;
        }
        if (b->index >= BUFFERS) {
            atomic_store(&s_countdown, 0);
            return ESP_FAIL;
        }
        bool whole = !(b->flags & V4L2_BUF_FLAG_ERROR) && b->bytesused >= s_frame_bytes;
        if (quiet_started && *display_locked && quiet_discarded == 0) {
            quiet_discarded++;
            if (!whole) {
                flagged++;
            }
        } else if (!whole) {
            flagged++;
        } else if (quiet_started) {
            sync_frame(s_buf[b->index]);
            atomic_store(&s_countdown, 0);
            ESP_LOGI(TAG, "kept frame %d (%u bytes, %d flagged by the driver)", frames,
                     (unsigned)b->bytesused, flagged);
            return ESP_OK;
        }
        if (ioctl(s_fd, VIDIOC_QBUF, b) != 0) {
            atomic_store(&s_countdown, 0);
            return ESP_FAIL;
        }
    }
}

/* Software JPEG encode with esp_new_jpeg at the first quality that fits JPEG_MAX_BYTES. */
static esp_err_t encode(const uint8_t *raw, size_t raw_len, uint8_t **jpeg, size_t *len)
{
    const uint8_t *src = raw;
    uint8_t *aligned = NULL;
    if (((uintptr_t)raw & 15u) != 0) {
        aligned = jpeg_calloc_align(raw_len, 16);
        if (!aligned) {
            return ESP_ERR_NO_MEM;
        }
        memcpy(aligned, raw, raw_len);
        src = aligned;
    }

    size_t cap = (size_t)s_w * (size_t)s_h;
    if (cap < JPEG_MIN_BUF) {
        cap = JPEG_MIN_BUF;
    }
    *jpeg = heap_caps_malloc(cap, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!*jpeg) {
        jpeg_free_align(aligned);
        return ESP_ERR_NO_MEM;
    }

    jpeg_enc_config_t cfg = DEFAULT_JPEG_ENC_CONFIG();
    cfg.width = s_w;
    cfg.height = s_h;
    cfg.src_type = s_src_type;
    cfg.subsampling = s_subsampling;
    cfg.quality = QUALITIES[0];
    cfg.rotate = JPEG_ROTATE_0D;
    cfg.task_enable = false;

    jpeg_enc_handle_t enc = NULL;
    jpeg_error_t je = jpeg_enc_open(&cfg, &enc);
    if (je != JPEG_ERR_OK || !enc) {
        jpeg_free_align(aligned);
        return je == JPEG_ERR_NO_MEM ? ESP_ERR_NO_MEM : ESP_FAIL;
    }

    esp_err_t err = ESP_ERR_INVALID_SIZE;
    for (size_t i = 0; i < sizeof(QUALITIES) / sizeof(QUALITIES[0]); i++) {
        if (i > 0) {
            je = jpeg_enc_set_quality(enc, QUALITIES[i]);
            if (je != JPEG_ERR_OK) {
                err = ESP_FAIL;
                break;
            }
        }
        int out_size = 0;
        je = jpeg_enc_process(enc, src, (int)raw_len, *jpeg, (int)cap, &out_size);
        if (je != JPEG_ERR_OK || out_size <= 0) {
            err = je == JPEG_ERR_NO_MEM ? ESP_ERR_NO_MEM : ESP_FAIL;
            break;
        }
        ESP_LOGI(TAG, "JPEG quality %u: %d bytes", (unsigned)QUALITIES[i], out_size);
        if ((size_t)out_size <= JPEG_MAX_BYTES) {
            *len = (size_t)out_size;
            err = ESP_OK;
            break;
        }
    }

    jpeg_enc_close(enc);
    jpeg_free_align(aligned);
    if (err == ESP_OK) {
        /* The output buffer is sized for the worst case (>= 300 KB) but the
         * JPEG is held until after base64 encoding: give the slack back so
         * the next allocations are not fragmented by it. */
        uint8_t *small = realloc(*jpeg, *len);
        if (small) {
            *jpeg = small;
        }
    }
    return err;
}

static esp_err_t capture(camera_frame_t *out)
{
    if (s_stuck) {
        return ESP_ERR_INVALID_RESPONSE;
    }
    ESP_RETURN_ON_ERROR(open_camera(), TAG, "open");

    int type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    esp_err_t err = ESP_OK;
    for (int i = 0; i < BUFFERS && err == ESP_OK; i++) {
        struct v4l2_buffer b = { .type = type, .memory = V4L2_MEMORY_MMAP, .index = i };
        err = ioctl(s_fd, VIDIOC_QBUF, &b) == 0 ? ESP_OK : ESP_FAIL;
    }
    bool streaming = false;
    if (err == ESP_OK) {
        errno = 0;
        if (ioctl(s_fd, VIDIOC_STREAMON, &type) == 0) {
            streaming = true;
            /* The DVP task exists now: it must outrank the Wi-Fi task. */
            if (!boost_dvp_task()) {
                ESP_LOGW(TAG, "no %s to raise: frames may tear", DVP_TASK_NAME);
            }
        } else {
            int e = errno;
            err = e == ENOMEM ? ESP_ERR_NO_MEM : ESP_FAIL;
            ESP_LOGW(TAG, "STREAMON failed (errno %d; dma free=%u largest=%u, int free=%u largest=%u)",
                     e,
                     (unsigned)heap_caps_get_free_size(MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL),
                     (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL),
                     (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                     (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
        }
    }
    uint8_t *jpeg = NULL;
    size_t len = 0;
    if (streaming) {
        /* Muse can ask for a photo at any time: wake the screen before the
         * countdown so the subject can see it and audio wakes if resting. */
        muse_state_set_asleep(false);
        struct v4l2_buffer b = { .type = type, .memory = V4L2_MEMORY_MMAP };
        bool display_locked = false;
        err = grab(&b, &display_locked);
        if (ioctl(s_fd, VIDIOC_STREAMOFF, &type) != 0 && ioctl(s_fd, VIDIOC_STREAMOFF, &type) != 0) {
            s_stuck = true;
            err = ESP_ERR_INVALID_RESPONSE;
        }
        unlock_display(&display_locked);
        /* Play the shutter click at capture time, then encode from the mmap'd
         * buffer before teardown. */
        if (err == ESP_OK) {
            muse_audio_camera_shutter();
            err = encode(s_buf[b.index], s_frame_bytes, &jpeg, &len);
        }
        if (err == ESP_OK) {
            muse_state_set_hint("PHOTO TAKEN");
        }
    }

    if (s_stuck) {
        (void)bsp_feature_enable(BSP_FEATURE_CAMERA, false);
    } else {
        close_camera();
    }

    if (err != ESP_OK) {
        ESP_LOGW(TAG, "capture failed: %s", esp_err_to_name(err));
        free(jpeg);
        jpeg = NULL;
        return err;
    }
    *out = (camera_frame_t){ .jpeg = jpeg, .len = len, .width = s_w, .height = s_h, .priv = jpeg };
    return ESP_OK;
}

static void release(camera_frame_t *frame)
{
    free(frame->priv);
}

static const camera_driver_t s_driver = {
    .name = "GC0308 (M5Stack CoreS3 DVP)",
    .max_width = MAX_WIDTH,
    .max_height = MAX_HEIGHT,
    .capture = capture,
    .release = release,
};

void cores3_camera_register(i2c_master_bus_handle_t bus)
{
    s_bus = bus;
    s_stuck = false;
    atomic_store(&s_countdown, 0);
    camera_register(&s_driver);
}

bool cores3_camera_capture(char **jpeg_base64, const char **error)
{
    if (!jpeg_base64 || !error) {
        return false;
    }
    *jpeg_base64 = NULL;
    camera_frame_t frame;
    esp_err_t err = camera_capture(&frame);
    if (err != ESP_OK) {
        *error = err == ESP_ERR_NO_MEM ? "camera memory allocation failed"
               : err == ESP_ERR_INVALID_STATE ? "camera busy"
               : err == ESP_ERR_NOT_FOUND ? "no camera"
               : err == ESP_ERR_NOT_SUPPORTED ? "unsupported camera format"
               : err == ESP_ERR_TIMEOUT ? "camera sent no frame"
               : err == ESP_ERR_INVALID_SIZE ? "frame over 150 KB even at low quality"
               : err == ESP_ERR_INVALID_RESPONSE ? "camera stuck: restart the device"
                                                 : "camera capture failed";
        return false;
    }
    size_t cap = (frame.len + 2) / 3 * 4 + 1, len = 0;
    *jpeg_base64 = heap_caps_malloc(cap, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (*jpeg_base64 && mbedtls_base64_encode((unsigned char *)*jpeg_base64, cap, &len,
                                              frame.jpeg, frame.len) != 0) {
        free(*jpeg_base64);
        *jpeg_base64 = NULL;
    }
    camera_release(&frame);
    *error = *jpeg_base64 ? NULL : "camera memory allocation failed";
    return *jpeg_base64 != NULL;
}
