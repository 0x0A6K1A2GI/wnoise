#define _FILE_OFFSET_BITS 64
#define _POSIX_C_SOURCE 200809L

/*
 * Stream unfragmented M4A files containing one local AAC-LC track. The timing
 * table must describe 1024-sample AAC frames with an optional shorter last frame.
 * A single full-track edit may trim encoder priming. Other layouts use FFmpeg.
 *
 * stco (or co64) gives each chunk's file offset. stsc tells us how many packets
 * belong to each chunk. stsz gives the packet lengths, read one page at a time.
 */

#include "m4a.h"

#include <libavutil/intreadwrite.h>
#include <libavutil/mathematics.h>
#include <libavutil/mem.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define TAG(name) AV_RB32(name)
#define AAC_FRAME_SAMPLES 1024
#define SIZE_PAGE_ENTRIES 1024

enum {
    ES_DESCRIPTOR = 0x03,
    DECODER_CONFIG_DESCRIPTOR = 0x04,
    DECODER_SPECIFIC_INFO = 0x05,
    MPEG4_AUDIO_TYPE = 0x40,
    AUDIO_STREAM_FLAGS = 0x15,
    AAC_LC_OBJECT_TYPE = 2,
};

typedef struct {
    uint64_t start, end;
    uint32_t type;
} Box;

typedef struct {
    uint64_t offset;
    uint32_t count;
} Table;

struct M4aReader {
    FILE *file;
    Box media_data;
    Table sizes, chunks, runs;
    uint32_t fixed_size, chunk_width, priming, last_duration;

    // Sample sizes live on disk. Only one page and the active chunk run stay in memory.
    uint8_t size_page[SIZE_PAGE_ENTRIES * 4];
    uint32_t page_number;
    uint32_t sample, chunk, run, next_run_chunk, samples_per_chunk, remaining_in_chunk;
    uint64_t position;
};

static int read_at(M4aReader *reader, uint64_t offset, void *buffer, size_t size)
{
    return pread(fileno(reader->file), buffer, size, offset) == (ssize_t)size;
}

static int read_box(M4aReader *reader, Box parent, uint64_t offset, Box *box)
{
    uint8_t header[16];
    if (offset > parent.end || parent.end - offset < 8 || !read_at(reader, offset, header, 8))
        return 0;

    uint64_t size = AV_RB32(header);
    unsigned header_size = 8;
    if (size == 1) {
        if (parent.end - offset < 16 || !read_at(reader, offset + 8, header + 8, 8))
            return 0;
        size = AV_RB64(header + 8);
        header_size = 16;
    } else if (size == 0) {
        size = parent.end - offset;
    }
    if (size < header_size || size > parent.end - offset)
        return 0;

    *box = (Box){offset + header_size, offset + size, AV_RB32(header + 4)};
    return 1;
}

// Return 0 for an absent box and -1 for invalid structure or duplicate boxes.
static int find_box(M4aReader *reader, Box parent, uint32_t type, Box *found)
{
    int count = 0;
    for (uint64_t offset = parent.start; offset < parent.end;) {
        Box box;
        if (!read_box(reader, parent, offset, &box))
            return -1;
        if (box.type == type) {
            if (count++)
                return -1;
            *found = box;
        }
        offset = box.end;
    }
    return count;
}

static int read_box_data(M4aReader *reader, Box box, void *buffer, size_t size)
{
    return size <= box.end - box.start && read_at(reader, box.start, buffer, size);
}

static uint32_t timescale(M4aReader *reader, Box parent, uint32_t type)
{
    Box box;
    uint8_t data[24];
    if (find_box(reader, parent, type, &box) != 1 || !read_box_data(reader, box, data, 16))
        return 0;
    if (data[0] == 0)
        return AV_RB32(data + 12);
    if (data[0] == 1 && read_box_data(reader, box, data, sizeof(data)))
        return AV_RB32(data + 20);
    return 0;
}

// Each MPEG-4 descriptor stores its payload length as up to four 7-bit groups.
static const uint8_t *descriptor(const uint8_t **cursor, const uint8_t *end, int tag, size_t *length)
{
    const uint8_t *data = *cursor;
    if (data == end || *data++ != tag)
        return NULL;
    *length = 0;
    for (int i = 0; i < 4 && data < end; i++) {
        unsigned byte = *data++;
        *length = (*length << 7) | (byte & 127);
        if (!(byte & 128)) {
            if (*length > (size_t)(end - data))
                return NULL;
            *cursor = data + *length;
            return data;
        }
    }
    return NULL;
}

