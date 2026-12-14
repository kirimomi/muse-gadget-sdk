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

/* The bits of ESP-IDF, m5stack_core_s3 BSP, esp_video, V4L2 and esp_new_jpeg
 * that boards/cores3_camera.c uses, for test_cores3_camera.py. */
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/time.h>

typedef int esp_err_t;
#define ESP_OK                   0
#define ESP_FAIL                 -1
#define ESP_ERR_NO_MEM           0x101
#define ESP_ERR_INVALID_ARG      0x102
#define ESP_ERR_INVALID_STATE    0x103
#define ESP_ERR_INVALID_SIZE     0x104
#define ESP_ERR_NOT_FOUND        0x105
#define ESP_ERR_NOT_SUPPORTED    0x106
#define ESP_ERR_TIMEOUT          0x107
#define ESP_ERR_INVALID_RESPONSE 0x108
const char *esp_err_to_name(esp_err_t err);

#define ESP_LOGE(tag, ...) do { (void)(tag); if (0) printf(__VA_ARGS__); } while (0)
#define ESP_LOGW(tag, ...) do { (void)(tag); if (0) printf(__VA_ARGS__); } while (0)
#define ESP_LOGI(tag, ...) do { (void)(tag); if (0) printf(__VA_ARGS__); } while (0)

#define ESP_RETURN_ON_ERROR(x, tag, ...) do { esp_err_t err_rc_ = (x); \
        if (err_rc_ != ESP_OK) return err_rc_; } while (0)
#define ESP_RETURN_ON_FALSE(a, err, tag, ...) do { if (!(a)) return (err); } while (0)
#define ESP_GOTO_ON_ERROR(x, goto_tag, tag, ...) do { esp_err_t err_rc_ = (x); \
        if (err_rc_ != ESP_OK) { ret = err_rc_; goto goto_tag; } } while (0)
#define ESP_GOTO_ON_FALSE(a, err, goto_tag, tag, ...) do { if (!(a)) { ret = (err); goto goto_tag; } } while (0)

#define MALLOC_CAP_SPIRAM   1
#define MALLOC_CAP_8BIT     2
#define MALLOC_CAP_INTERNAL 4
#define MALLOC_CAP_DMA      8
#define heap_caps_malloc(size, caps) malloc(size)
#define heap_caps_realloc(ptr, size, caps) realloc(ptr, size)
size_t heap_caps_get_free_size(uint32_t caps);
size_t heap_caps_get_largest_free_block(uint32_t caps);

int64_t esp_timer_get_time(void);
#define pdMS_TO_TICKS(ms) ((uint32_t)(ms))
void vTaskDelay(uint32_t ticks);

typedef void *TaskHandle_t;
typedef unsigned UBaseType_t;
#define configMAX_PRIORITIES 25
TaskHandle_t xTaskGetHandle(const char *name);
void vTaskPrioritySet(TaskHandle_t task, UBaseType_t priority);

typedef int gpio_num_t;
#define GPIO_NUM_NC (-1)
#define GPIO_NUM_15 15
#define GPIO_NUM_16 16
#define GPIO_NUM_38 38
#define GPIO_NUM_39 39
#define GPIO_NUM_40 40
#define GPIO_NUM_41 41
#define GPIO_NUM_42 42
#define GPIO_NUM_45 45
#define GPIO_NUM_46 46
#define GPIO_NUM_47 47
#define GPIO_NUM_48 48

typedef struct fake_i2c_bus *i2c_master_bus_handle_t;
typedef struct fake_i2c_dev *i2c_master_dev_handle_t;
typedef enum { I2C_ADDR_BIT_LEN_7 = 0 } i2c_addr_bit_len_t;
typedef struct {
    i2c_addr_bit_len_t dev_addr_length;
    uint16_t device_address;
    uint32_t scl_speed_hz;
} i2c_device_config_t;
esp_err_t i2c_master_bus_add_device(i2c_master_bus_handle_t bus, const i2c_device_config_t *cfg,
                                    i2c_master_dev_handle_t *out_dev);
esp_err_t i2c_master_transmit(i2c_master_dev_handle_t dev, const uint8_t *buf, size_t len, int timeout_ms);
esp_err_t i2c_master_bus_rm_device(i2c_master_dev_handle_t dev);

