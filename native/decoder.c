#include "decoder.h"
#include "m4a.h"

#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/mem.h>
#include <libswresample/swresample.h>
#include <string.h>
#include <strings.h>

struct Decoder {
    char *path;
    M4aReader *m4a;
    AVFormatContext *input;
    AVCodecContext *codec;
    AVFrame *frame;
    AVPacket *packet;
    SwrContext *resampler;
    AVChannelLayout input_layout;
    int input_rate;
    int input_format;
    int stream;
    int64_t first_timestamp;
    int seen_packet;
    int draining;
    int decoded_in_loop;
    float *samples;
    unsigned int sample_capacity;
    int sample_count;
    int sample_offset;
};

static void close_audio(Decoder *decoder)
{
    m4a_close(decoder->m4a);
    decoder->m4a = NULL;
    av_frame_free(&decoder->frame);
    av_packet_free(&decoder->packet);
    avcodec_free_context(&decoder->codec);
    avformat_close_input(&decoder->input);
}

void decoder_close(Decoder *decoder)
{
    if (!decoder)
        return;
    close_audio(decoder);
    swr_free(&decoder->resampler);
    av_channel_layout_uninit(&decoder->input_layout);
    av_free(decoder->samples);
    av_free(decoder->path);
    av_free(decoder);
}

static int start_codec(Decoder *decoder, const AVCodec *codec)
{
    decoder->frame = av_frame_alloc();
    decoder->packet = av_packet_alloc();
    if (!decoder->frame || !decoder->packet)
        return AVERROR(ENOMEM);
    decoder->codec->thread_count = 1;
    return avcodec_open2(decoder->codec, codec, NULL);
}

static int open_m4a(Decoder *decoder)
{
    const AVCodec *codec = avcodec_find_decoder(AV_CODEC_ID_AAC);
    if (!codec)
        return AVERROR_DECODER_NOT_FOUND;
    decoder->codec = avcodec_alloc_context3(codec);
    if (!decoder->codec)
        return AVERROR(ENOMEM);
    decoder->m4a = m4a_open(decoder->path, decoder->codec);
    if (!decoder->m4a)
        return AVERROR_INVALIDDATA;
    return start_codec(decoder, codec);
}

static int open_ffmpeg_audio(Decoder *decoder)
{
    const AVCodec *codec = NULL;
    AVDictionary *options = NULL;
    int result = av_dict_set(&options, "protocol_whitelist", "file", 0);
    if (result >= 0)
        result = avformat_open_input(&decoder->input, decoder->path, NULL, &options);
    av_dict_free(&options);
    if (result < 0)
        return result;
    if ((result = avformat_find_stream_info(decoder->input, NULL)) < 0)
        return result;
    result = av_find_best_stream(decoder->input, AVMEDIA_TYPE_AUDIO, -1, -1, &codec, 0);
    if (result < 0)
        return result;
    decoder->stream = result;
    decoder->codec = avcodec_alloc_context3(codec);
    if (!decoder->codec)
        return AVERROR(ENOMEM);

    AVStream *stream = decoder->input->streams[decoder->stream];
    result = avcodec_parameters_to_context(decoder->codec, stream->codecpar);
    if (result < 0)
        return result;
    decoder->codec->pkt_timebase = stream->time_base;
    return start_codec(decoder, codec);
}

static int rewind_audio(Decoder *decoder)
{
    if (!decoder->decoded_in_loop)
        return AVERROR_INVALIDDATA;
    decoder->draining = 0;
    decoder->decoded_in_loop = 0;
    if (decoder->m4a) {
        m4a_rewind(decoder->m4a);
        avcodec_flush_buffers(decoder->codec);
        return 0;
    }
    const char *container = decoder->input->iformat->name;
    if (!strcmp(container, "ogg") || !strcmp(container, "aac") || decoder->codec->codec_id == AV_CODEC_ID_OPUS) {
        // Ogg、裸 AAC 和 WebM Opus 普通 seek 后可能缺少首包的预热或裁剪信息。
        close_audio(decoder);
        return open_ffmpeg_audio(decoder);
    }
    int64_t start = decoder->first_timestamp;
    if (start == AV_NOPTS_VALUE) {
        start = decoder->input->streams[decoder->stream]->start_time;
        if (start == AV_NOPTS_VALUE)
            start = 0;
    }
    // 从首包重读，保留文件开头的编码预热和跳过样本信息。
    int result = av_seek_frame(decoder->input, decoder->stream, start, AVSEEK_FLAG_BACKWARD);
    if (result < 0) {
        close_audio(decoder);
        return open_ffmpeg_audio(decoder);
    }
    avcodec_flush_buffers(decoder->codec);
    return 0;
}

