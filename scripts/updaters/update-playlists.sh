#!/usr/bin/env bash
set -euo pipefail

music_dir="$HOME/Music"

pause_before_close() {
    echo
    if [[ -t 0 ]]; then
        read -n 1 -r -s -p "Press any key to close..." || true
        echo
    fi
}

get_audio_files() {
    local src="$1"
    find "$src" -maxdepth 1 -type f ! -name '.*' \
        \( -iname '*.m4a' \
        -o -iname '*.aac' \
        -o -iname '*.mp3' \
        -o -iname '*.flac' \
        -o -iname '*.wav' \
        -o -iname '*.ogg' \
        -o -iname '*.opus' \) \
        -print0 | sort -z -V
}

renumber_playlist_files() {
    local src="$1"
    local -a files=() temporary_files=() final_files=()
    local count width i file filename title new_name temporary

    mapfile -d '' -t files < <(get_audio_files "$src")
    count=${#files[@]}

    ((count > 0)) || return 0

    # The number of digits is based on the total song count:
    # 1-9 songs: 1, 2, ...; 10-99 songs: 01, 02, ...; etc.
    width=${#count}

    for i in "${!files[@]}"; do
        file=${files[$i]}
        filename=${file##*/}

        # Remove an existing leading track number such as "03 - ".
        # Everything after it, including the extension, is preserved.
        title=$(printf '%s\n' "$filename" | sed -E 's/^[0-9]+[[:space:]]*-[[:space:]]*//')
        [[ -n "$title" ]] || {
            printf 'Cannot renumber a file with no title after its number: %s\n' "$file" >&2
            return 1
        }

        printf -v new_name '%0*d - %s' "$width" "$((i + 1))" "$title"
        final_files+=("$src/$new_name")
    done

    # Detect targets occupied by files that are not part of this rename.
    for i in "${!final_files[@]}"; do
        if [[ -e "${final_files[$i]}" ]]; then
            local is_source=false source
            for source in "${files[@]}"; do
                if [[ "$source" == "${final_files[$i]}" ]]; then
                    is_source=true
                    break
                fi
            done
            if [[ "$is_source" == false ]]; then
                printf 'Cannot rename; target already exists: %s\n' "${final_files[$i]}" >&2
                return 1
            fi
        fi
    done

    # Stage every file under a unique hidden name first, avoiding swaps and
    # collisions when padding changes or numbering gaps are closed.
    for i in "${!files[@]}"; do
        temporary=$(mktemp -p "$src" '.playlist-renumber.XXXXXX')
        rm -f -- "$temporary"
        mv -- "${files[$i]}" "$temporary"
        temporary_files+=("$temporary")
    done

    # If a final move fails, restore any remaining staged files where possible.
    for i in "${!temporary_files[@]}"; do
        if ! mv -- "${temporary_files[$i]}" "${final_files[$i]}"; then
            printf 'Failed while renaming files in: %s\n' "$src" >&2
            local j
            for j in "${!temporary_files[@]}"; do
                if [[ -e "${temporary_files[$j]}" && ! -e "${files[$j]}" ]]; then
                    mv -- "${temporary_files[$j]}" "${files[$j]}" || true
                fi
            done
            return 1
        fi
    done

    printf 'Renumbered %d song(s) in: %s\n' "$count" "$src"
}

update_playlist() {
    local src="$1"
    local folder playlist temporary

    folder=$(basename "$src")
    playlist="$music_dir/$folder.m3u"

    renumber_playlist_files "$src"

    temporary=$(mktemp --tmpdir="$music_dir" ".${folder}.m3u.XXXXXX")
    {
        echo '#EXTM3U'
        get_audio_files "$src" |
        while IFS= read -r -d '' file; do
            printf '%s/%s\n' "$folder" "${file##*/}"
        done
    } >"$temporary"

    mv -f -- "$temporary" "$playlist"
    printf 'Updated: %s\n' "$playlist"
}

[[ -d "$music_dir" ]] || {
    echo "Music directory not found: $music_dir"
    pause_before_close
    exit 1
}

mapfile -d '' -t folders < <(
    find "$music_dir" -mindepth 1 -maxdepth 1 -type d ! -name '.*' -print0 |
        sort -z -V
)

if ((${#folders[@]} == 0)); then
    echo "No visible playlist folders found in: $music_dir"
    pause_before_close
    exit 0
fi

echo
echo "Playlist Update"
echo
echo '[E] Exit'
for i in "${!folders[@]}"; do
    printf '[%d] %s\n' "$((i + 1))" "$(basename "${folders[$i]}")"
done
all_choice=$((${#folders[@]} + 1))
printf '[%d] Update all playlists\n' "$all_choice"
echo

read -r -p "Select playlist: " choice

if [[ "$choice" =~ ^[Ee]$ ]]; then
    exit 0
fi

[[ "$choice" =~ ^[0-9]+$ ]] || {
    echo "Invalid selection."
    pause_before_close
    exit 1
}

if ((choice == all_choice)); then
    for folder in "${folders[@]}"; do
        update_playlist "$folder"
    done
    echo
    echo "All playlists updated."
elif ((choice >= 1 && choice <= ${#folders[@]})); then
    update_playlist "${folders[$((choice - 1))]}"
else
    echo "Invalid selection."
    pause_before_close
    exit 1
fi

pause_before_close