static int read_config(M4aReader *reader, Box stsd, uint8_t *config, uint32_t *sample_rate)
{
    uint8_t header[28], esds_data[128];
    Box entry, esds;
    // The description must be a single version-0 audio entry using data reference 1.
    if (!read_box_data(reader, stsd, header, 8) || AV_RB32(header + 4) != 1 ||
        !read_box(reader, stsd, stsd.start + 8, &entry) || entry.type != TAG("mp4a") ||
        !read_box_data(reader, entry, header, sizeof(header)) ||
        AV_RB16(header + 6) != 1 || AV_RB16(header + 8) != 0)
        return 0;
    *sample_rate = AV_RB16(header + 24);
    entry.start += sizeof(header);
    if (find_box(reader, entry, TAG("esds"), &esds) != 1)
        return 0;
    size_t size = esds.end - esds.start;
    if (size < 4 || size > sizeof(esds_data) || !read_box_data(reader, esds, esds_data, size))
        return 0;

    const uint8_t *cursor = esds_data + 4;
    size_t length;
    const uint8_t *es = descriptor(&cursor, esds_data + size, ES_DESCRIPTOR, &length);
    if (!es || length < 3 || (es[2] & 0xe0))
        return 0;
    cursor = es + 3;
    const uint8_t *decoder = descriptor(&cursor, es + length, DECODER_CONFIG_DESCRIPTOR, &length);
    if (!decoder || length < 13 || decoder[0] != MPEG4_AUDIO_TYPE || decoder[1] != AUDIO_STREAM_FLAGS)
        return 0;
    cursor = decoder + 13;
    const uint8_t *audio = descriptor(&cursor, decoder + length, DECODER_SPECIFIC_INFO, &length);
    if (!audio || length < 2)
        return 0;
    unsigned object_type = audio[0] >> 3;
    unsigned frequency_index = ((audio[0] & 7) << 1) | (audio[1] >> 7);
    unsigned channels = (audio[1] >> 3) & 15;
    unsigned short_frames = audio[1] & 4;
    // Index 15 stores an explicit frequency and shifts the following fields.
    if (object_type != AAC_LC_OBJECT_TYPE || frequency_index == 15 || short_frames ||
        (channels != 1 && channels != 2))
        return 0;
    memcpy(config, audio, length);
    return (int)length;
}

static int read_table(M4aReader *reader, Box box, Table *table, unsigned width)
{
    uint8_t header[8];
    if (!read_box_data(reader, box, header, sizeof(header)) || AV_RB32(header) != 0)
        return 0;
    *table = (Table){box.start + sizeof(header), AV_RB32(header + 4)};
    return table->count > 0 && table->count == (box.end - table->offset) / width;
}

static int read_sample_tables(M4aReader *reader, Box stbl, Box *stsd)
{
    Box stsz = {0}, stsc = {0}, stco = {0}, stts = {0};
    for (uint64_t offset = stbl.start; offset < stbl.end;) {
        Box box, *slot;
        if (!read_box(reader, stbl, offset, &box))
            return 0;
        switch (box.type) {
        case MKBETAG('s', 't', 's', 'd'): slot = stsd; break;
        case MKBETAG('s', 't', 's', 'z'): slot = &stsz; break;
        case MKBETAG('s', 't', 's', 'c'): slot = &stsc; break;
        case MKBETAG('s', 't', 'c', 'o'):
        case MKBETAG('c', 'o', '6', '4'): slot = &stco; break;
        case MKBETAG('s', 't', 't', 's'): slot = &stts; break;
        case MKBETAG('s', 'g', 'p', 'd'):
        case MKBETAG('s', 'b', 'g', 'p'): {
            uint8_t group[8];
            if (!read_box_data(reader, box, group, sizeof(group)) || AV_RB32(group + 4) != TAG("roll"))
                return 0;
            offset = box.end;
            continue;
        }
        default: return 0;
        }
        if (slot->end)
            return 0;
        *slot = box;
        offset = box.end;
    }

    uint8_t data[24];
    if (!read_box_data(reader, stsz, data, 12) || AV_RB32(data) != 0)
        return 0;
    reader->fixed_size = AV_RB32(data + 4);
    reader->sizes = (Table){stsz.start + 12, AV_RB32(data + 8)};
    if (!reader->sizes.count || (!reader->fixed_size &&
        reader->sizes.count != (stsz.end - reader->sizes.offset) / 4))
        return 0;

    reader->chunk_width = stco.type == TAG("co64") ? 8 : 4;
    if (!read_table(reader, stco, &reader->chunks, reader->chunk_width) ||
        !read_table(reader, stsc, &reader->runs, 12) || !read_box_data(reader, stts, data, 16))
        return 0;

    // The last packet may be shorter. Any other timing layout uses FFmpeg's reader.
    uint32_t entries = AV_RB32(data + 4), first_count = AV_RB32(data + 8);
    reader->last_duration = AV_RB32(data + 12);
    if (AV_RB32(data) != 0 || !first_count || !reader->last_duration ||
        reader->last_duration > AAC_FRAME_SAMPLES)
        return 0;
    if (entries == 1 && first_count == reader->sizes.count)
        return first_count == 1 || reader->last_duration == AAC_FRAME_SAMPLES;
    if (entries != 2 || first_count != reader->sizes.count - 1 ||
        reader->last_duration != AAC_FRAME_SAMPLES || !read_box_data(reader, stts, data, 24) ||
        AV_RB32(data + 16) != 1)
        return 0;
    reader->last_duration = AV_RB32(data + 20);
    return reader->last_duration > 0 && reader->last_duration <= AAC_FRAME_SAMPLES;
}