/* m5stack_core_s3 BSP camera definitions (matches espressif/m5stack_core_s3 4.1.0) */
#define BSP_CAMERA_GPIO_XCLK      (GPIO_NUM_NC)
#define BSP_CAMERA_RST            (GPIO_NUM_NC)
#define BSP_CAMERA_PCLK           (GPIO_NUM_45)
#define BSP_CAMERA_VSYNC          (GPIO_NUM_46)
#define BSP_CAMERA_HSYNC          (GPIO_NUM_38)
#define BSP_CAMERA_D0             (GPIO_NUM_39)
#define BSP_CAMERA_D1             (GPIO_NUM_40)
#define BSP_CAMERA_D2             (GPIO_NUM_41)
#define BSP_CAMERA_D3             (GPIO_NUM_42)
#define BSP_CAMERA_D4             (GPIO_NUM_15)
#define BSP_CAMERA_D5             (GPIO_NUM_16)
#define BSP_CAMERA_D6             (GPIO_NUM_48)
#define BSP_CAMERA_D7             (GPIO_NUM_47)
#define BSP_CAMERA_VFLIP          (0)
#define BSP_CAMERA_HFLIP          (0)
#define BSP_CAMERA_XCLK_CLOCK_MHZ (20)

typedef struct lv_indev lv_indev_t;
lv_indev_t *bsp_display_get_input_dev(void);
bool bsp_display_lock(uint32_t timeout_ms);
void bsp_display_unlock(void);

typedef enum {
    BSP_FEATURE_SD,
    BSP_FEATURE_LCD,
    BSP_FEATURE_TOUCH,
    BSP_FEATURE_SPEAKER,
    BSP_FEATURE_MIC,
    BSP_FEATURE_CAMERA,
    BSP_FEATURE_USB
} bsp_feature_t;
esp_err_t bsp_feature_enable(bsp_feature_t feature, bool enable);

/* esp_video 2.0.x */
#define ESP_VIDEO_DVP_DEVICE_NAME "/dev/video2"
#define CAM_CTLR_DATA_WIDTH_8     8
typedef struct {
    int data_width;
    gpio_num_t data_io[8];
    gpio_num_t vsync_io, de_io, pclk_io, xclk_io;
} esp_cam_ctlr_dvp_pin_config_t;
typedef struct {
    struct { bool init_sccb; i2c_master_bus_handle_t i2c_handle; uint32_t freq; } sccb_config;
    gpio_num_t reset_pin, pwdn_pin;
    esp_cam_ctlr_dvp_pin_config_t dvp_pin;
    uint32_t xclk_freq;
} esp_video_init_dvp_config_t;
typedef struct { const esp_video_init_dvp_config_t *dvp; } esp_video_init_config_t;
esp_err_t esp_video_init(const esp_video_init_config_t *config);
esp_err_t esp_video_deinit(void);

/* V4L2 */
enum {
    VIDIOC_G_FMT = 1, VIDIOC_S_FMT, VIDIOC_REQBUFS, VIDIOC_QUERYBUF, VIDIOC_QBUF,
    VIDIOC_DQBUF, VIDIOC_STREAMON, VIDIOC_STREAMOFF, VIDIOC_S_DQBUF_TIMEOUT,
    VIDIOC_S_EXT_CTRLS,
};
#define V4L2_CTRL_CLASS_USER        0x00980000
#define V4L2_CID_HFLIP              (V4L2_CTRL_CLASS_USER | 0x914)
#define V4L2_CID_VFLIP              (V4L2_CTRL_CLASS_USER | 0x915)
struct v4l2_ext_control { uint32_t id; int32_t value; };
struct v4l2_ext_controls { uint32_t ctrl_class, count; struct v4l2_ext_control *controls; };
#define V4L2_BUF_TYPE_VIDEO_CAPTURE 1
#define V4L2_MEMORY_MMAP            1
#define V4L2_PIX_FMT_YUYV           0x56595559
#define V4L2_PIX_FMT_UYVY           0x59565955
#define V4L2_PIX_FMT_RGB565         0x50424752
#define V4L2_PIX_FMT_RGB565X        0x52424752
#define V4L2_PIX_FMT_GREY           0x59455247
#define V4L2_BUF_FLAG_ERROR         0x40
struct v4l2_pix_format { uint32_t width, height, pixelformat; };
struct v4l2_format { uint32_t type; union { struct v4l2_pix_format pix; } fmt; };
struct v4l2_requestbuffers { uint32_t count, type, memory; };
struct v4l2_buffer {
    uint32_t index, type, bytesused, flags, memory;
    union { uint32_t offset; } m;
    uint32_t length;
};

