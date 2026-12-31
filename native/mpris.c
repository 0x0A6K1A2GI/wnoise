#define _GNU_SOURCE

#include <errno.h>
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/socket.h>
#include <systemd/sd-bus.h>
#include <systemd/sd-event.h>
#include <unistd.h>

#define BUS_NAME "org.mpris.MediaPlayer2.wnoise"
#define OBJECT_PATH "/org/mpris/MediaPlayer2"
#define ROOT_IFACE "org.mpris.MediaPlayer2"
#define PLAYER_IFACE "org.mpris.MediaPlayer2.Player"
#define PACKET_SIZE 65536
#define MAX_VOLUME 1500

typedef struct {
    sd_bus *bus;
    int control;
    const char *status;
    double volume;
    int64_t position;
    int can_next;
    int can_previous;
    const char *track_id;
    const char *title;
    const char *album;
    const char *url;
    int64_t length;
    const char *artists;
    size_t metadata_size;
    char metadata[PACKET_SIZE];
} Media;

static int get_constant(sd_bus *bus, const char *path, const char *interface, const char *property,
                        sd_bus_message *reply, void *data, sd_bus_error *error)
{
    (void)bus; (void)path; (void)interface; (void)data; (void)error;
    if (!strcmp(property, "Identity") || !strcmp(property, "DesktopEntry"))
        return sd_bus_message_append(reply, "s", "wnoise");
    if (!strcmp(property, "LoopStatus"))
        return sd_bus_message_append(reply, "s", "Track");
    if (!strcmp(property, "SupportedUriSchemes"))
        return sd_bus_message_append(reply, "as", 1, "file");
    if (!strcmp(property, "SupportedMimeTypes"))
        return sd_bus_message_append(reply, "as", 8, "audio/mp4", "audio/mpeg", "audio/flac",
                                     "audio/ogg", "audio/opus", "audio/wav", "audio/aac", "audio/webm");
    if (!strcmp(property, "CanRaise") || !strcmp(property, "HasTrackList") ||
        !strcmp(property, "CanSeek") || !strcmp(property, "Shuffle"))
        return sd_bus_message_append(reply, "b", 0);
    if (!strcmp(property, "Rate") || !strcmp(property, "MinimumRate") || !strcmp(property, "MaximumRate"))
        return sd_bus_message_append(reply, "d", 1.0);
    return sd_bus_message_append(reply, "b", 1);
}

static int get_metadata(sd_bus *bus, const char *path, const char *interface, const char *property,
                        sd_bus_message *reply, void *data, sd_bus_error *error)
{
    (void)bus; (void)path; (void)interface; (void)property; (void)error;
    Media *media = data;
    int r = sd_bus_message_open_container(reply, 'a', "{sv}");
    if (r >= 0)
        r = sd_bus_message_append(reply, "{sv}{sv}", "mpris:trackid", "o", media->track_id,
                                  "xesam:title", "s", media->title);
    if (r >= 0 && *media->album)
        r = sd_bus_message_append(reply, "{sv}", "xesam:album", "s", media->album);
    if (r >= 0 && *media->url)
        r = sd_bus_message_append(reply, "{sv}", "xesam:url", "s", media->url);
    if (r >= 0 && media->length > 0)
        r = sd_bus_message_append(reply, "{sv}", "mpris:length", "x", media->length);
    if (r >= 0)
        r = sd_bus_message_open_container(reply, 'e', "sv");
    if (r >= 0)
        r = sd_bus_message_append(reply, "s", "xesam:artist");
    if (r >= 0)
        r = sd_bus_message_open_container(reply, 'v', "as");
    if (r >= 0)
        r = sd_bus_message_open_container(reply, 'a', "s");
    for (const char *artist = media->artists; r >= 0 && artist < media->metadata + media->metadata_size;
         artist += strlen(artist) + 1)
        r = sd_bus_message_append(reply, "s", artist);
    for (int i = 0; r >= 0 && i < 4; i++)
        r = sd_bus_message_close_container(reply);
    return r;
}

