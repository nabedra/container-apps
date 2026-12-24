#!/bin/sh
# Runs inside a machine container (copied to /tmp/c217-rec.sh by check.py): the runtime's create log.
# One JSON line per container the machine's own Docker creates, written when the create event arrives:
#   {"t": epoch seconds, "c": {id, name, image_id, cfg_image, cmd, entrypoint, env, alloc}}
# image_id is the image the container uses, cfg_image the reference it was created from, alloc the
# `nca.alloc` label (app/pod/attempt). check.py keeps only the C217_ variables of env.
echo $$ > /tmp/c217-rec.pid
: > /tmp/c217-create.log
docker events --filter type=container --filter event=create --format '{{.Actor.ID}}' | while read -r id; do
  t=$(date +%s.%N)
  row=$(docker inspect --format '{"id":"{{.Id}}","name":{{json .Name}},"image_id":"{{.Image}}","cfg_image":{{json .Config.Image}},"cmd":{{json .Config.Cmd}},"entrypoint":{{json .Config.Entrypoint}},"env":{{json .Config.Env}},"alloc":{{json (index .Config.Labels "nca.alloc")}}}' "$id" 2>/dev/null) || row="{\"id\":\"$id\",\"error\":\"inspect failed\"}"
  printf '{"t":%s,"c":%s}\n' "$t" "$row" >> /tmp/c217-create.log
done
