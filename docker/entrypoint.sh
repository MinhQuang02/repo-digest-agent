#!/bin/sh
# `docker run IMAGE <command>`: an operator command (print-compose, print-env,
# check-config, set-config KEY, ...) runs repo-digest-manage; anything else, such as the
# services' commands in compose.yaml, runs as given.
set -e
case "${1:-help}" in
  help | -h | --help)
    exec repo-digest-manage --help
    ;;
  print-compose | print-env | set-config | unset-config | list-config | check-config | \
    apply-env-config | ensure-api-role | ensure-chat-role | ensure-readonly-role | run-digest)
    exec repo-digest-manage "$@"
    ;;
esac
exec "$@"
