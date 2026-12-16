SHELL := /bin/bash
PYTHON := python3

ELFS := work/dmremove work/dmctl work/payload_tool work/flash_folder
TARGET_IMG := TWRP-lpfix.img
BASE_IMG := TWRP.img

.PHONY: all binaries build verify clean help

all: binaries

help:
	@echo "Targets:"
	@echo "  make binaries  - Compile static AArch64 tools (dmremove, dmctl, payload_tool)"
	@echo "  make build     - Compile tools + repack $(TARGET_IMG) from $(BASE_IMG)"
	@echo "  make verify    - Run verify_img.py and verify_sha.sh against $(TARGET_IMG)"
	@echo "  make clean     - Remove built ELFs and temporary object files"

binaries: $(ELFS)

work/dmremove: device/xiaomi/camellia/tools/dmremove.c work/src/build_dmremove.py
	$(PYTHON) work/src/build_dmremove.py --src $< --out $@

work/dmctl: device/xiaomi/camellia/tools/dmctl.c work/src/build_dmremove.py
	$(PYTHON) work/src/build_dmremove.py --src $< --out $@

work/payload_tool: device/xiaomi/camellia/tools/payload_tool.c work/src/build_payload_tool.py
	$(PYTHON) work/src/build_payload_tool.py $< $@

work/flash_folder: device/xiaomi/camellia/tools/flash_folder.c work/src/build_payload_tool.py
	$(PYTHON) work/src/build_payload_tool.py $< $@

build: binaries
	@test -f "$(BASE_IMG)" || { echo "Missing $(BASE_IMG) base recovery image"; exit 1; }
	$(PYTHON) work/repack_twrp.py --lpfix

verify:
	@test -f "$(TARGET_IMG)" || { echo "Missing $(TARGET_IMG); run 'make build' first"; exit 1; }
	$(PYTHON) work/verify_img.py "$(TARGET_IMG)" "$(BASE_IMG)"
	bash work/verify_sha.sh "$(TARGET_IMG)"

clean:
	rm -f $(ELFS) work/*.o work/src/*.o
