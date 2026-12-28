PKG_CONFIG ?= pkg-config
AUDIO_LIBS = libavformat libavcodec libavutil libswresample libpulse-simple
CFLAGS ?= -O2

.PHONY: c-player
c-player: build/wnoise-player

build/wnoise-player: native/player.c native/decoder.c native/m4a.c native/decoder.h native/m4a.h
	mkdir -p $(@D)
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra \
		$$($(PKG_CONFIG) --cflags $(AUDIO_LIBS)) $(filter %.c,$^) \
		$(LDFLAGS) $$($(PKG_CONFIG) --libs $(AUDIO_LIBS)) -o $@
