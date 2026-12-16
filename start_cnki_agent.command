#!/bin/zsh -f

project_dir="${0:A:h}"
cd "$project_dir" || exit 1

if [[ ! -f .venv/bin/activate ]]; then
    print -r -- "Missing .venv. Follow First Installation in README.md."
    [[ -t 0 ]] && read -r "reply?Press Return to close. "
    exit 1
fi

source .venv/bin/activate || exit 1
release_version="$(< VERSION)"
print -r -- "CNKI Research Agent v${release_version}"
print -r -- "Project: $project_dir"
print -r -- "Virtual environment: $VIRTUAL_ENV"
print -r -- ""
print -r -- "Common commands (replace SEARCH_ID with your saved task ID):"
print -r -- "  python agent.py browser-start"
print -r -- "  python agent.py login"
print -r -- "  python agent.py status"
print -r -- "  python agent.py search"
print -r -- "  python agent.py download --dry-run --search-id 'SEARCH_ID'"
print -r -- "  python agent.py download --search-id 'SEARCH_ID'"
print -r -- "  open data/papers"
print -r -- "  open data/library.xlsx"
print -r -- ""
print -r -- "No browser, search or download has been started. Type exit to leave."

# Skip shell startup files so they cannot replace the activated venv PATH.
exec /bin/zsh -f -i
