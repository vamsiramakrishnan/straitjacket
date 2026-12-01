#!/usr/bin/env sh
# Straitjacket (ctx-harness) portable one-line installer.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/scripts/install.sh | sh
#   sh scripts/install.sh [--version VER] [--extra EXTRA|none] [--no-setup] [--no-tools] [--dry-run]
set -eu

CTX_VERSION="${CTX_VERSION:-}"
CTX_EXTRA="${CTX_EXTRA:-full}"
DO_SETUP=1
DO_TOOLS=1
DRY_RUN=0

usage() {
    printf '%s\n' \
        'Usage: install.sh [OPTIONS]' \
        '' \
        'Install straitjacket (ctx-harness), wire global agent hooks/MCP/statusline,' \
        'and install companion code-intelligence tools.' \
        '' \
        'Options:' \
        '  --version VER    Pin ctx-harness version (also honors CTX_VERSION)' \
        '  --extra EXTRA    Optional dependency extra (default: full; use '\''none'\'' for minimal)' \
        '  --no-setup       Skip `ctx setup --global`' \
        '  --no-tools       Skip `ctx tools install --auto`' \
        '  --dry-run        Print commands that would run without executing them' \
        '  -h, --help       Show this help and exit' \
        '' \
        'Installer priority:' \
        '  1. uv tool install --upgrade <spec>' \
        '  2. pipx install --force <spec>' \
        '  3. python3 -m pip install --user --upgrade <spec>'
}

validate_extra() {
    _val="$1"
    if [ "$_val" = "none" ]; then
        return 0
    fi
    if [ -z "$_val" ]; then
        return 1
    fi
    _rest="$_val"
    while :; do
        case "$_rest" in
            *,*)
                _item="${_rest%%,*}"
                _rest="${_rest#*,}"
                _has_more=1
                ;;
            *)
                _item="$_rest"
                _rest=""
                _has_more=0
                ;;
        esac
        case "$_item" in
            full|code|map|fast|image|scip|sem|agent|dev)
                ;;
            *)
                return 1
                ;;
        esac
        if [ "$_has_more" -eq 0 ]; then
            break
        fi
    done
    return 0
}

validate_version() {
    _ver="$1"
    case "$_ver" in
        [0123456789]*)
            ;;
        *)
            return 1
            ;;
    esac
    case "$_ver" in
        *[!0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz._+-]*)
            return 1
            ;;
    esac
    return 0
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --version)
            if [ "$#" -lt 2 ]; then
                printf 'install.sh: --version requires a value\n' >&2
                exit 2
            fi
            case "$2" in
                ""|-*)
                    printf 'install.sh: --version requires a value\n' >&2
                    exit 2
                    ;;
            esac
            CTX_VERSION="$2"
            shift 2
            ;;
        --version=*)
            CTX_VERSION="${1#*=}"
            case "$CTX_VERSION" in
                ""|-*)
                    printf 'install.sh: --version requires a value\n' >&2
                    exit 2
                    ;;
            esac
            shift
            ;;
        --extra)
            if [ "$#" -lt 2 ]; then
                printf 'install.sh: --extra requires a value\n' >&2
                exit 2
            fi
            case "$2" in
                ""|-*)
                    printf 'install.sh: --extra requires a value\n' >&2
                    exit 2
                    ;;
            esac
            CTX_EXTRA="$2"
            shift 2
            ;;
        --extra=*)
            CTX_EXTRA="${1#*=}"
            case "$CTX_EXTRA" in
                ""|-*)
                    printf 'install.sh: --extra requires a value\n' >&2
                    exit 2
                    ;;
            esac
            shift
            ;;
        --no-setup)
            DO_SETUP=0
            shift
            ;;
        --no-tools)
            DO_TOOLS=0
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            printf 'install.sh: unknown option: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if ! validate_extra "$CTX_EXTRA"; then
    printf 'install.sh: invalid --extra value: %s\n' "$CTX_EXTRA" >&2
    printf 'Valid extras: none, or comma-separated subset of full,code,map,fast,image,scip,sem,agent,dev\n' >&2
    exit 2
fi

if [ -n "$CTX_VERSION" ]; then
    if ! validate_version "$CTX_VERSION"; then
        printf 'install.sh: invalid --version value: %s\n' "$CTX_VERSION" >&2
        exit 2
    fi
fi

case "$CTX_EXTRA" in
    none)
        PKG="ctx-harness"
        ;;
    *)
        PKG="ctx-harness[${CTX_EXTRA}]"
        ;;
esac

if [ -n "$CTX_VERSION" ]; then
    SPEC="${PKG}==${CTX_VERSION}"
else
    SPEC="${PKG}"
fi

run_cmd() {
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run]'
        for arg in "$@"; do
            printf ' %s' "$arg"
        done
        printf '\n'
        return 0
    fi
    "$@"
}

if command -v uv >/dev/null 2>&1; then
    printf 'Installing %s via uv...\n' "$SPEC"
    run_cmd uv tool install --upgrade "$SPEC"
elif command -v pipx >/dev/null 2>&1; then
    printf 'Installing %s via pipx...\n' "$SPEC"
    run_cmd pipx install --force "$SPEC"
elif command -v python3 >/dev/null 2>&1; then
    printf 'Installing %s via python3 -m pip...\n' "$SPEC"
    run_cmd python3 -m pip install --user --upgrade "$SPEC"
else
    printf 'install.sh: no supported installer found (need uv, pipx, or python3 >= 3.11).\n' >&2
    printf 'Install uv from https://docs.astral.sh/uv/ or Python 3.11+, then re-run.\n' >&2
    exit 1
fi

CTX_BIN=""
if command -v ctx >/dev/null 2>&1; then
    CTX_BIN="ctx"
else
    if [ -n "${HOME:-}" ]; then
        LOCAL_BIN="${HOME}/.local/bin"
        case ":${PATH:-}:" in
            *":${LOCAL_BIN}:"*) ;;
            *)
                PATH="${LOCAL_BIN}${PATH:+:${PATH}}"
                export PATH
                ;;
        esac
    fi
    if command -v ctx >/dev/null 2>&1; then
        CTX_BIN="ctx"
    else
        printf 'Note: `ctx` is not currently on PATH. Add ~/.local/bin to your shell profile:\n'
        printf '  export PATH="%s/.local/bin:$PATH"\n' "${HOME:-\$HOME}"
        if [ "$DRY_RUN" -eq 1 ]; then
            CTX_BIN="ctx"
        fi
    fi
fi

if [ "$DO_SETUP" -eq 1 ]; then
    if [ -n "$CTX_BIN" ]; then
        run_cmd "$CTX_BIN" setup --global
    else
        printf 'Skipping `ctx setup --global` (`ctx` not yet on PATH); run it after updating PATH.\n'
    fi
fi

if [ "$DO_TOOLS" -eq 1 ]; then
    if [ -n "$CTX_BIN" ]; then
        run_cmd "$CTX_BIN" tools install --auto
    else
        printf 'Skipping `ctx tools install --auto` (`ctx` not yet on PATH); run it after updating PATH.\n'
    fi
fi

printf '\nNext steps:\n'
printf '  ctx doctor --antigravity   # verify hooks, MCP, statusline, and companion tools\n'
printf '  ctx gain                   # track cumulative token and spend savings\n'
