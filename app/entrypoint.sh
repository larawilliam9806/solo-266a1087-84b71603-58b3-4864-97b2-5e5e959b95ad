#!/bin/sh
set -eu

APP_DIR="${APP_DIR:-/app}"
DEMO_MOUNTPOINT="${DEMO_MOUNTPOINT:-/var/log/demo}"
DEMO_LOG_PATH="${DEMO_LOG_PATH:-${DEMO_MOUNTPOINT}/shared-deleted.log}"
DEMO_SIZE_MB="${DEMO_SIZE_MB:-64}"
READY_DIR="${DEMO_READY_DIR:-/tmp/demo-ready}"
RESERVATION_VOLUME="${RESERVATION_VOLUME:-$DEMO_MOUNTPOINT}"
RESERVATION_DIR="${RESERVATION_DIR:-.emergency-reserve}"

export RESERVATION_VOLUME RESERVATION_DIR

mkdir -p "$DEMO_MOUNTPOINT" "$READY_DIR"
rm -f "$READY_DIR"/holder-*.json "$DEMO_LOG_PATH"

python "$APP_DIR/setup_demo.py" --path "$DEMO_LOG_PATH" --size-mb "$DEMO_SIZE_MB"

python "$APP_DIR/demo_holder.py" \
  --path "$DEMO_LOG_PATH" \
  --name shared-writer-1 \
  --ready-file "$READY_DIR/holder-1.json" &
DEMO_HOLDER_1_PID=$!

python "$APP_DIR/demo_holder.py" \
  --path "$DEMO_LOG_PATH" \
  --name shared-writer-2 \
  --ready-file "$READY_DIR/holder-2.json" &
DEMO_HOLDER_2_PID=$!

i=0
while [ ! -s "$READY_DIR/holder-1.json" ] || [ ! -s "$READY_DIR/holder-2.json" ]; do
  i=$((i + 1))
  if [ "$i" -gt 200 ]; then
    echo "timed out waiting for demo holders to open $DEMO_LOG_PATH" >&2
    kill "$DEMO_HOLDER_1_PID" "$DEMO_HOLDER_2_PID" 2>/dev/null || true
    exit 1
  fi
  sleep 0.1
done

kill -0 "$DEMO_HOLDER_1_PID"
kill -0 "$DEMO_HOLDER_2_PID"

# Both processes now reference the same device:inode.  Unlink the namespace
# entry while keeping both FDs open, reproducing "deleted log but no space".
rm -f "$DEMO_LOG_PATH"

export DEMO_MOUNTPOINT DEMO_LOG_PATH DEMO_SIZE_MB
export DEMO_HOLDER_1_PID DEMO_HOLDER_2_PID

# Dedicated emergency reservation directory on the log volume.  The service
# creates it lazily too, but doing it here makes the volume layout explicit.
mkdir -p "$RESERVATION_VOLUME/$RESERVATION_DIR"

echo "Demo deleted log: $DEMO_LOG_PATH"
echo "Demo holder PIDs: $DEMO_HOLDER_1_PID $DEMO_HOLDER_2_PID"
echo "Demo mountpoint: $DEMO_MOUNTPOINT"

exec "$@"
