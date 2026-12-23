# Bash completion for the slurmdunk command.
#
# Enable it with bash-completion (loaded on first use):
#   mkdir -p ~/.local/share/bash-completion/completions
#   ln -s /path/to/SlurmDunk/completions/slurmdunk.bash ~/.local/share/bash-completion/completions/slurmdunk
#   ln -s /path/to/SlurmDunk/completions/slurmdunk.bash ~/.local/share/bash-completion/completions/sd
# or source this file from ~/.bashrc.
#
# The word lists below must match src/slurmdunk/cli.py; tests/test_completion.py checks that.

_slurmdunk_commands="generate collect db"
_slurmdunk_global_opts="-h --help --version"
_slurmdunk_generate_opts="-h --help --submit --dryrun --noargcheck --notimecheck --nodupcheck"
_slurmdunk_collect_opts="-h --help --job-id --format --output-dir"
_slurmdunk_db_opts="-h --help"
_slurmdunk_db_commands="build"
_slurmdunk_db_build_opts="-h --help -o --output"
_slurmdunk_formats="sqlite csv both"

# Config files (.yaml, .yml, .json) and directories to descend into
_slurmdunk_configs() {
    local cur="$1" IFS=$'\n' ext
    for ext in yaml yml json; do
        COMPREPLY+=($(compgen -f -X "!*.$ext" -- "$cur"))
    done
    COMPREPLY+=($(compgen -d -- "$cur"))
}

_slurmdunk() {
    local cur="${COMP_WORDS[COMP_CWORD]}" prev="${COMP_WORDS[COMP_CWORD-1]}"
    COMPREPLY=()

    # Values for the options that take one
    case "$prev" in
        --format) COMPREPLY=($(compgen -W "$_slurmdunk_formats" -- "$cur")); return 0 ;;
        --output-dir) local IFS=$'\n'; COMPREPLY=($(compgen -d -- "$cur")); return 0 ;;
        -o | --output) local IFS=$'\n'; COMPREPLY=($(compgen -f -- "$cur")); return 0 ;;
        --job-id) return 0 ;;
    esac

    # The subcommand is the first word that isn't an option. A config path there
    # means 'generate', exactly as the command itself treats it.
    local cmd="" i
    for ((i = 1; i < COMP_CWORD; i++)); do
        case "${COMP_WORDS[i]}" in
            generate | collect | db) cmd="${COMP_WORDS[i]}"; break ;;
            -*) ;;
            *) cmd=generate; break ;;
        esac
    done

    # 'db build <root folder | global yaml>'
    if [[ "$cmd" == db ]]; then
        local sub=""
        for ((i = i + 1; i < COMP_CWORD; i++)); do
            [[ "${COMP_WORDS[i]}" == -* ]] || { sub="${COMP_WORDS[i]}"; break; }
        done
        if [[ -z "$sub" ]]; then
            if [[ "$cur" == -* ]]; then
                COMPREPLY=($(compgen -W "$_slurmdunk_db_opts" -- "$cur"))
            else
                COMPREPLY=($(compgen -W "$_slurmdunk_db_commands" -- "$cur"))
            fi
        elif [[ "$cur" == -* ]]; then
            COMPREPLY=($(compgen -W "$_slurmdunk_db_build_opts" -- "$cur"))
        else
            _slurmdunk_configs "$cur"
        fi
        return 0
    fi

    if [[ -z "$cmd" ]]; then
        if [[ "$cur" == -* ]]; then
            COMPREPLY=($(compgen -W "$_slurmdunk_global_opts" -- "$cur"))
        else
            COMPREPLY=($(compgen -W "$_slurmdunk_commands" -- "$cur"))
            _slurmdunk_configs "$cur"
        fi
    elif [[ "$cur" == -* ]]; then
        local opts="$_slurmdunk_generate_opts"
        [[ "$cmd" == collect ]] && opts="$_slurmdunk_collect_opts"
        COMPREPLY=($(compgen -W "$opts" -- "$cur"))
    else
        _slurmdunk_configs "$cur"
    fi
    return 0
}

complete -o filenames -F _slurmdunk slurmdunk sd
