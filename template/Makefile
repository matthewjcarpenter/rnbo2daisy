# From https://github.com/Cycling74/rnbo.example.daisy (MIT, see LICENSE here).
TARGET = RNBO

C_SOURCES = 3rdparty/tlsf/tlsf.c
CPP_SOURCES = RNBO.cpp 

LIBDAISY_DIR = 3rdparty/libDaisy

APP_TYPE = BOOT_SRAM

SYSTEM_FILES_DIR = $(LIBDAISY_DIR)/core
include $(SYSTEM_FILES_DIR)/Makefile

INC_DIR = export/common/
CFLAGS += -I$(INC_DIR)

TLSF_INC_DIR = 3rdparty/tlsf/
CFLAGS += -I$(TLSF_INC_DIR)