static int send_command(Media *media, const char *command)
{
    if (send(media->control, command, strlen(command), MSG_DONTWAIT | MSG_NOSIGNAL) < 0)
        return -errno;
    return 0;
}

static int handle_method(sd_bus_message *call, void *data, sd_bus_error *error)
{
    (void)error;
    const char *method = sd_bus_message_get_member(call);
    int r = strcmp(method, "Raise") ? send_command(data, method) : 0;
    return r < 0 ? r : sd_bus_reply_method_return(call, "");
}

static int get_volume(sd_bus *bus, const char *path, const char *interface, const char *property,
                      sd_bus_message *reply, void *data, sd_bus_error *error)
{
    (void)bus; (void)path; (void)interface; (void)property; (void)error;
    Media *media = data;
    return sd_bus_message_append(reply, "d", media->volume);
}

static int set_volume(sd_bus *bus, const char *path, const char *interface, const char *property,
                      sd_bus_message *value, void *data, sd_bus_error *error)
{
    (void)bus; (void)path; (void)interface; (void)property; (void)error;
    double volume = 0;
    int r = sd_bus_message_read(value, "d", &volume);
    if (r < 0)
        return r;
    int scaled = (int)(fmax(0, fmin(MAX_VOLUME, volume * 1000)) + 0.5);
    char command[32];
    // 由 Python 应用播放器音量。下一次状态更新才发布实际生效的值。
    snprintf(command, sizeof(command), "Volume %d", scaled);
    return send_command(data, command);
}

#define METHOD(name) SD_BUS_METHOD(name, "", "", handle_method, SD_BUS_VTABLE_UNPRIVILEGED)
#define CONSTANT(name, type) SD_BUS_PROPERTY(name, type, get_constant, 0, SD_BUS_VTABLE_PROPERTY_CONST)
#define PROPERTY(name, type, field, flags) SD_BUS_PROPERTY(name, type, NULL, offsetof(Media, field), flags)
#define CHANGING SD_BUS_VTABLE_PROPERTY_EMITS_CHANGE

static const sd_bus_vtable root_vtable[] = {
    SD_BUS_VTABLE_START(0),
    METHOD("Raise"), METHOD("Quit"),
    CONSTANT("CanQuit", "b"), CONSTANT("CanRaise", "b"), CONSTANT("HasTrackList", "b"),
    CONSTANT("Identity", "s"), CONSTANT("DesktopEntry", "s"),
    CONSTANT("SupportedUriSchemes", "as"), CONSTANT("SupportedMimeTypes", "as"),
    SD_BUS_VTABLE_END,
};

static const sd_bus_vtable player_vtable[] = {
    SD_BUS_VTABLE_START(0),
    METHOD("Next"), METHOD("Previous"), METHOD("Pause"), METHOD("PlayPause"), METHOD("Stop"), METHOD("Play"),
    SD_BUS_SIGNAL("Seeked", "x", 0),
    PROPERTY("PlaybackStatus", "s", status, CHANGING),
    CONSTANT("LoopStatus", "s"), CONSTANT("Rate", "d"), CONSTANT("Shuffle", "b"),
    SD_BUS_PROPERTY("Metadata", "a{sv}", get_metadata, 0, CHANGING),
    SD_BUS_WRITABLE_PROPERTY("Volume", "d", get_volume, set_volume, 0,
                             CHANGING | SD_BUS_VTABLE_UNPRIVILEGED),
    PROPERTY("Position", "x", position, 0),
    CONSTANT("MinimumRate", "d"), CONSTANT("MaximumRate", "d"),
    PROPERTY("CanGoNext", "b", can_next, CHANGING),
    PROPERTY("CanGoPrevious", "b", can_previous, CHANGING),
    CONSTANT("CanPlay", "b"), CONSTANT("CanPause", "b"), CONSTANT("CanSeek", "b"), CONSTANT("CanControl", "b"),
    SD_BUS_VTABLE_END,
};