static int read_edit(M4aReader *reader, Box moov, Box track, uint32_t media_scale)
{
    Box edits, edit;
    int found = find_box(reader, track, TAG("edts"), &edits);
    if (found == 0)
        return 1;
    // A single full-track edit may remove the encoder's leading priming samples.
    uint8_t data[20];
    if (found < 0 || find_box(reader, edits, TAG("elst"), &edit) != 1 ||
        !read_box_data(reader, edit, data, sizeof(data)) || AV_RB32(data) != 0 ||
        AV_RB32(data + 4) != 1 || AV_RB32(data + 16) != 0x10000)
        return 0;
    uint32_t start = AV_RB32(data + 12), duration = AV_RB32(data + 8);
    uint32_t movie_scale = timescale(reader, moov, TAG("mvhd"));
    if (!movie_scale || start > AAC_FRAME_SAMPLES)
        return 0;
    int64_t last_start = (int64_t)(reader->sizes.count - 1) * AAC_FRAME_SAMPLES;
    int64_t total = last_start + reader->last_duration;
    if (total <= start)
        return 0;
    int64_t shortest = av_rescale_rnd(total - start, movie_scale, media_scale, AV_ROUND_DOWN);
    int64_t longest = av_rescale_rnd(total - start, movie_scale, media_scale, AV_ROUND_UP);
    int64_t end = av_rescale_rnd(duration, media_scale, movie_scale, AV_ROUND_DOWN) + start;
    if (duration < shortest || duration > longest || end <= last_start)
        return 0;
    reader->priming = start;
    return 1;
}

static int uses_local_media_data(M4aReader *reader, Box minf)
{
    Box dinf, dref, reference;
    uint8_t header[8];
    // A single URL reference with flag 1 points to media data in this file.
    return find_box(reader, minf, TAG("dinf"), &dinf) == 1 &&
        find_box(reader, dinf, TAG("dref"), &dref) == 1 &&
        read_box_data(reader, dref, header, 8) && AV_RB32(header + 4) == 1 &&
        read_box(reader, dref, dref.start + 8, &reference) && reference.type == TAG("url ") &&
        read_box_data(reader, reference, header, 4) && AV_RB32(header) == 1;
}

static int find_track(M4aReader *reader, Box file, Box *moov, Box *track, Box *mdia, Box *stbl)
{
    Box box;
    if (!read_box(reader, file, 0, &box) || box.type != TAG("ftyp") ||
        find_box(reader, file, TAG("moov"), moov) != 1 ||
        find_box(reader, file, TAG("mdat"), &reader->media_data) != 1 ||
        find_box(reader, *moov, TAG("mvex"), &box) != 0)
        return 0;

    uint8_t handler[12];
    if (find_box(reader, *moov, TAG("trak"), track) != 1 ||
        find_box(reader, *track, TAG("mdia"), mdia) != 1 ||
        find_box(reader, *mdia, TAG("hdlr"), &box) != 1 ||
        !read_box_data(reader, box, handler, sizeof(handler)) || AV_RB32(handler + 8) != TAG("soun"))
        return 0;

    Box minf;
    return find_box(reader, *mdia, TAG("minf"), &minf) == 1 &&
        find_box(reader, minf, TAG("stbl"), stbl) == 1 && uses_local_media_data(reader, minf);
}

M4aReader *m4a_open(const char *path, AVCodecContext *codec)
{
    M4aReader *reader = av_mallocz(sizeof(*reader));
    if (!reader)
        return NULL;
    reader->file = fopen(path, "rb");
    struct stat info;
    if (!reader->file || fstat(fileno(reader->file), &info) < 0 || !S_ISREG(info.st_mode))
        goto unsupported;

    Box file = {0, info.st_size, 0};
    Box moov = {0}, track = {0}, mdia = {0}, stbl = {0}, stsd = {0};
    if (!find_track(reader, file, &moov, &track, &mdia, &stbl) ||
        !read_sample_tables(reader, stbl, &stsd))
        goto unsupported;
    uint8_t config[128];
    uint32_t sample_rate;
    int config_size = read_config(reader, stsd, config, &sample_rate);
    uint32_t media_scale = timescale(reader, mdia, TAG("mdhd"));
    if (!config_size || !sample_rate || media_scale != sample_rate ||
        !read_edit(reader, moov, track, media_scale))
        goto unsupported;

    codec->extradata = av_mallocz(config_size + AV_INPUT_BUFFER_PADDING_SIZE);
    if (!codec->extradata)
        goto unsupported;
    memcpy(codec->extradata, config, config_size);
    codec->extradata_size = config_size;
    codec->pkt_timebase = (AVRational){1, sample_rate};
    reader->page_number = UINT32_MAX;
    m4a_rewind(reader);
    return reader;

unsupported:
    m4a_close(reader);
    return NULL;
}