static int feed_decoder(Decoder *decoder)
{
    AVPacket *packet = decoder->packet;
    int result;
    for (;;) {
        result = decoder->m4a ? m4a_read(decoder->m4a, packet) : av_read_frame(decoder->input, packet);
        if (result < 0)
            break;
        if (decoder->m4a || packet->stream_index == decoder->stream) {
            if (!decoder->seen_packet) {
                decoder->first_timestamp = packet->dts == AV_NOPTS_VALUE ? packet->pts : packet->dts;
                decoder->seen_packet = 1;
            }
            result = avcodec_send_packet(decoder->codec, packet);
            av_packet_unref(packet);
            return result;
        }
        av_packet_unref(packet);
    }
    if (result != AVERROR_EOF)
        return result;
    if (decoder->draining)
        return AVERROR_INVALIDDATA;
    decoder->draining = 1;
    return avcodec_send_packet(decoder->codec, NULL);
}

static int convert_frame(Decoder *decoder)
{
    AVFrame *frame = decoder->frame;
    if (!decoder->resampler || decoder->input_rate != frame->sample_rate ||
        decoder->input_format != frame->format ||
        av_channel_layout_compare(&decoder->input_layout, &frame->ch_layout)) {
        AVChannelLayout output_layout = AV_CHANNEL_LAYOUT_STEREO;
        av_channel_layout_uninit(&decoder->input_layout);
        int result = av_channel_layout_copy(&decoder->input_layout, &frame->ch_layout);
        if (result < 0)
            return result;
        AVChannelLayout input_layout = decoder->input_layout;
        if (input_layout.order == AV_CHANNEL_ORDER_UNSPEC)
            av_channel_layout_default(&input_layout, input_layout.nb_channels);
        swr_free(&decoder->resampler);
        result = swr_alloc_set_opts2(&decoder->resampler, &output_layout,
                                     AV_SAMPLE_FMT_FLT, SAMPLE_RATE, &input_layout,
                                     frame->format, frame->sample_rate, 0, NULL);
        if (result < 0)
            return result;
        result = swr_init(decoder->resampler);
        if (result < 0)
            return result;
        decoder->input_rate = frame->sample_rate;
        decoder->input_format = frame->format;
    }
    int capacity = swr_get_out_samples(decoder->resampler, frame->nb_samples);
    if (capacity <= 0)
        return capacity;
    av_fast_malloc(&decoder->samples, &decoder->sample_capacity,
                   (size_t)capacity * CHANNELS * sizeof(float));
    if (!decoder->samples)
        return AVERROR(ENOMEM);
    uint8_t *output[] = {(uint8_t *)decoder->samples};
    return swr_convert(decoder->resampler, output, capacity,
                       (const uint8_t **)frame->extended_data, frame->nb_samples);
}

static int next_samples(Decoder *decoder)
{
    for (;;) {
        int result = avcodec_receive_frame(decoder->codec, decoder->frame);
        if (result == AVERROR(EAGAIN)) {
            result = feed_decoder(decoder);
        } else if (result == AVERROR_EOF) {
            // 重绕解码器，但让重采样器跨越循环边界连续工作。
            result = rewind_audio(decoder);
        } else if (result >= 0) {
            if (decoder->frame->nb_samples > 0)
                decoder->decoded_in_loop = 1;
            result = convert_frame(decoder);
            av_frame_unref(decoder->frame);
            if (result > 0) {
                decoder->sample_count = result;
                decoder->sample_offset = 0;
                return 0;
            }
        }
        if (result < 0)
            return result;
    }
}

int decoder_open(Decoder **out, const char *path)
{
    Decoder *decoder = av_mallocz(sizeof(*decoder));
    if (!decoder)
        return AVERROR(ENOMEM);
    decoder->path = av_strdup(path);
    if (!decoder->path) {
        decoder_close(decoder);
        return AVERROR(ENOMEM);
    }
    decoder->first_timestamp = AV_NOPTS_VALUE;
    const char *extension = strrchr(path, '.');
    if (extension && !strcasecmp(extension, ".m4a")) {
        // The common AAC layout can play straight from the on-disk sample tables.
        if (open_m4a(decoder) >= 0 && next_samples(decoder) >= 0) {
            *out = decoder;
            return 0;
        }
        close_audio(decoder);
        swr_free(&decoder->resampler);
        decoder->seen_packet = decoder->draining = decoder->decoded_in_loop = 0;
    }
    int result = open_ffmpeg_audio(decoder);
    if (result >= 0)
        result = next_samples(decoder);
    if (result < 0) {
        decoder_close(decoder);
        return result;
    }
    *out = decoder;
    return 0;
}

int decoder_mix(Decoder *decoder, float *mix, int frames, float gain)
{
    int written = 0;
    while (written < frames) {
        if (decoder->sample_offset == decoder->sample_count) {
            int result = next_samples(decoder);
            if (result < 0)
                return result;
        }
        int count = decoder->sample_count - decoder->sample_offset;
        if (count > frames - written)
            count = frames - written;
        const float *source = decoder->samples + decoder->sample_offset * CHANNELS;
        float *output = mix + written * CHANNELS;
        for (int i = 0; i < count * CHANNELS; i++)
            output[i] += source[i] * gain;
        decoder->sample_offset += count;
        written += count;
    }
    return 0;
}
