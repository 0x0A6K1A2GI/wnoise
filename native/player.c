#define _POSIX_C_SOURCE 200809L

#include "decoder.h"

#include <errno.h>
#include <limits.h>
#include <math.h>
#include <poll.h>
#include <pulse/simple.h>
#include <pulse/error.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
#include <libavutil/error.h>
#include <libavutil/log.h>

#define BLOCK_FRAMES (SAMPLE_RATE / 100)
#define BLOCK_NS 10000000L

typedef struct {
    Decoder *decoder;
    float gain;
    int paused;
} Layer;

static int reply(int control, const char *message)
{
    return send(control, message, strlen(message), 0) < 0 ? -1 : 0;
}

static int report_error(int control, const char *detail)
{
    char message[256];
    snprintf(message, sizeof(message), "error %s", detail);
    return reply(control, message);
}

static int valid_gain(float gain)
{
    return isfinite(gain) && gain >= 0 && gain <= 32;
}

// SOCK_SEQPACKET 保留每条命令的边界。切歌命令最后一个字段是原始路径。
static int handle_command(int control, Layer *layers, size_t layer_count)
{
    char command[8192];
    ssize_t size = recv(control, command, sizeof(command) - 1, 0);
    if (size <= 0)
        return 0;
    command[size] = '\0';
    if (!strcmp(command, "q"))
        return 0;

    size_t index;
    float gain;
    int paused;
    int path_offset = 0;
    if (sscanf(command, "v %zu %f", &index, &gain) == 2) {
        if (index < layer_count && valid_gain(gain))
            layers[index].gain = gain;
    } else if (sscanf(command, "p %zu %d", &index, &paused) == 2) {
        if (index < layer_count)
            layers[index].paused = paused != 0;
    } else if (sscanf(command, "l %zu %f %n", &index, &gain, &path_offset) == 2 && path_offset) {
        if (index >= layer_count || !valid_gain(gain) || command[path_offset] != '/')
            return report_error(control, "invalid track") == 0;
        Decoder *next = NULL;
        int result = decoder_open(&next, command + path_offset);
        if (result < 0) {
            char error[AV_ERROR_MAX_STRING_SIZE];
            return report_error(control, av_make_error_string(error, sizeof(error), result)) == 0;
        }
        decoder_close(layers[index].decoder);
        layers[index] = (Layer){.decoder = next, .gain = gain};
        return reply(control, "ok") == 0;
    }
    return 1;
}

static int read_commands(int control, Layer *layers, size_t count, int timeout)
{
    struct pollfd event = {.fd = control, .events = POLLIN};
    int ready;
    while ((ready = poll(&event, 1, timeout)) > 0) {
        if (!(event.revents & POLLIN) || !handle_command(control, layers, count))
            return 0;
        timeout = 0;
    }
    return ready == 0 || errno == EINTR;
}

static pa_simple *open_pulse(int *error)
{
    const pa_sample_spec format = {.format = PA_SAMPLE_FLOAT32NE, .rate = SAMPLE_RATE, .channels = CHANNELS};
    const pa_buffer_attr buffer = {
        .maxlength = (uint32_t)-1,
        .tlength = BLOCK_FRAMES * CHANNELS * sizeof(float) * 4,
        .prebuf = (uint32_t)-1,
        .minreq = BLOCK_FRAMES * CHANNELS * sizeof(float),
        .fragsize = (uint32_t)-1,
    };
    return pa_simple_new(NULL, "wnoise", PA_STREAM_PLAYBACK, NULL, "白噪音", &format, NULL, &buffer, error);
}

static void pace_output(struct timespec *next)
{
    // null 和 PCM 输出也按实际播放速度前进，循环和按键可在无声环境验证。
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    if (next->tv_sec < now.tv_sec || (next->tv_sec == now.tv_sec && next->tv_nsec < now.tv_nsec))
        *next = now;
    next->tv_nsec += BLOCK_NS;
    if (next->tv_nsec >= 1000000000L) {
        next->tv_sec++;
        next->tv_nsec -= 1000000000L;
    }
    clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, next, NULL);
}

