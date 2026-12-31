PKG_CONFIG ?= pkg-config
FFMPEG_LIBS = libavformat libavcodec libavutil libswresample
CFLAGS ?= -O2

# 可选频谱只依赖 CAVA 的核心库，未安装时仍可编译原生播放器。
ifneq ($(shell $(PKG_CONFIG) --exists libcava && echo yes),)
CAVA_CFLAGS = -DHAVE_CAVA $(shell $(PKG_CONFIG) --cflags libcava)
CAVA_LIBS = $(shell $(PKG_CONFIG) --libs libcava)
endif

UNAME_S := $(shell uname -s)
ifeq ($(UNAME_S),Darwin)
AUDIO_SRC = native/output_coreaudio.c
AUDIO_CFLAGS = -pthread
AUDIO_LIBS =
AUDIO_LDFLAGS = -framework AudioToolbox -framework CoreFoundation
else
AUDIO_SRC = native/output_pulse.c
AUDIO_CFLAGS =
AUDIO_LIBS = libpulse-simple
AUDIO_LDFLAGS =
endif

.PHONY: c-player c-mpris test-native
c-player: build/wnoise-player

c-mpris: build/wnoise-mpris

build/wnoise-mpris: native/mpris.c Makefile
	mkdir -p $(@D)
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra \
		$$($(PKG_CONFIG) --cflags libsystemd) $< $(LDFLAGS) \
		$$($(PKG_CONFIG) --libs libsystemd) -lm -o $@

test-native: c-player build/wnoise-player-m4a-test
	python -m unittest discover -s tests -p test_native_player.py

# The test player must fail if the AAC fixture ever falls back to FFmpeg demuxing.
build/wnoise-player-m4a-test: TEST_CPPFLAGS = -Davformat_open_input=wnoise_test_reject_demux
build/wnoise-player-m4a-test: tests/reject_ffmpeg_demux.c

build/wnoise-player build/wnoise-player-m4a-test: Makefile native/player.c native/decoder.c native/m4a.c native/output.h native/decoder.h native/m4a.h $(AUDIO_SRC)
	mkdir -p $(@D)
	$(CC) $(CPPFLAGS) $(TEST_CPPFLAGS) $(CFLAGS) $(AUDIO_CFLAGS) $(CAVA_CFLAGS) -std=c11 -Wall -Wextra \
		$$($(PKG_CONFIG) --cflags $(FFMPEG_LIBS) $(AUDIO_LIBS)) $(filter %.c,$^) \
		$(LDFLAGS) $$($(PKG_CONFIG) --libs $(FFMPEG_LIBS) $(AUDIO_LIBS)) $(CAVA_LIBS) $(AUDIO_LDFLAGS) -o $@
