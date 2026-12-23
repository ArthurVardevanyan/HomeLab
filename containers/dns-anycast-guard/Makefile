TAG ?= $(shell date -u +%Y.%m.%d.%H%M%S)
EXPIRE ?= 26w
WORKSPACE_RESULTS_PATH ?= /tmp/image
IMG ?= registry.arthurvardevanyan.com/homelab/dns-anycast-guard:$(TAG)
export KO_DOCKER_REPO=$(shell echo $(IMG) | cut -d: -f1)
# Use Red Hat's lightweight static image as the ko base (client-go and miekg/dns
# are pure Go, so CGO_ENABLED=0 static linking works).
# Check latest: skopeo inspect --raw docker://registry.access.redhat.com/hi/static:latest | skopeo manifest-digest /dev/stdin
export KO_DEFAULTBASEIMAGE=registry.access.redhat.com/hi/static@sha256:4c1752f4eabb162d15e26f84909725a3ef516f5753211fcb6ad7d76e6fd519e5
export GOFLAGS=-buildvcs=false

.PHONY: build
build:
	go build ./cmd/dns-anycast-guard

.PHONY: vet
vet:
	go vet ./...

.PHONY: ko-build
ko-build:
	ko build ./cmd/dns-anycast-guard --bare --sbom none \
	  --image-label quay.expires-after="${EXPIRE}" --tags "${TAG}"

.PHONY: ko-build-pipeline
ko-build-pipeline:
	ko build ./cmd/dns-anycast-guard --bare --sbom none \
	  --image-label quay.expires-after="${EXPIRE}" --tags "${TAG}"