void m4a_close(M4aReader *reader)
{
    if (reader) {
        if (reader->file)
            fclose(reader->file);
        av_free(reader);
    }
}

void m4a_rewind(M4aReader *reader)
{
    reader->sample = reader->chunk = reader->run = reader->remaining_in_chunk = 0;
    reader->next_run_chunk = 1;
}

static int begin_chunk(M4aReader *reader)
{
    if (reader->chunk == reader->chunks.count)
        return 0;
    uint64_t offset = reader->chunks.offset + (uint64_t)reader->chunk * reader->chunk_width;
    // stco/co64 offsets use an array index. The stsc table numbers chunks from one.
    reader->chunk++;
    uint8_t data[12];
    if (reader->chunk == reader->next_run_chunk) {
        uint64_t run_offset = reader->runs.offset + (uint64_t)reader->run * 12;
        if (!read_at(reader, run_offset, data, 12) || AV_RB32(data) != reader->chunk ||
            AV_RB32(data + 8) != 1 || !(reader->samples_per_chunk = AV_RB32(data + 4)))
            return 0;
        reader->run++;
        reader->next_run_chunk = 0;
        if (reader->run < reader->runs.count) {
            if (!read_at(reader, run_offset + 12, data, 4))
                return 0;
            reader->next_run_chunk = AV_RB32(data);
            if (reader->next_run_chunk <= reader->chunk || reader->next_run_chunk > reader->chunks.count)
                return 0;
        }
    }

    if (!read_at(reader, offset, data, reader->chunk_width))
        return 0;
    uint64_t position = reader->chunk_width == 4 ? AV_RB32(data) : AV_RB64(data);
    if (position < reader->media_data.start || position >= reader->media_data.end ||
        (position != reader->position && fseeko(reader->file, position, SEEK_SET) != 0))
        return 0;
    reader->position = position;
    reader->remaining_in_chunk = reader->samples_per_chunk;
    return 1;
}

static uint32_t sample_size(M4aReader *reader)
{
    if (reader->fixed_size)
        return reader->fixed_size;
    uint32_t page = reader->sample / SIZE_PAGE_ENTRIES;
    if (page != reader->page_number) {
        uint32_t start = page * SIZE_PAGE_ENTRIES;
        uint32_t count = reader->sizes.count - start;
        if (count > SIZE_PAGE_ENTRIES)
            count = SIZE_PAGE_ENTRIES;
        if (!read_at(reader, reader->sizes.offset + (uint64_t)start * 4, reader->size_page, count * 4))
            return 0;
        reader->page_number = page;
    }
    return AV_RB32(reader->size_page + (reader->sample % SIZE_PAGE_ENTRIES) * 4);
}

int m4a_read(M4aReader *reader, AVPacket *packet)
{
    if (reader->sample == reader->sizes.count)
        return AVERROR_EOF;
    if (reader->remaining_in_chunk == 0 && !begin_chunk(reader))
        return AVERROR_INVALIDDATA;
    uint32_t size = sample_size(reader);
    if (!size || size > 65536 || size > reader->media_data.end - reader->position)
        return AVERROR_INVALIDDATA;

    int result = av_new_packet(packet, size);
    if (result < 0)
        return result;
    if (fread(packet->data, 1, size, reader->file) != size) {
        av_packet_unref(packet);
        return AVERROR_INVALIDDATA;
    }
    if (!reader->sample && reader->priming) {
        uint8_t *skip = av_packet_new_side_data(packet, AV_PKT_DATA_SKIP_SAMPLES, 10);
        if (!skip) {
            av_packet_unref(packet);
            return AVERROR(ENOMEM);
        }
        memset(skip, 0, 10);
        AV_WL32(skip, reader->priming);
    }
    packet->pts = packet->dts = (int64_t)reader->sample * AAC_FRAME_SAMPLES - reader->priming;
    packet->duration = reader->sample + 1 == reader->sizes.count ? reader->last_duration : AAC_FRAME_SAMPLES;
    packet->flags = AV_PKT_FLAG_KEY;
    reader->sample++;
    reader->position += size;
    reader->remaining_in_chunk--;
    return 0;
}
