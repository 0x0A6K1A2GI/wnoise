#ifndef WNOISE_M4A_H
#define WNOISE_M4A_H

#include <libavcodec/avcodec.h>

typedef struct M4aReader M4aReader;

// Returns NULL for layouts that need the general-purpose FFmpeg demuxer.
M4aReader *m4a_open(const char *path, AVCodecContext *codec);
void m4a_close(M4aReader *reader);
void m4a_rewind(M4aReader *reader);
int m4a_read(M4aReader *reader, AVPacket *packet);

#endif