static int playback(int control, Layer *layers, size_t count, pa_simple *pulse, int pcm)
{
    struct timespec next = {0};
    int timeout = 0;
    int pulse_error;
    while (read_commands(control, layers, count, timeout)) {
        float mix[BLOCK_FRAMES * CHANNELS] = {0};
        size_t alive = 0;
        size_t active = 0;
        for (size_t i = 0; i < count; i++) {
            Layer *layer = &layers[i];
            if (!layer->decoder)
                continue;
            if (!layer->paused) {
                int result = decoder_mix(layer->decoder, mix, BLOCK_FRAMES, layer->gain);
                if (result < 0) {
                    char error[AV_ERROR_MAX_STRING_SIZE];
                    fprintf(stderr, "wnoise-player: audio layer %zu: %s\n", i + 1,
                            av_make_error_string(error, sizeof(error), result));
                    decoder_close(layer->decoder);
                    layer->decoder = NULL;
                    continue;
                }
                active++;
            }
            alive++;
        }
        if (!alive)
            return 1;
        if (!active) {
            timeout = -1;
            continue;
        }
        timeout = 0;
        if (pulse) {
            if (pa_simple_write(pulse, mix, sizeof(mix), &pulse_error) < 0) {
                fprintf(stderr, "wnoise-player: %s\n", pa_strerror(pulse_error));
                return 1;
            }
        } else {
            if (pcm && fwrite(mix, sizeof(mix), 1, stdout) != 1)
                return 1;
            pace_output(&next);
        }
    }
    return 0;
}

int main(int argc, char **argv)
{
    if (argc < 5 || argc % 2 == 0) {
        fprintf(stderr, "usage: wnoise-player CONTROL_FD pulse|null|pcm GAIN PATH [GAIN PATH ...]\n");
        return 2;
    }
    char *end;
    long fd = strtol(argv[1], &end, 10);
    if (end == argv[1] || *end || fd < 0 || fd > INT_MAX)
        return 2;
    int control = (int)fd;
    int use_pulse = !strcmp(argv[2], "pulse");
    int pcm = !strcmp(argv[2], "pcm");
    if (!use_pulse && !pcm && strcmp(argv[2], "null")) {
        report_error(control, "unknown audio output");
        return 2;
    }
    signal(SIGPIPE, SIG_IGN);
    av_log_set_level(AV_LOG_ERROR);
    if (pcm)
        setvbuf(stdout, NULL, _IONBF, 0);

    size_t count = (size_t)(argc - 3) / 2;
    Layer *layers = calloc(count, sizeof(*layers));
    if (!layers) {
        report_error(control, "out of memory");
        return 1;
    }
    pa_simple *pulse = NULL;
    int status = 1;
    for (size_t i = 0; i < count; i++) {
        float gain = strtof(argv[3 + i * 2], &end);
        const char *path = argv[4 + i * 2];
        if (*end || !valid_gain(gain) || *path != '/') {
            report_error(control, "invalid gain or audio path");
            goto cleanup;
        }
        layers[i].gain = gain;
        int result = decoder_open(&layers[i].decoder, path);
        if (result < 0) {
            char error[AV_ERROR_MAX_STRING_SIZE];
            report_error(control, av_make_error_string(error, sizeof(error), result));
            goto cleanup;
        }
    }
    if (use_pulse) {
        int error;
        pulse = open_pulse(&error);
        if (!pulse) {
            report_error(control, pa_strerror(error));
            goto cleanup;
        }
    }
    if (reply(control, "ok") == 0)
        status = playback(control, layers, count, pulse, pcm);

cleanup:
    if (pulse)
        pa_simple_free(pulse);
    for (size_t i = 0; i < count; i++)
        decoder_close(layers[i].decoder);
    free(layers);
    close(control);
    return status;
}
