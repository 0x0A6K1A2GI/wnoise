#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#else
#define _POSIX_C_SOURCE 200809L
#endif

#include "decoder.h"
#include "output.h"

#include <errno.h>
#include <limits.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
#include <libavutil/error.h>
#include <libavutil/log.h>

#define BLOCK_NS 10000000L
#define CONTROL_PROTOCOL 2

#ifdef HAVE_CAVA
#include <cavacore.h>

#define BANDS 40
#define SPECTRUM_SAMPLES (5 * AUDIO_BLOCK_FRAMES * CHANNELS)

// 一个播放器进程只有一条混音输出。攒满 50 ms 再分析，不改变音频块大小。
static struct cava_plan *spectrum;
static int spectrum_fd;

static void send_spectrum(const float *mix)
{
    static double samples[SPECTRUM_SAMPLES];
    static int used;
    for (int i = 0; i < AUDIO_BLOCK_FRAMES * CHANNELS; i++)
        samples[used++] = mix[i] * 32768.0;  // CAVA 输入采用 16 位 PCM 幅度，混音缓冲是归一化浮点数。
    if (used < SPECTRUM_SAMPLES)
        return;
    double levels[BANDS * CHANNELS];
    cava_execute(samples, used, levels, spectrum);
    used = 0;

    // 分别分析左右声道再合并，避免反相声道抵消。每个频带用一个字节。
    unsigned char bars[BANDS];
    for (int i = 0; i < BANDS; i++) {
        double level = (levels[i] + levels[i + BANDS]) * 0.5;
        bars[i] = level >= 1 ? 255 : level > 0 ? (unsigned char)(level * 255) : 0;
    }
    // 独立的数据报通道。界面来不及读取时直接丢帧，绝不阻塞声音或控制回复。
    send(spectrum_fd, bars, sizeof(bars), MSG_DONTWAIT);
}
#endif

typedef struct {
    Decoder *decoder;
    float gain;
    int paused;
} Layer;

static int write_all(int control, const void *data, size_t size)
{
    const char *cursor = data;
    while (size > 0) {
        ssize_t written = send(control, cursor, size, 0);
        if (written < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        cursor += written;
        size -= (size_t)written;
    }
    return 0;
}

static int read_all(int control, void *data, size_t size)
{
    char *cursor = data;
    while (size > 0) {
        ssize_t got = recv(control, cursor, size, 0);
        if (got < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        if (got == 0)
            return -1;
        cursor += got;
        size -= (size_t)got;
    }
    return 0;
}

static int reply(int control, const char *message)
{
    size_t length = strlen(message);
    unsigned char header[4] = {
        (unsigned char)(length >> 24),
        (unsigned char)(length >> 16),
        (unsigned char)(length >> 8),
        (unsigned char)length,
    };
    return write_all(control, header, sizeof(header)) < 0 || write_all(control, message, length) < 0 ? -1 : 0;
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

// 控制通道使用 4 字节大端长度前缀分帧，切歌命令最后一个字段是原始路径。
static int handle_command(int control, Layer *layers, size_t layer_count)
{
    unsigned char header[4];
    if (read_all(control, header, sizeof(header)) < 0)
        return 0;
    uint32_t length = ((uint32_t)header[0] << 24) | ((uint32_t)header[1] << 16)
                    | ((uint32_t)header[2] << 8) | (uint32_t)header[3];
    if (length == 0 || length >= 8192)
        return 0;
    char command[8192];
    if (read_all(control, command, length) < 0)
        return 0;
    command[length] = '\0';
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
    struct timespec delay = {.tv_sec = next->tv_sec - now.tv_sec, .tv_nsec = next->tv_nsec - now.tv_nsec};
    if (delay.tv_nsec < 0) {
        delay.tv_sec--;
        delay.tv_nsec += 1000000000L;
    }
    while (nanosleep(&delay, &delay) < 0 && errno == EINTR) {
    }
}

static int playback(int control, Layer *layers, size_t count, Output *output, int pcm, int ready_sent)
{
    struct timespec next = {0};
    int timeout = 0;
    while (read_commands(control, layers, count, timeout)) {
        float mix[AUDIO_BLOCK_FRAMES * CHANNELS] = {0};
        size_t alive = 0;
        size_t active = 0;
        for (size_t i = 0; i < count; i++) {
            Layer *layer = &layers[i];
            if (!layer->decoder)
                continue;
            if (!layer->paused) {
                int result = decoder_mix(layer->decoder, mix, AUDIO_BLOCK_FRAMES, layer->gain);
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
#ifdef HAVE_CAVA
        if (spectrum)
            send_spectrum(mix);
#endif
        if (output) {
            char error[256];
            if (output_write(output, mix, sizeof(mix), error, sizeof(error)) < 0) {
                fprintf(stderr, "wnoise-player: %s\n", error);
                if (!ready_sent)
                    report_error(control, error);
                return 1;
            }
            if (!ready_sent) {
                // 首次真正输出成功后才报告就绪，启动失败可让 Python 立即回退到 mpv。
                if (reply(control, "ok") < 0)
                    return 1;
                ready_sent = 1;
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
    if (argc == 2 && !strcmp(argv[1], "--protocol")) {
        printf("%d\n", CONTROL_PROTOCOL);
        return 0;
    }
    if (argc < 5 || argc % 2 == 0) {
        fprintf(stderr, "usage: wnoise-player CONTROL_FD %s|null|pcm GAIN PATH [GAIN PATH ...]\n", OUTPUT_NAME);
        return 2;
    }
    char *end;
    long fd = strtol(argv[1], &end, 10);
    if (end == argv[1] || *end || fd < 0 || fd > INT_MAX)
        return 2;
    int control = (int)fd;
    int use_output = !strcmp(argv[2], OUTPUT_NAME);
    int pcm = !strcmp(argv[2], "pcm");
    if (!use_output && !pcm && strcmp(argv[2], "null")) {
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
    Output *output = NULL;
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
    if (use_output) {
        char error[256];
        output = output_open(error, sizeof(error));
        if (!output) {
            report_error(control, error);
            goto cleanup;
        }
    }
#ifdef HAVE_CAVA
    const char *meter = getenv("WNOISE_SPECTRUM_FD");
    if (meter) {
        spectrum_fd = atoi(meter);
        spectrum = cava_init(BANDS, SAMPLE_RATE, CHANNELS, 1, 0.45, 50, 12000);
    }
#endif
    int ready_sent = !use_output;
    if (ready_sent && reply(control, "ok") != 0)
        goto cleanup;
    status = playback(control, layers, count, output, pcm, ready_sent);

cleanup:
#ifdef HAVE_CAVA
    if (spectrum)
        cava_destroy(spectrum);
#endif
    output_close(output);
    for (size_t i = 0; i < count; i++)
        decoder_close(layers[i].decoder);
    free(layers);
    close(control);
    return status;
}
