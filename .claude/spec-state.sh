#!/bin/sh
# Records the state of the spec files as they are on disk (committed or not) under a local
# ref, and shows what changed since. Used by the spec review cycle (.claude/spec-review.md).
# Leaves the index, the working tree and the current branch untouched.
#
#   sh .claude/spec-state.sh save round-09        -> refs/spec-review/round-09
#   sh .claude/spec-state.sh diff round-09        what changed on disk since that state
#   sh .claude/spec-state.sh diff <commit> --stat any commit works as the base; extra
#                                                 arguments go to `git diff`
set -eu

cd "$(git rev-parse --show-toplevel)"
PATHS="docs AGENTS.md"

current_tree() {
    tmp=$(mktemp -d)
    GIT_INDEX_FILE="$tmp/index" git read-tree HEAD
    # shellcheck disable=SC2086
    GIT_INDEX_FILE="$tmp/index" git add -A -- $PATHS
    GIT_INDEX_FILE="$tmp/index" git write-tree
    rm -rf "$tmp"
}

cmd=${1:-}
name=${2:-}
[ -n "$cmd" ] && [ -n "$name" ] || { echo "usage: spec-state.sh save <name> | diff <name-or-commit> [git diff options]" >&2; exit 2; }
shift 2

case "$cmd" in
save)
    commit=$(git commit-tree "$(current_tree)" -p HEAD -m "spec state: $name")
    git update-ref "refs/spec-review/$name" "$commit"
    echo "refs/spec-review/$name $commit"
    ;;
diff)
    if git rev-parse -q --verify "refs/spec-review/$name" >/dev/null; then
        base="refs/spec-review/$name"
    else
        base=$name
    fi
    # shellcheck disable=SC2086
    git diff "$@" "$base" "$(current_tree)" -- $PATHS
    ;;
*)
    echo "unknown command: $cmd" >&2
    exit 2
    ;;
esac
