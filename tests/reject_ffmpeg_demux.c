#include <errno.h>
#include <libavformat/avformat.h>

// 禁止测试版播放器打开 FFmpeg 解复用器，AAC 解码仍使用 FFmpeg。
int wnoise_test_reject_demux(AVFormatContext **context, const char *url,
                             const AVInputFormat *format, AVDictionary **options)
{
    (void)context;
    (void)url;
    (void)format;
    (void)options;
    return AVERROR(ENOSYS);
}