static void update_state(Media *media, char *packet, size_t size)
{
    // 数据报内的字段用 NUL 分隔，曲名中的换行和标点原样保留。
    // 末尾是可变数量的艺术家姓名，前 11 个字段与 NativeMediaService.update 对应。
    char *field[11];
    char *cursor = packet;
    const char *end = packet + size;
    for (size_t i = 0; i < sizeof(field) / sizeof(field[0]); i++) {
        if (cursor == end)
            return;
        field[i] = cursor;
        cursor += strlen(cursor) + 1;
    }
    const char *status = !strcmp(field[1], "Paused") ? "Paused" : "Playing";
    double volume = strtol(field[2], NULL, 10) / 1000.0;
    int can_next = *field[4] == '1';
    int can_previous = *field[5] == '1';
    char *changed[6] = {0};
    int count = 0;
    if (strcmp(media->status, status))
        changed[count++] = "PlaybackStatus";
    if (media->volume != volume)
        changed[count++] = "Volume";
    if (media->can_next != can_next)
        changed[count++] = "CanGoNext";
    if (media->can_previous != can_previous)
        changed[count++] = "CanGoPrevious";
    media->status = status;
    media->volume = volume;
    media->position = strtoll(field[3], NULL, 10);
    media->can_next = can_next;
    media->can_previous = can_previous;

    size_t metadata_size = end - field[6];
    if (media->metadata_size != metadata_size || memcmp(media->metadata, field[6], metadata_size)) {
        memcpy(media->metadata, field[6], metadata_size);
        media->metadata_size = metadata_size;
        media->track_id = media->metadata;
        media->title = media->metadata + (field[7] - field[6]);
        media->album = media->metadata + (field[8] - field[6]);
        media->url = media->metadata + (field[9] - field[6]);
        media->length = strtoll(field[10], NULL, 10);
        media->artists = media->metadata + (cursor - field[6]);
        changed[count++] = "Metadata";
    }
    if (count)
        sd_bus_emit_properties_changed_strv(media->bus, OBJECT_PATH, PLAYER_IFACE, changed);
}

static int receive_state(sd_event_source *source, int fd, uint32_t events, void *data)
{
    (void)events;
    Media *media = data;
    char packet[PACKET_SIZE];
    ssize_t size = recv(fd, packet, sizeof(packet), MSG_TRUNC);
    if (size <= 0)
        return sd_event_exit(sd_event_source_get_event(source), 0);
    if (size > (ssize_t)sizeof(packet) || packet[size - 1])
        return 0;
    if (!strcmp(packet, "state"))
        update_state(media, packet, size);
    else if (size > 7 && !strcmp(packet, "seeked"))
        sd_bus_emit_signal(media->bus, OBJECT_PATH, PLAYER_IFACE, "Seeked", "x", (int64_t)strtoll(packet + 7, NULL, 10));
    return 0;
}

int main(int argc, char **argv)
{
    if (argc != 2)
        return EXIT_FAILURE;
    Media media = {
        .control = atoi(argv[1]), .status = "Playing", .volume = 0.8,
        .track_id = "/org/wnoise/track/0", .title = "", .album = "", .url = "",
    };
    media.artists = media.metadata;
    sd_event *event = NULL;
    int r = sd_event_new(&event);
    if (r >= 0)
        r = sd_bus_open_user(&media.bus);
    if (r >= 0)
        r = sd_bus_add_object_vtable(media.bus, NULL, OBJECT_PATH, ROOT_IFACE, root_vtable, &media);
    if (r >= 0)
        r = sd_bus_add_object_vtable(media.bus, NULL, OBJECT_PATH, PLAYER_IFACE, player_vtable, &media);
    if (r >= 0)
        r = sd_bus_attach_event(media.bus, event, 0);
    // 同一个事件循环处理媒体总线、播放状态和父进程断开。
    if (r >= 0)
        r = sd_event_add_io(event, NULL, media.control, EPOLLIN, receive_state, &media);
    if (r >= 0)
        r = sd_bus_request_name(media.bus, BUS_NAME, 0);
    if (r >= 0)
        r = send_command(&media, "wnoise-mpris-1");
    if (r >= 0)
        r = sd_event_loop(event);
    sd_bus_flush_close_unref(media.bus);
    sd_event_unref(event);
    return r < 0 ? EXIT_FAILURE : EXIT_SUCCESS;
}
