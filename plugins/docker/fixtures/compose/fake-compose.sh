#!/bin/sh
# A fake `docker compose` CLI for the tests of the Docker plugin (POSIX sh, no dependencies).
#
# It appends every call to the file named by FAKE_COMPOSE_LOG, as blocks:
#   --- call
#   cwd=<working directory>
#   arg=<argument>          (one line per argument, in order)
#   env.<NAME>=<value>      (NO_COLOR, COMPOSE_INTERACTIVE_NO_CLI, COMPOSE_MENU, DOCKER_HOST, DOCKER_CONTEXT,
#                            COMPOSE_FILE, TEST_LISTED, TEST_SECRET, HOME, PATH)
# then behaves by the sub-command and by the project name (the value of -p or --project-name=):
#   version               prints v5.7.1
#   config                exit 0, or exit 1 with a message on stderr when the file (-f) contains INVALID. With
#                         `--format json` it prints the line after `# fake-config: ` of the file (`@CWD@` replaced by the
#                         working folder: how a compose file resolves a relative bind source), or, without such a line,
#                         {"name":"<project>","services":{}}. With `--no-env-resolution` too (the paths form: env_file,
#                         label_file and build.dockerfile kept as paths) it prints the line after `# fake-paths: ` when the
#                         file has one, else the same as without the flag
#   up                    records the mode and the content (one line) of the file it was given (-f / --file=) as
#                         `up-file-mode=` and `up-file-content=` in the log, then behaves by the project:
#                         project fail-*  : output, then "Error: boom" on stderr, exit 1
#                         project slow-*  : sleeps 30 s (the plugin kills it at its time limit)
#                         project ansi-*  : coloured output and a line of 3000 characters
#                         project many-*  : 250 lines
#                         otherwise       : three lines, exit 0
#   down                  project fail-*  : exit 2; slow-* : sleeps 30 s; otherwise exit 0 and, when
#                         FAKE_COMPOSE_DOWN_MARKER is set, writes the project name to that file (the fake engine
#                         then no longer lists the containers and networks of the project)
LOG="${FAKE_COMPOSE_LOG:-/dev/null}"
{
  echo "--- call"
  echo "cwd=$(pwd)"
  for a in "$@"; do echo "arg=$a"; done
  echo "env.NO_COLOR=$NO_COLOR"
  echo "env.COMPOSE_INTERACTIVE_NO_CLI=$COMPOSE_INTERACTIVE_NO_CLI"
  echo "env.COMPOSE_MENU=$COMPOSE_MENU"
  echo "env.DOCKER_HOST=$DOCKER_HOST"
  echo "env.DOCKER_CONTEXT=$DOCKER_CONTEXT"
  echo "env.COMPOSE_FILE=$COMPOSE_FILE"
  echo "env.TEST_LISTED=$TEST_LISTED"
  echo "env.TEST_SECRET=$TEST_SECRET"
  echo "env.HOME=$HOME"
  echo "env.PATH=$PATH"
} >> "$LOG"

project=""; file=""; sub=""; prev=""; json=0; noenv=0
for a in "$@"; do
  case "$prev" in
    -p) project="$a" ;;
    -f) file="$a" ;;
  esac
  case "$a" in
    --project-name=*) project="${a#--project-name=}" ;;
    --file=*) file="${a#--file=}" ;;
  esac
  case "$a" in
    version|config|up|down) [ -z "$sub" ] && sub="$a" ;;
  esac
  [ "$prev" = "--format" ] && [ "$a" = "json" ] && json=1
  [ "$a" = "--no-env-resolution" ] && noenv=1
  prev="$a"
done

case "$sub" in
  version) echo "v5.7.1" ;;
  config)
    if [ -n "$file" ] && grep -q INVALID "$file" 2>/dev/null; then
      echo "services.web.image must be a string: INVALID" >&2
      exit 1
    fi
    if [ "$json" = 1 ]; then
      line=""
      [ "$noenv" = 1 ] && line=$(sed -n 's/^# fake-paths: //p' "$file" 2>/dev/null | head -1)
      [ -z "$line" ] && line=$(sed -n 's/^# fake-config: //p' "$file" 2>/dev/null | head -1)
      if [ -n "$line" ]; then printf '%s\n' "$line" | sed "s#@CWD@#$(pwd)#g"; else printf '{"name":"%s","services":{}}\n' "$project"; fi
    fi
    exit 0 ;;
  up)
    if [ -n "$file" ]; then
      { echo "up-file-mode=$(ls -ln "$file" 2>/dev/null | cut -c1-10)"; echo "up-file-content=$(tr '\n' ' ' < "$file" 2>/dev/null)"; } >> "$LOG"
    fi
    case "$project" in
      slow-*) sleep 30 ;;
      fail-*) echo " Container $project-web  Creating"; echo "Error: boom" >&2; exit 1 ;;
      ansi-*)
        printf '\033[32m Container %s-web  Created\033[0m\n' "$project"
        printf 'x%.0s' $(seq 1 3000); echo
        echo " Container $project-web  Started" ;;
      many-*) i=1; while [ $i -le 250 ]; do echo "line $i"; i=$((i+1)); done ;;
      *) echo " Container $project-web  Creating"; echo " Container $project-web  Created"; echo " Container $project-web  Started" ;;
    esac ;;
  down)
    case "$project" in
      slow-*) sleep 30 ;;
      fail-*) echo "down failed" >&2; exit 2 ;;
      *)
        [ -n "$FAKE_COMPOSE_DOWN_MARKER" ] && echo "$project" > "$FAKE_COMPOSE_DOWN_MARKER"
        echo " Container $project-web  Removed" ;;
    esac ;;
esac
exit 0