/* POSIX calls on the video device */
#define O_RDONLY   0
#define PROT_READ  1
#define PROT_WRITE 2
#define MAP_SHARED 1
int fake_open(const char *path, int flags);
int fake_close(int fd);
int fake_ioctl(int fd, unsigned long request, void *arg);
void *fake_mmap(void *addr, size_t len, int prot, int flags, int fd, long offset);
#define open fake_open
#define close fake_close
#define ioctl fake_ioctl
#define mmap fake_mmap

/* esp_new_jpeg */
typedef enum {
    JPEG_PIXEL_FORMAT_GRAY       = 1,
    JPEG_PIXEL_FORMAT_YCbYCr     = 2,
    JPEG_PIXEL_FORMAT_RGB565_BE  = 3,
    JPEG_PIXEL_FORMAT_RGB565_LE  = 4,
    JPEG_PIXEL_FORMAT_CbYCrY     = 5,
} jpeg_pixel_format_t;

typedef enum {
    JPEG_ERR_OK            = 0,
    JPEG_ERR_FAIL          = -1,
    JPEG_ERR_NO_MEM        = -2,
    JPEG_ERR_INVALID_PARAM = -4,
} jpeg_error_t;

typedef enum {
    JPEG_SUBSAMPLE_GRAY = 0,
    JPEG_SUBSAMPLE_444  = 1,
    JPEG_SUBSAMPLE_422  = 2,
    JPEG_SUBSAMPLE_420  = 3,
} jpeg_subsampling_t;

typedef enum {
    JPEG_ROTATE_0D = 0,
} jpeg_rotate_t;

typedef void *jpeg_enc_handle_t;
typedef struct jpeg_info {
    int width;
    int height;
    jpeg_pixel_format_t src_type;
    jpeg_subsampling_t subsampling;
    uint8_t quality;
    jpeg_rotate_t rotate;
    bool task_enable;
    uint8_t hfm_task_priority;
    uint8_t hfm_task_core;
} jpeg_enc_config_t;

#define DEFAULT_JPEG_ENC_CONFIG() {                 \
    .width             = 320,                       \
    .height            = 240,                       \
    .src_type          = JPEG_PIXEL_FORMAT_YCbYCr,  \
    .subsampling       = JPEG_SUBSAMPLE_420,        \
    .quality           = 40,                        \
    .rotate            = JPEG_ROTATE_0D,            \
    .task_enable       = false,                     \
    .hfm_task_priority = 13,                        \
    .hfm_task_core     = 1,                         \
}

jpeg_error_t jpeg_enc_open(jpeg_enc_config_t *info, jpeg_enc_handle_t *jpeg_enc);
jpeg_error_t jpeg_enc_process(const jpeg_enc_handle_t jpeg_enc, const uint8_t *in_buf, int inbuf_size,
                              uint8_t *out_buf, int outbuf_size, int *out_size);
jpeg_error_t jpeg_enc_set_quality(const jpeg_enc_handle_t jpeg_enc, uint8_t q);
jpeg_error_t jpeg_enc_close(jpeg_enc_handle_t jpeg_enc);
void *jpeg_calloc_align(size_t size, int aligned);
void jpeg_free_align(void *data);

int mbedtls_base64_encode(unsigned char *dst, size_t dlen, size_t *olen,
                          const unsigned char *src, size_t slen);

void muse_state_set_asleep(bool asleep);
void muse_state_set_hint(const char *text);
void muse_audio_camera_beep(void);
void muse_audio_camera_shutter(void);

#define MUSE_CAMERA_COUNTDOWN_MIN_MS     100
#define MUSE_CAMERA_COUNTDOWN_MAX_MS     3000
#define MUSE_CAMERA_COUNTDOWN_DEFAULT_MS 500
int muse_settings_camera_countdown_ms(void);

#define ESP_CACHE_MSYNC_FLAG_INVALIDATE 1
#define ESP_CACHE_MSYNC_FLAG_UNALIGNED 2
#define ESP_CACHE_MSYNC_FLAG_DIR_M2C 8
#define ESP_CACHE_MSYNC_FLAG_DIR_C2M 4
static inline int esp_cache_msync(void *a, size_t n, int f) { (void)a; (void)n; (void)f; return 0; }
