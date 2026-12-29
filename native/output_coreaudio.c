#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#endif

#include "output.h"

#include <AudioToolbox/AudioToolbox.h>
#include <errno.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

// 通过默认 AudioQueue 输出：保持少量缓冲排队，回调归还缓冲后继续写入。
#define QUEUE_DEPTH 4
#define BUFFER_BYTES ((size_t)AUDIO_BLOCK_FRAMES * CHANNELS * sizeof(float))
#define WAIT_STEP_MS 100
#define STALL_TIMEOUT_MS 3000

struct Output {
    AudioQueueRef queue;
    AudioQueueBufferRef buffers[QUEUE_DEPTH];
    int queued[QUEUE_DEPTH];
    int next;
    int started;
    pthread_mutex_t lock;
    pthread_cond_t cond;
};

static void buffer_finished(void *user, AudioQueueRef queue, AudioQueueBufferRef buffer)
{
    Output *output = user;
    (void)queue;
    if (!buffer)
        return;
    pthread_mutex_lock(&output->lock);
    for (int i = 0; i < QUEUE_DEPTH; i++) {
        if (output->buffers[i] == buffer) {
            output->queued[i] = 0;
            break;
        }
    }
    pthread_cond_broadcast(&output->cond);
    pthread_mutex_unlock(&output->lock);
}

static void free_output(Output *output)
{
    if (output->queue)
        AudioQueueDispose(output->queue, true);
    pthread_cond_destroy(&output->cond);
    pthread_mutex_destroy(&output->lock);
    free(output);
}

Output *output_open(char *error, size_t error_size)
{
    Output *output = calloc(1, sizeof(*output));
    if (!output) {
        snprintf(error, error_size, "out of memory");
        return NULL;
    }
    pthread_mutex_init(&output->lock, NULL);
    pthread_cond_init(&output->cond, NULL);

    const AudioStreamBasicDescription format = {
        .mSampleRate = SAMPLE_RATE,
        .mFormatID = kAudioFormatLinearPCM,
        .mFormatFlags = kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
        .mBytesPerPacket = CHANNELS * sizeof(float),
        .mFramesPerPacket = 1,
        .mBytesPerFrame = CHANNELS * sizeof(float),
        .mChannelsPerFrame = CHANNELS,
        .mBitsPerChannel = 32,
    };
    OSStatus status = AudioQueueNewOutput(&format, buffer_finished, output, NULL, NULL, 0, &output->queue);
    if (status == noErr) {
        for (int i = 0; i < QUEUE_DEPTH; i++) {
            status = AudioQueueAllocateBuffer(output->queue, (UInt32)BUFFER_BYTES, &output->buffers[i]);
            if (status != noErr)
                break;
        }
    }
    if (status != noErr) {
        snprintf(error, error_size, "AudioQueue setup failed (%d)", (int)status);
        free_output(output);
        return NULL;
    }
    return output;
}

int output_write(Output *output, const void *samples, size_t size, char *error, size_t error_size)
{
    if (size > BUFFER_BYTES) {
        snprintf(error, error_size, "audio block too large");
        return -1;
    }
    pthread_mutex_lock(&output->lock);
    int waited = 0;
    while (output->queued[output->next]) {
        if (waited >= STALL_TIMEOUT_MS) {
            pthread_mutex_unlock(&output->lock);
            snprintf(error, error_size, "audio output stalled");
            return -1;
        }
        struct timespec deadline;
        clock_gettime(CLOCK_REALTIME, &deadline);
        deadline.tv_nsec += WAIT_STEP_MS * 1000000L;
        if (deadline.tv_nsec >= 1000000000L) {
            deadline.tv_sec++;
            deadline.tv_nsec -= 1000000000L;
        }
        pthread_cond_timedwait(&output->cond, &output->lock, &deadline);
        waited += WAIT_STEP_MS;
    }
    int index = output->next;
    output->next = (output->next + 1) % QUEUE_DEPTH;
    AudioQueueBufferRef buffer = output->buffers[index];
    memcpy(buffer->mAudioData, samples, size);
    buffer->mAudioDataByteSize = (UInt32)size;
    OSStatus status = AudioQueueEnqueueBuffer(output->queue, buffer, 0, NULL);
    if (status == noErr) {
        output->queued[index] = 1;
        if (!output->started) {
            status = AudioQueueStart(output->queue, NULL);
            if (status == noErr)
                output->started = 1;
        }
    }
    pthread_mutex_unlock(&output->lock);
    if (status != noErr) {
        snprintf(error, error_size, "AudioQueue playback failed (%d)", (int)status);
        return -1;
    }
    return 0;
}

void output_close(Output *output)
{
    if (!output)
        return;
    if (output->started)
        AudioQueueStop(output->queue, true);
    free_output(output);
}
