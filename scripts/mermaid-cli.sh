#!/usr/bin/env bash

exec podman run --rm -v "$(pwd):/data:z" ghcr.io/mermaid-js/mermaid-cli/mermaid-cli -i "$@"
