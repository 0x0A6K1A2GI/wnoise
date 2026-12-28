PKG_CONFIG ?= pkg-config
AUDIO_LIBS = libavformat libavcodec libavutil libswresample libpulse-simple
CFLAGS ?= -O2

.PHONY: c-player
c-player: build/wnoise-player

build/wnoise-player: native/player.c native/decoder.c native/decoder.h
	mkdir -p $(@D)
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra \
		$$($(PKG_CONFIG) --cflags $(AUDIO_LIBS)) native/player.c native/decoder.c \
		$(LDFLAGS) $$($(PKG_CONFIG) --libs $(AUDIO_LIBS)) -o $@
