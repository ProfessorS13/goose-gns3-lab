.PHONY: test verify build check-image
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
