#!/bin/sh
# Run the ctx that is installed on this machine, for a host plugin.
#
#   ctx.sh hook <host> <stage>   one hook event, JSON on stdin and stdout
#   ctx.sh mcp                   the bounded MCP server on stdio
#
# The plugin holds no copy of ctx. This finds it: $CTX_BIN, then PATH, then
# ~/.local/bin (uv, pipx, pip --user). A ctx inside the repository being worked
# on is never run, because it would be that repository's own code. Without ctx
# every hook lets the host go on unchanged, and the session start says so.
set -u

mode=${1:-}
host=${2:-}
stage=${3:-}
work=$PWD
payload=

if [ "$mode" = hook ] && [ "$host" = antigravity ]; then
    # Antigravity runs plugin hooks in the plugin's directory; the workspace is in the payload.
    payload=$(cat)
    work=$(printf '%s' "$payload" | sed -n 's/.*"cwd"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1)
fi

# The outermost directory with .git at or above the work directory, below HOME.
top=
dir=$work
while [ -n "$dir" ] && [ "$dir" != / ] && [ "$dir" != "${HOME:-/}" ]; do
    [ -e "$dir/.git" ] && top=$dir
    case $dir in */*) dir=${dir%/*} ;; *) dir= ;; esac
done
[ -n "$top" ] || top=$work
[ "$top" != "${HOME:-/}" ] || top=

usable() {
    [ -f "$1" ] && [ -x "$1" ] || return 1
    [ -n "$top" ] || return 0
    case $1 in "$top"/*) return 1 ;; esac
    return 0
}

find_ctx() {
    case ${CTX_BIN:-} in
        /*) [ -x "$CTX_BIN" ] && { printf '%s' "$CTX_BIN"; return 0; } ;;
    esac
    rest=${PATH:-}:${HOME:-}/.local/bin
    while [ -n "$rest" ]; do
        entry=${rest%%:*}
        case $rest in *:*) rest=${rest#*:} ;; *) rest= ;; esac
        case $entry in /*) ;; *) continue ;; esac
        if usable "$entry/ctx"; then
            printf '%s' "$entry/ctx"
            return 0
        fi
    done
    return 1
}

if ctx=$(find_ctx); then
    case $mode in
        mcp) exec "$ctx" mcp --bounded-only ;;
        hook)
            # A ctx hook answers in JSON and exits 0. Any other exit is a failure (or
            # another program called ctx), and must not read as "block": that is exit 2.
            if [ "$host" = antigravity ]; then
                printf '%s' "$payload" | "$ctx" hook "$host" "$stage" --plugin || exit 1
            else
                "$ctx" hook "$host" "$stage" --plugin || exit 1
            fi
            exit 0
            ;;
    esac
    exit 2
fi

missing='The ctx-harness plugin is on, but ctx is not installed, so nothing is contained. Install it with: uv tool install ctx-harness (or: pipx install ctx-harness), then start a new session.'
if [ "$mode" = mcp ]; then
    printf '%s\n' "$missing" >&2
    exit 127
fi
case $host:$stage in
    antigravity:session-start)
        printf '{"injectSteps":[{"systemMessage":{"systemMessage":"%s"}}]}\n' "$missing" ;;
    antigravity:pre-tool-use) printf '{"decision":"allow"}\n' ;;
    *:session-start) printf '{"systemMessage":"%s"}\n' "$missing" ;;
    *) printf '{}\n' ;;
esac
exit 0
