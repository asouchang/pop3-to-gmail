#!/usr/bin/env bash

exec podman run --rm -i -v "$(pwd):/app:z" -w /app "$@"
