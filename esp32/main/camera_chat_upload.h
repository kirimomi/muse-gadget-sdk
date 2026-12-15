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

#pragma once

#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Maximum base64 JPEG length accepted for chat image upload (matches MUSE_CHAT_PHOTO_MAX). */
#define CAMERA_CHAT_PHOTO_MAX (256u * 1024u)

/* Buffer size for the JSON prefix before the base64 JPEG payload. */
#define CAMERA_CHAT_HEAD_MAX 256u

/* Trailing JSON closing the image item, items array, and root object. */
#define CAMERA_CHAT_TAIL "\"}]}"

/* Returns true if `data` (`len` bytes) is valid base64 for a JPEG (starts with "/9j/"). */
bool camera_chat_is_jpeg_base64(const char *data, size_t len);

/* Builds the JSON prefix for a standalone image POST /chat/stream body for `node_id`.
 * Returns the prefix length (not including NUL), or 0 if it does not fit `cap`. */
size_t camera_chat_image_head(char *out, size_t cap, const char *node_id);

/* Streams a base64-encoded JPEG to Muse chat via POST /chat/stream over Home Link's
 * daemon request channel (noise_ctrl_req_*). Blocks until the VM responds or timeout.
 * Returns true on HTTP 2xx; on false, writes a short reason into `err` (if non-NULL). */
bool camera_chat_upload_jpeg(const char *node_id, const char *jpeg_base64, size_t len,
                             int timeout_ms, char *err, size_t err_cap);

#ifdef __cplusplus
}
#endif
