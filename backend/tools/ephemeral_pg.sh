#!/usr/bin/env bash
# Throwaway Postgres for the test suite.
#   ephemeral_pg.sh start [DIR]  -> prints the URL on stdout, the data dir on stderr
#   ephemeral_pg.sh stop DIR     -> stops the server and removes DIR (safe to repeat)
set -euo pipefail

bindir() {
  local d
  if command -v pg_config >/dev/null 2>&1 && d=$(pg_config --bindir 2>/dev/null) && [ -x "$d/initdb" ]; then
    echo "$d"
    return
  fi
  d=$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -n 1 || true)
  [ -n "$d" ] && [ -x "$d/initdb" ] || { echo "no postgres bindir found" >&2; exit 1; }
  echo "$d"
}

free_port() {
  python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'
}

cmd=${1:-}
case "$cmd" in
  start)
    bin=$(bindir)
    dir=${2:-$(mktemp -d)}
    mkdir -p "$dir"
    dir=$(cd "$dir" && pwd)
    "$bin/initdb" -D "$dir/data" -U fubala --auth=trust -E UTF8 >/dev/null
    port=$(free_port)
    "$bin/pg_ctl" start -D "$dir/data" -w -t 30 -l "$dir/postgres.log" \
      -o "-c max_connections=500 -c listen_addresses=127.0.0.1 -p $port -k $dir" >/dev/null
    ready=0
    for _ in $(seq 60); do
      if "$bin/pg_isready" -q -h 127.0.0.1 -p "$port"; then ready=1; break; fi
      sleep 0.5
    done
    if [ "$ready" != 1 ]; then
      echo "postgres did not become ready" >&2
      "$bin/pg_ctl" stop -D "$dir/data" -m immediate >/dev/null 2>&1 || true
      exit 1
    fi
    echo "$dir" >&2
    echo "postgresql://fubala@127.0.0.1:$port/postgres"
    ;;
  stop)
    dir=${2:?usage: ephemeral_pg.sh stop DIR}
    if [ -d "$dir/data" ]; then
      "$(bindir)/pg_ctl" stop -D "$dir/data" -m immediate >/dev/null 2>&1 || true
    fi
    rm -rf "$dir"
    ;;
  *)
    echo "usage: $0 start [DIR] | stop DIR" >&2
    exit 2
    ;;
esac
