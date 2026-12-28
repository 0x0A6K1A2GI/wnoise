#ifndef WNOISE_DECODER_H
#define WNOISE_DECODER_H

#define SAMPLE_RATE 48000
#define CHANNELS 2

typedef struct Decoder Decoder;

int decoder_open(Decoder **out, const char *path);
void decoder_close(Decoder *decoder);
int decoder_mix(Decoder *decoder, float *mix, int frames, float gain);

#endif
