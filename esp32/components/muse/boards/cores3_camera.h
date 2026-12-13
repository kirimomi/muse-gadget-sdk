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

#include "driver/i2c_master.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Registers the M5Stack CoreS3 built-in GC0308 DVP sensor on its shared I2C bus. */
void cores3_camera_register(i2c_master_bus_handle_t bus);
/* camera.capture: one JPEG, base64-encoded; *error says why on false. */
bool cores3_camera_capture(char **jpeg_base64, const char **error);
/* Active countdown number (3, 2, 1) while preparing a capture, or 0 otherwise. */
int cores3_camera_countdown(void);
/* Status hint label for a countdown step (3, 2, 1, or 0/default). */
static inline const char *cores3_camera_countdown_hint(int step)
{
    switch (step) {
    case 3: return "TAKING A PHOTO 3";
    case 2: return "TAKING A PHOTO 2";
    case 1: return "TAKING A PHOTO 1";
    default: return "TAKING A PHOTO";
    }
}

#ifdef __cplusplus
}
#endif
