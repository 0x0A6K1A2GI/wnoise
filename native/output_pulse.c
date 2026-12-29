#include "output.h"

#include <pulse/error.h>
#include <pulse/simple.h>
#include <stdio.h>
#include <stdlib.h>

struct Output {
    pa_simple *pulse;
};

Output *output_open(char *error, size_t error_size)
{
    const pa_sample_spec format = {.format = PA_SAMPLE_FLOAT32NE, .rate = SAMPLE_RATE, .channels = CHANNELS};
    const pa_buffer_attr buffer = {
        .maxlength = (uint32_t)-1,
        .tlength = AUDIO_BLOCK_FRAMES * CHANNELS * sizeof(float) * 4,
        .prebuf = (uint32_t)-1,
        .minreq = AUDIO_BLOCK_FRAMES * CHANNELS * sizeof(float),
        .fragsize = (uint32_t)-1,
    };
    int pulse_error;
    pa_simple *pulse = pa_simple_new(NULL, "wnoise", PA_STREAM_PLAYBACK, NULL, "白噪音", &format, NULL, &buffer, &pulse_error);
    if (!pulse) {
        snprintf(error, error_size, "%s", pa_strerror(pulse_error));
        return NULL;
    }
    Output *output = calloc(1, sizeof(*output));
    if (!output) {
        pa_simple_free(pulse);
        snprintf(error, error_size, "out of memory");
        return NULL;
    }
    output->pulse = pulse;
    return output;
}

int output_write(Output *output, const void *samples, size_t size, char *error, size_t error_size)
{
    int pulse_error;
    if (pa_simple_write(output->pulse, samples, size, &pulse_error) < 0) {
        snprintf(error, error_size, "%s", pa_strerror(pulse_error));
        return -1;
    }
    return 0;
}

void output_close(Output *output)
{
    if (!output)
        return;
    pa_simple_free(output->pulse);
    free(output);
}
