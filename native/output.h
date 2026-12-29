#ifndef WNOISE_OUTPUT_H
#define WNOISE_OUTPUT_H

#include <stddef.h>

#include "decoder.h"

#define AUDIO_BLOCK_FRAMES (SAMPLE_RATE / 100)

#if defined(__APPLE__)
#define OUTPUT_NAME "coreaudio"
#else
#define OUTPUT_NAME "pulse"
#endif

typedef struct Output Output;

// 打开系统默认音频输出；失败返回 NULL 并向 error 写入原因。
Output *output_open(char *error, size_t error_size);
// 写入一块 48 kHz 立体声 float32 PCM；成功返回 0，失败返回 -1 并向 error 写入原因。
int output_write(Output *output, const void *samples, size_t size, char *error, size_t error_size);
void output_close(Output *output);

#endif
