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
#define GRAB_HEADROOM_US   3000000  /* extra budget for a stream that sends broken frames */
/* The JPEG has to fit in this: a 380 KB one, about 510 KB as base64, made
 * Muse time out. */
#define JPEG_MAX_BYTES (150 * 1024)
#define JPEG_MIN_BUF   JPEG_MAX_BYTES
#define MAX_WIDTH      640
#define MAX_HEIGHT     480
static const uint8_t QUALITIES[] = { 90, 80, 70, 60, 50, 40, 30, 20 };

/* The DVP driver receives into a two-half internal bounce buffer and a task
 * copies each half (HALF_ROWS scanlines) into the frame buffer. When that task
 * runs late the halves are copied out of step: a 2-half (24 row) block shows up
 * twice, or rows of a later part of the frame land earlier. A single repeated
 * scanline is therefore not the signature; the repeat period is a whole half or
 * the whole bounce buffer, and the damage sits on the half boundaries. Such a
 * frame is dropped and the next one is used. */
#ifndef CONFIG_CAM_CTRL_DVP_DMA_BUFFER_SIZE
#define CONFIG_CAM_CTRL_DVP_DMA_BUFFER_SIZE 32768
#endif
#define DUP_ROWS_MAX       4   /* repeated textured scanlines tolerated per frame */
#define SEAMS_MAX          1   /* half boundaries with a visible jump tolerated */
#define SEAM_MIN_STEP      5   /* a jump counts above 2 x median row step + this */
#define SAMPLE_STRIDE      8   /* bytes between compared samples along a row */
#define MAX_REJECTED       24  /* then keep the frame rather than never shoot */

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

/* Bytes per DVP bounce half, as esp_cam_ctlr_dvp_cam.c sizes it: half the
 * configured buffer, reduced until it divides the frame size. */
static size_t dvp_half_bytes(void)
{
    size_t half = ((size_t)CONFIG_CAM_CTRL_DVP_DMA_BUFFER_SIZE / 2 + 3) & ~(size_t)3;
    while (half > 4 && s_frame_bytes % half != 0) {
        half -= 4;
    }
    return half;
}

static int row_step(const uint8_t *a, const uint8_t *b, size_t row)
{
    unsigned sum = 0, n = 0;
    for (size_t i = 0; i < row; i += SAMPLE_STRIDE, n++) {
        sum += (unsigned)abs((int)a[i] - (int)b[i]);
    }
    return n ? (int)(sum * 16 / n) : 0;   /* x16 fixed point */
}

static int cmp_int(const void *x, const void *y)
{
    return *(const int *)x - *(const int *)y;
}

/* Does this scanline carry texture, i.e. is it not one flat colour? */
static bool row_textured(const uint8_t *cur, size_t row)
{
    for (size_t i = 1; i < row; i++) {
        if (cur[i] != cur[0]) {
            return true;
        }
    }
    return false;
}

/* Scanlines that repeat one a half or a whole bounce buffer above, or that are
 * identical to the one above, are counted in *dups; half boundaries with a
 * jump in content (data from elsewhere) in *seams. */
static void frame_damage(const uint8_t *frame, size_t *dups, size_t *seams)
{
    size_t row = s_frame_bytes / (size_t)s_h;
    size_t half = dvp_half_bytes();
    int hr = (half % row == 0) ? (int)(half / row) : 0;   /* rows per bounce half */
    *dups = *seams = 0;

    /* One PSRAM block for both arrays: this runs once per candidate frame (up
     * to MAX_REJECTED times per shot) and small internal-heap allocations here
     * fragment the DMA-capable memory the DVP driver needs at STREAMON. */
    int *step = heap_caps_malloc(sizeof(int) * 2 * (size_t)s_h, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    int *sorted = step ? step + s_h : NULL;
    for (int y = 1; y < s_h; y++) {
        const uint8_t *cur = frame + (size_t)y * row;
        int lag[3] = { 1, hr, 2 * hr };
        for (int p = 0; p < 3; p++) {
            if (lag[p] < 1 || lag[p] > y) {
                continue;
            }
            if (memcmp(cur, cur - (size_t)lag[p] * row, row) == 0 && row_textured(cur, row)) {
                (*dups)++;
                break;
            }
        }
    }
    if (step && sorted && hr > 0) {
        for (int y = 1; y < s_h; y++) {
            step[y] = row_step(frame + (size_t)y * row, frame + (size_t)(y - 1) * row, row);
            sorted[y - 1] = step[y];
        }
        qsort(sorted, (size_t)(s_h - 1), sizeof(int), cmp_int);
        int limit = 2 * sorted[(s_h - 1) / 2] + SEAM_MIN_STEP * 16;
        for (int y = hr; y < s_h; y += hr) {
            if (step[y] > limit) {
                (*seams)++;
            }
        }
    }
    free(step);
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
 * while draining frames so GC0308 AEC/AWB settle (>= SETTLE_US), then keep the
 * first whole frame once the countdown ends. */
static esp_err_t grab(struct v4l2_buffer *b)
{
    /* Confirm the sensor is streaming before announcing the countdown. This also
     * gives the voice task one frame period (~62 ms) to reopen codecs if waking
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

    int rejected = 0;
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
        if (ioctl(s_fd, VIDIOC_DQBUF, b) != 0 || esp_timer_get_time() - start > grab_limit_us) {
            atomic_store(&s_countdown, 0);
            return ESP_ERR_TIMEOUT;
        }
        if (b->index >= BUFFERS) {
            atomic_store(&s_countdown, 0);
            return ESP_FAIL;
        }
        bool whole = !(b->flags & V4L2_BUF_FLAG_ERROR) && b->bytesused >= s_frame_bytes;
        if (whole && next_step == 0 && esp_timer_get_time() >= until) {
            sync_frame(s_buf[b->index]);
            size_t dups, seams;
            frame_damage(s_buf[b->index], &dups, &seams);
            if ((dups <= DUP_ROWS_MAX && seams <= SEAMS_MAX) || rejected >= MAX_REJECTED) {
                atomic_store(&s_countdown, 0);
                ESP_LOGI(TAG, "kept frame %d (%u bytes, %u repeated rows, %u seams, %d dropped)", frames,
                         (unsigned)b->bytesused, (unsigned)dups, (unsigned)seams, rejected);
                return ESP_OK;
            }
            rejected++;
            ESP_LOGW(TAG, "frame %d has %u repeated rows, %u seams, trying the next", frames,
                     (unsigned)dups, (unsigned)seams);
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
        err = grab(&b);
        if (ioctl(s_fd, VIDIOC_STREAMOFF, &type) != 0 && ioctl(s_fd, VIDIOC_STREAMOFF, &type) != 0) {
            s_stuck = true;
            err = ESP_ERR_INVALID_RESPONSE;
        }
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
