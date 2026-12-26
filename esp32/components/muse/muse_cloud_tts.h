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
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/*
 * Asynchronous TTS streaming worker (CONFIG_MUSE_GEMINI_TTS).
 *
 * Supports three selectable providers (muse_settings_tts_provider()):
 *   - Gemini TTS: HTTPS POST :streamGenerateContent?alt=sse (24 kHz PCM)
 *   - Cartesia Sonic: persistent WebSocket /tts/websocket (16 kHz raw pcm_s16le)
 *   - ElevenLabs Flash: WebSocket /v1/text-to-speech/{voice_id}/stream-input (16 kHz pcm_16000)
 *
 * Runs on a PSRAM-backed worker task so muse_chat_session's task stays
 * responsive to WebSocket keepalives and barge-in cancellations. Decoded mono
 * PCM16 streams out via a PSRAM stream buffer for playback at speaker volume.
 *
 * All functions except muse_cloud_tts_init() are called from muse_chat_session's task.
 */

typedef enum {
    MUSE_CLOUD_TTS_IDLE = 0,
    MUSE_CLOUD_TTS_RUNNING,
    MUSE_CLOUD_TTS_DONE_OK,
    MUSE_CLOUD_TTS_DONE_ERROR,
} muse_cloud_tts_status_t;

/* Creates the worker task and PSRAM buffers (idempotent). */
bool muse_cloud_tts_init(void);

/* Starts streaming TTS for UTF-8 `text` (`len` bytes). Cancels any prior job.
 * Returns false if the worker isn't initialized or `text` is empty. */
bool muse_cloud_tts_start(const char *text, size_t len);

/* Non-blocking read of decoded mono PCM16 samples for the active job, with the
 * configured playback gain and soft clipping applied.
 * Sets *rate_hz to the audio sample rate (e.g. 24000). Returns samples read. */
size_t muse_cloud_tts_read_pcm(int16_t *out, size_t max_samples, int *rate_hz);

/* Status of the active job. Even after DONE_OK/DONE_ERROR, call
 * muse_cloud_tts_read_pcm() until it returns 0 to drain buffered audio. */
muse_cloud_tts_status_t muse_cloud_tts_status(void);

/* Byte offset in the active job's input text already synthesized into PCM.
 * Used on mid-reply DONE_ERROR to pace only the unspoken remainder silently. */
size_t muse_cloud_tts_spoken_bytes(void);

/* Immediately cancels any active TTS request. */
void muse_cloud_tts_cancel(void);

/* Closes any idle persistent TTS connection (e.g. Cartesia WebSocket) on the
 * worker task so light sleep / Wi-Fi nap don't keep polling a dead socket.
 * Thread-safe; no-op while a job is active or no worker exists. */
void muse_cloud_tts_close_idle(void);

#ifdef __cplusplus
}
#endif
