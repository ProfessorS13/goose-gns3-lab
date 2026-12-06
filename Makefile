.PHONY: test verify build check-image install-background-binary
IMAGE := goose-device:$(shell cat VERSION)
test:
	python3 -m unittest discover -s tests -v
verify:
	python3 tools/verify_generated.py configs/project.json generated/base
	python3 tools/verify_generated.py configs/project-multipub.json generated/multipub
build:
	docker build -t $(IMAGE) .
check-image:
	sh scripts/check-image.sh $(IMAGE)
runtime/goose-bg-source: tools/goose_bg_source.c
	mkdir -p $(@D)
	@set -e; temp=$$(mktemp "$(@D)/.bg-source.XXXXXX"); trap 'rm -f "$$temp"' EXIT; \
	$(CC) -x c -std=c11 -O2 -Wall -Wextra -Werror -o "$$temp" - < "$<"; chmod 0555 "$$temp"; mv -f "$$temp" $@

install-background-binary: runtime/goose-bg-source
	python3 -B scripts/install_background_binary.py

tools/closed-pair-copy: tools/nps_closed_pair_copy.c
	@set -e; temp=$$(mktemp "$(@D)/.closed-pair-copy.XXXXXX"); trap 'rm -f "$$temp"' EXIT; \
	$(CC) -std=c11 -O2 -Wall -Wextra -Werror -pthread $< -o "$$temp"; chmod 0555 "$$temp"; mv -f "$$temp" $@
